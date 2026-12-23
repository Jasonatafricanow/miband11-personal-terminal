"""Adaptive dual-tier SmartSpO2 physiological vigilance & mobile heartbeat controller.

Pairs Mi Band 11's binary SpO2 hardware (`mode=0 OFF` vs `mode=2 ALL_DAY`) with
zero-extra-drain physiological early-warning telemetry already persisted on NAS:
1. Nocturnal sleep HR elevation (`>= +5.5 bpm` above 14-21d personal median).
2. Nightly HRV (`LnRMSSD`) autonomic suppression below personal `SWC_low` (`z <= -0.8`).
3. Nocturnal respiratory rate elevation (`respRateBpm >= +2.0` breaths/min above
   personal median extracted strictly within sleep bounds from Mi Band 11 `0x01` v6 IBI).
4. Brage 3-tier non-mechanical resting / sleep HR residual episodes (excluding 45m EPOC).
5. Resting SpO2 hypoxemia (`<= 94%`): single isolated reading triggers one 15-min
   confirmation retest (strictly deduplicated so it never loops); confirmed low SpO2
   (2 resting readings `<= 94%` spaced 5-90m apart without an intervening normal reading,
   or any uncontradicted `<= 91%`) escalates immediately to Elevated/Sick tier
   (45m sleep / 60m awake).
"""

from __future__ import annotations

import json
import logging
import sqlite3
import statistics
import struct
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import Config
from .daemon import (
    AutoPushCoordinator,
    AutoPushStateStore,
    SmartSpo2Scheduler,
    atomic_write_json,
    state_file_lock,
)
from .intervention_agent import compute_hrv_autonomic_metrics, evaluate_hr_motion_residuals
from .raw_store import HealthRawStore
from .v6_highfreq import load_v6_highfreq_for_window

logger = logging.getLogger(__name__)

SPO2_RR_CACHE_FILE = "spo2_rr_cache.json"

VIGILANCE_EVAL_INTERVAL_SEC = 900.0
SLEEP_RECENCY_MAX_SEC = 36.0 * 3600.0
BRAGE_RECENCY_MAX_SEC = 18.0 * 3600.0
LOW_SPO2_RECENCY_MAX_SEC = 6.0 * 3600.0
LOW_SPO2_CONFIRM_MIN_GAP_SEC = 300.0
LOW_SPO2_CONFIRM_MAX_GAP_SEC = 5400.0
AUTO_ELEVATED_PHYS_HOLD_SEC = 36.0 * 3600.0
AUTO_ELEVATED_SPO2_HOLD_SEC = 24.0 * 3600.0

LOW_SPO2_THRESHOLD = 94
SEVERE_SPO2_THRESHOLD = 91
SLEEP_HR_DELTA_BPM = 5.5
SLEEP_HR_MIN_ABS_BPM = 60.0
NOCTURNAL_RR_DELTA_BPM = 2.0
NOCTURNAL_RR_MIN_ABS_BPM = 13.0
HRV_Z_SUPPRESSED_THRESH = -0.8


def query_recent_spo2_samples(
    store: HealthRawStore,
    device_id: str,
    *,
    hours: float = 24.0,
    now_ms: int | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """Return newest-first valid SpO2 rows (`50..100`) from `activity_minutes`."""
    cur_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    cutoff_ms = cur_ms - int(max(0.1, float(hours)) * 3_600_000)
    with store.connect() as conn:
        rows = conn.execute(
            """
            SELECT ts_ms, local_date, spo2, steps, raw_intensity, heart_rate, is_worn
            FROM activity_minutes
            WHERE device_id = ?
              AND spo2 IS NOT NULL AND spo2 BETWEEN 50 AND 100
              AND ts_ms >= ? AND ts_ms <= ?
            ORDER BY ts_ms DESC
            LIMIT ?
            """,
            (device_id, cutoff_ms, cur_ms + 300_000, max(1, int(limit))),
        ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        steps = int(r["steps"] or 0)
        ri = int(r["raw_intensity"] or 0)
        worn = r["is_worn"]
        resting = (steps == 0) and (ri <= 1) and (worn is None or int(worn) != 0)
        out.append(
            {
                "tsMs": int(r["ts_ms"]),
                "localDate": str(r["local_date"] or ""),
                "spo2": int(r["spo2"]),
                "steps": steps,
                "rawIntensity": ri,
                "heartRate": int(r["heart_rate"]) if r["heart_rate"] is not None else None,
                "isWorn": int(worn) if worn is not None else None,
                "resting": resting,
            }
        )
    return out


def detect_low_spo2_status(
    samples_desc: list[dict[str, Any]],
    *,
    now_ts: float,
    low_threshold: int = LOW_SPO2_THRESHOLD,
    severe_threshold: int = SEVERE_SPO2_THRESHOLD,
    recent_window_sec: float = LOW_SPO2_RECENCY_MAX_SEC,
    confirm_min_gap_sec: float = LOW_SPO2_CONFIRM_MIN_GAP_SEC,
    confirm_max_gap_sec: float = LOW_SPO2_CONFIRM_MAX_GAP_SEC,
) -> dict[str, Any]:
    """Classify recent resting SpO2 readings into normal / pending confirmation / confirmed hypoxemia.

    Anti-artifact rules:
    - Non-resting samples (`steps > 0` or `raw_intensity > 1` or `is_worn == 0`) are ignored for low-SpO2 alerts.
    - Two readings must be separated by at least `confirm_min_gap_sec` (5 min) so two back-to-back
      minutes inside the same compressed-wrist posture cannot self-confirm without a genuine follow-up.
    - Any intervening normal resting reading (`> low_threshold`) breaks consecutive confirmation
      immediately, even if `< 5 min` before `newest`.
    - If the latest resting reading has recovered to `> low_threshold` (`>= 95%`), both
      `pendingConfirmation` and `confirmedLow` clear immediately.
    """
    latest = samples_desc[0] if samples_desc else None
    cutoff_ms = int((float(now_ts) - float(recent_window_sec)) * 1000)
    resting_recent = [
        s
        for s in samples_desc
        if bool(s.get("resting")) and int(s.get("tsMs") or 0) >= cutoff_ms
    ]
    resting_asc = sorted(resting_recent, key=lambda s: int(s["tsMs"]))

    result: dict[str, Any] = {
        "latest": latest,
        "latestResting": resting_asc[-1] if resting_asc else None,
        "recentRestingCount": len(resting_asc),
        "recentLowCount": sum(1 for s in resting_asc if int(s["spo2"]) <= low_threshold),
        "pendingConfirmation": False,
        "confirmedLow": False,
        "confirmReason": "",
        "hasPriorLow": False,
        "summary": "",
        "latestLowTsSec": 0.0,
    }
    if not resting_asc:
        return result

    newest = resting_asc[-1]
    newest_val = int(newest["spo2"])
    newest_ts = float(newest["tsMs"]) / 1000.0
    if newest_val > low_threshold:
        return result

    result["latestLowTsSec"] = newest_ts

    # Check whether a prior resting low reading exists in [5m, 90m] earlier with NO intervening normal reading
    prior_low = None
    for prev in reversed(resting_asc[:-1]):
        prev_val = int(prev["spo2"])
        if prev_val > low_threshold:
            # An intervening normal reading breaks the consecutive-low streak regardless of gap
            break
        gap = newest_ts - (float(prev["tsMs"]) / 1000.0)
        if gap < confirm_min_gap_sec:
            continue
        if gap > confirm_max_gap_sec:
            break
        prior_low = prev
        break

    result["hasPriorLow"] = prior_low is not None

    if newest_val <= severe_threshold:
        result["confirmedLow"] = True
        if prior_low is not None:
            # Already confirmed by 2 spaced readings (and severe) -> no extra 15m retest needed
            result["confirmReason"] = "consecutive_low_spo2"
            result["summary"] = f"静息血氧持续且显著偏低({int(prior_low['spo2'])}%→{newest_val}%)"
        else:
            # Single severe reading: escalate immediately AND still permit one 15-min retest
            result["confirmReason"] = "severe_low_spo2"
            result["summary"] = f"静息血氧显著偏低({newest_val}%)，已升档并待15分钟复测确认"
        return result

    if prior_low is not None:
        result["confirmedLow"] = True
        result["confirmReason"] = "consecutive_low_spo2"
        result["summary"] = f"静息血氧连续偏低({int(prior_low['spo2'])}%→{newest_val}%)"
        return result

    result["pendingConfirmation"] = True
    result["summary"] = f"单次静息血氧偏低({newest_val}%)，待15分钟复测确认"
    return result


def _load_rr_cache(data_dir: Path) -> dict[str, dict[str, Any]]:
    p = Path(data_dir) / SPO2_RR_CACHE_FILE
    with state_file_lock(p):
        if not p.is_file():
            return {}
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {str(k): dict(v) for k, v in raw.items() if isinstance(v, dict)}
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            pass
        return {}


def _save_rr_cache(data_dir: Path, cache: dict[str, dict[str, Any]]) -> None:
    p = Path(data_dir) / SPO2_RR_CACHE_FILE
    with state_file_lock(p):
        # Merge with any concurrent additions on disk before trimming to 40 most recent
        disk_cur: dict[str, dict[str, Any]] = {}
        if p.is_file():
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    disk_cur = {str(k): dict(v) for k, v in raw.items() if isinstance(v, dict)}
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                disk_cur = {}
        disk_cur.update(cache)
        items = sorted(
            disk_cur.items(),
            key=lambda kv: float(kv[1].get("wakeupTsMs") or 0.0),
            reverse=True,
        )[:40]
        atomic_write_json(p, dict(items))


def _compute_nocturnal_signals(
    store: HealthRawStore,
    config: Config,
    *,
    now_ts: float,
    lookback_days: int = 21,
) -> tuple[dict[str, Any], int, dict[str, Any] | None]:
    """Compute zero-drain nocturnal HR, HRV (LnRMSSD), and v6 respiratory rate baselines & deltas.

    Returns `(signals_dict, latest_sleep_wakeup_ms, latest_primary_sleep_info)`.
    """
    now_ms = int(now_ts * 1000)
    cutoff_ms = now_ms - int(max(7, lookback_days)) * 86_400_000
    recency_cutoff_ms = now_ms - int(SLEEP_RECENCY_MAX_SEC * 1000)

    with store.connect() as conn:
        sl_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT wake_date, start_ts_ms, wakeup_ts_ms, total_min, hrv_avg, source
                FROM sleep_sessions
                WHERE device_id = ?
                  AND (is_awake = 0 OR COALESCE(total_min, 0) > 0)
                  AND COALESCE(total_min, 0) >= 120
                  AND COALESCE(source, '') NOT LIKE 'archive_%'
                  AND wakeup_ts_ms > start_ts_ms
                  AND wakeup_ts_ms >= ? AND wakeup_ts_ms <= ?
                ORDER BY wakeup_ts_ms ASC
                """,
                (config.device_id, cutoff_ms, now_ms + 3_600_000),
            ).fetchall()
        ]

        # Group sessions by wake_date
        by_day: dict[str, list[dict[str, Any]]] = {}
        for r in sl_rows:
            wd = str(r.get("wake_date") or "").strip()
            if not wd:
                continue
            by_day.setdefault(wd, []).append(r)

        day_hr: list[tuple[str, float, int, int]] = []  # (wake_date, hr_med, n_min, max_wakeup_ms)
        day_hrv: list[dict[str, Any]] = []
        day_hrv_wakeup: dict[str, int] = {}

        for wd in sorted(by_day.keys()):
            sess_list = by_day[wd]
            # Pool deduplicated valid sleep HR across >=120m sessions on wake_date (by ts_ms)
            hr_by_ts: dict[int, int] = {}
            max_wk = 0
            for s in sess_list:
                st_m, wk_m = int(s["start_ts_ms"]), int(s["wakeup_ts_ms"])
                if wk_m <= st_m:
                    continue
                if wk_m > max_wk:
                    max_wk = wk_m
                for hr_row in conn.execute(
                    """
                    SELECT ts_ms, heart_rate FROM activity_minutes
                    WHERE device_id = ? AND ts_ms >= ? AND ts_ms <= ?
                      AND heart_rate BETWEEN 35 AND 160
                    """,
                    (config.device_id, st_m, wk_m),
                ).fetchall():
                    hr_by_ts[int(hr_row[0])] = int(hr_row[1])
            if len(hr_by_ts) >= 45:
                day_hr.append((wd, float(statistics.median(hr_by_ts.values())), len(hr_by_ts), max_wk))

            # Pick longest session with valid hrv_avg so short naps do not pollute daily HRV
            hrv_cands = [s for s in sess_list if s.get("hrv_avg") is not None and float(s["hrv_avg"]) > 0]
            if hrv_cands:
                best = max(hrv_cands, key=lambda s: (int(s.get("total_min") or 0), int(s.get("wakeup_ts_ms") or 0)))
                day_hrv.append({"date": wd, "sleepHrvMs": float(best["hrv_avg"])})
                day_hrv_wakeup[wd] = int(best["wakeup_ts_ms"])

    latest_wakeup_ms = max((int(r["wakeup_ts_ms"]) for r in sl_rows), default=0)
    latest_primary_sleep: dict[str, Any] | None = None
    if by_day:
        last_wd = max(by_day.keys())
        if by_day.get(last_wd):
            prim = max(by_day[last_wd], key=lambda s: (int(s.get("total_min") or 0), int(s.get("wakeup_ts_ms") or 0)))
            latest_primary_sleep = {
                "wakeDate": last_wd,
                "totalMin": int(prim.get("total_min") or 0),
                "startTsMs": int(prim.get("start_ts_ms") or 0),
                "wakeupTsMs": int(prim.get("wakeup_ts_ms") or 0),
            }

    # A full (>=240m) newer primary sleep supersedes missing-channel signals from an earlier wake_date
    supersede_wd = (
        str(latest_primary_sleep["wakeDate"])
        if (latest_primary_sleep is not None and int(latest_primary_sleep["totalMin"]) >= 240)
        else ""
    )

    # --- Signal 1: Sleep HR elevation ---
    sig_hr: dict[str, Any] = {"triggered": False, "status": "insufficient_data"}
    if len(day_hr) >= 4:
        latest_wd, latest_med, latest_n, latest_wk = day_hr[-1]
        prior_meds = [x[1] for x in day_hr[:-1]]
        base_med = float(statistics.median(prior_meds))
        delta = round(latest_med - base_med, 2)
        superseded = bool(supersede_wd and latest_wd < supersede_wd)
        recent = latest_wk >= recency_cutoff_ms
        triggered = bool(
            (not superseded) and recent and delta >= SLEEP_HR_DELTA_BPM and latest_med >= SLEEP_HR_MIN_ABS_BPM
        )
        sig_hr = {
            "triggered": triggered,
            "status": "superseded" if superseded else ("elevated" if triggered else ("stale" if not recent else "normal")),
            "wakeDate": latest_wd,
            "latestBpm": round(latest_med, 1),
            "baselineBpm": round(base_med, 1),
            "deltaBpm": delta,
            "baselineDays": len(prior_meds),
            "validMin": latest_n,
            "evidenceTs": round(latest_wk / 1000.0, 1),
        }

    # --- Signal 2: Nightly HRV (LnRMSSD) suppression ---
    sig_hrv: dict[str, Any] = {"triggered": False, "status": "insufficient_data"}
    if len(day_hrv) >= 5:
        target_wd = day_hrv[-1]["date"]
        target_wk = day_hrv_wakeup.get(target_wd, 0)
        hrv_m = compute_hrv_autonomic_metrics(day_hrv, target_day=target_wd)
        superseded = bool(supersede_wd and target_wd < supersede_wd)
        recent = target_wk >= recency_cutoff_ms
        z = hrv_m.get("zScore")
        auto_st = str(hrv_m.get("autonomicStatus") or "insufficient_data")
        triggered = bool(
            (not superseded)
            and recent
            and auto_st in ("suppressed", "sympathetic_saturation_risk")
            and z is not None
            and float(z) <= HRV_Z_SUPPRESSED_THRESH
        )
        sig_hrv = {
            "triggered": triggered,
            "status": "superseded" if superseded else (auto_st if recent else "stale"),
            "wakeDate": target_wd,
            "latestHrvMs": round(float(day_hrv[-1]["sleepHrvMs"]), 1),
            "zScore": z,
            "swcLow": hrv_m.get("swcLow"),
            "currentLnRmssd": hrv_m.get("currentLnRmssd"),
            "baselineDays": len(day_hrv) - 1,
            "evidenceTs": round(target_wk / 1000.0, 1),
        }

    # --- Signal 3: Nocturnal v6 respiratory rate (cached per settled session, strictly clamped to sleep window) ---
    sig_rr: dict[str, Any] = {"triggered": False, "status": "insufficient_data"}
    raw_bin_dir = config.data_dir / "raw_bin"
    if by_day and raw_bin_dir.is_dir():
        rr_cache = _load_rr_cache(config.data_dir)
        new_cache_entries: dict[str, dict[str, Any]] = {}
        day_rr: list[tuple[str, float, int, int]] = []  # (wake_date, rr_med, valid_min, wakeup_ms)

        for wd in sorted(by_day.keys()):
            cands = sorted(
                by_day[wd],
                key=lambda s: (int(s.get("total_min") or 0), int(s.get("wakeup_ts_ms") or 0)),
                reverse=True,
            )
            chosen: tuple[float, int, int] | None = None
            for s in cands:
                st_m, wk_m = int(s["start_ts_ms"]), int(s["wakeup_ts_ms"])
                if wk_m <= st_m:
                    continue
                ckey = f"{st_m}_{wk_m}"
                cached = rr_cache.get(ckey)
                use_cached = False
                if cached is not None and int(cached.get("v") or 0) >= 2:
                    c_vmin = int(cached.get("validMin") or 0)
                    c_at = float(cached.get("cachedAt") or 0.0)
                    sess_age = now_ts - (wk_m / 1000.0)
                    if c_vmin >= 25 and sess_age > 6.0 * 3600.0:
                        use_cached = True
                    elif (now_ts - c_at) < 1800.0:
                        use_cached = True
                    elif sess_age > 24.0 * 3600.0:
                        use_cached = True

                if use_cached and cached is not None:
                    rr_val = cached.get("rrMed")
                    vmin = int(cached.get("validMin") or 0)
                else:
                    try:
                        hf = load_v6_highfreq_for_window(raw_bin_dir, st_m, wk_m)
                        st_min_idx = st_m // 60_000
                        wk_min_idx = wk_m // 60_000
                        rrs = []
                        for m_key, v in (hf.get("ibiByMin") or {}).items():
                            try:
                                m_i = int(m_key)
                            except (TypeError, ValueError):
                                continue
                            # Clamp strictly inside [start_ts_ms, wakeup_ts_ms] (skip ±90m v6 padding!)
                            if not (st_min_idx <= m_i <= wk_min_idx):
                                continue
                            if float(v.get("sqi") or 0.0) >= 0.50 and 6.0 <= float(v.get("respRateBpm") or 0.0) <= 35.0:
                                rrs.append(float(v["respRateBpm"]))
                    except (OSError, ValueError, KeyError, TypeError, struct.error) as exc:
                        logger.debug("v6 RR load skipped for %s: %s", ckey, exc)
                        rrs = []
                    vmin = len(rrs)
                    rr_val = round(float(statistics.median(rrs)), 2) if vmin >= 25 else None
                    new_cache_entries[ckey] = {
                        "v": 2,
                        "wakeDate": wd,
                        "wakeupTsMs": wk_m,
                        "rrMed": rr_val,
                        "validMin": vmin,
                        "cachedAt": round(now_ts, 1),
                    }

                if rr_val is not None and vmin >= 25:
                    chosen = (float(rr_val), vmin, wk_m)
                    break
            if chosen is not None:
                day_rr.append((wd, chosen[0], chosen[1], chosen[2]))

        if new_cache_entries:
            _save_rr_cache(config.data_dir, new_cache_entries)

        if len(day_rr) >= 4:
            latest_wd, latest_rr, latest_vmin, latest_wk = day_rr[-1]
            prior_rrs = [x[1] for x in day_rr[:-1]]
            base_rr = float(statistics.median(prior_rrs))
            delta_rr = round(latest_rr - base_rr, 2)
            superseded = bool(supersede_wd and latest_wd < supersede_wd)
            recent = latest_wk >= recency_cutoff_ms
            triggered = bool(
                (not superseded)
                and recent
                and delta_rr >= NOCTURNAL_RR_DELTA_BPM
                and latest_rr >= NOCTURNAL_RR_MIN_ABS_BPM
            )
            sig_rr = {
                "triggered": triggered,
                "status": "superseded" if superseded else ("elevated" if triggered else ("stale" if not recent else "normal")),
                "wakeDate": latest_wd,
                "latestRespBpm": round(latest_rr, 2),
                "baselineRespBpm": round(base_rr, 2),
                "deltaRespBpm": delta_rr,
                "baselineDays": len(prior_rrs),
                "validMin": latest_vmin,
                "evidenceTs": round(latest_wk / 1000.0, 1),
            }

    return (
        {
            "sleepHr": sig_hr,
            "hrv": sig_hrv,
            "nocturnalResp": sig_rr,
        },
        latest_wakeup_ms,
        latest_primary_sleep,
    )


def _compute_brage_signal(
    store: HealthRawStore,
    config: Config,
    *,
    now_ts: float,
) -> dict[str, Any]:
    """Check Brage 3-tier non-mechanical resting / sleep HR residual episodes in `[now-18h, now+5m]`."""
    try:
        local_day = datetime.fromtimestamp(now_ts, tz=config.tzinfo).strftime("%Y-%m-%d")
        br = evaluate_hr_motion_residuals(store, config, as_of_date=local_day, lookback_days=14)
    except (sqlite3.Error, OSError, ValueError, KeyError, TypeError) as exc:
        logger.debug("Brage HR residual check skipped: %s", exc)
        return {"triggered": False, "status": "error"}

    cur_ms = int(now_ts * 1000)
    cutoff_ms = int((now_ts - BRAGE_RECENCY_MAX_SEC) * 1000)
    upper_ms = cur_ms + 300_000
    eps = [
        ep
        for ep in (br.get("elevatedEpisodes") or [])
        if cutoff_ms <= int(ep.get("endTsMs") or 0) <= upper_ms
    ]
    sleep_qual = [
        ep
        for ep in eps
        if str(ep.get("label") or "") == "SLEEP_HR_ELEV"
        and int(ep.get("durationMin") or 0) >= 20
        and float(ep.get("avgResidualBpm") or 0.0) >= 8.0
    ]
    strong_eps = [
        ep
        for ep in eps
        if float(ep.get("avgResidualBpm") or 0.0) >= 10.0
    ]
    strong_min = sum(int(ep.get("elevatedMin") or 0) for ep in strong_eps)
    triggered = bool(sleep_qual or strong_min >= 30)
    qual_eps = sleep_qual if sleep_qual else (strong_eps if strong_min >= 30 else [])
    ev_ts = max((int(ep.get("endTsMs") or 0) for ep in qual_eps), default=0) / 1000.0
    peak_res = max((float(ep.get("avgResidualBpm") or 0.0) for ep in eps), default=0.0)
    return {
        "triggered": triggered,
        "status": "elevated" if triggered else "normal",
        "recentEpisodes": len(eps),
        "sleepElevatedEpisodes": len(sleep_qual),
        "strongResidualMin": strong_min,
        "maxAvgResidualBpm": round(peak_res, 1),
        "evidenceTs": round(ev_ts, 1) if ev_ts > 0 else 0.0,
    }


def _spo2_fingerprint(low_spo2: dict[str, Any]) -> tuple[Any, ...]:
    lr = low_spo2.get("latestResting")
    lr_ts = int(lr["tsMs"]) if isinstance(lr, dict) and lr.get("tsMs") is not None else 0
    return (
        lr_ts,
        round(float(low_spo2.get("latestLowTsSec") or 0.0), 1),
        bool(low_spo2.get("pendingConfirmation", False)),
        bool(low_spo2.get("confirmedLow", False)),
        str(low_spo2.get("confirmReason") or ""),
    )


def evaluate_physiological_vigilance(
    store: HealthRawStore,
    config: Config,
    sched: SmartSpo2Scheduler,
    *,
    recent_spo2_samples: list[dict[str, Any]] | None = None,
    low_spo2_override: dict[str, Any] | None = None,
    now_ts: float | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Evaluate zero-drain illness/elevation telemetry and update `SmartSpo2Scheduler` vigilance tier.

    Throttled to once every `VIGILANCE_EVAL_INTERVAL_SEC` (15m) unless `force=True`,
    a new settled sleep session arrived, or the resting SpO2 status fingerprint changed
    (works reliably even when Android raw-bin sync lags behind wall-clock heartbeats).
    """
    cur = float(time.time() if now_ts is None else now_ts)
    cur_ms = int(cur * 1000)

    samples = (
        recent_spo2_samples
        if recent_spo2_samples is not None
        else query_recent_spo2_samples(store, config.device_id, hours=24.0, now_ms=cur_ms, limit=200)
    )
    low_spo2 = (
        low_spo2_override
        if low_spo2_override is not None
        else detect_low_spo2_status(
            samples,
            now_ts=cur,
            low_threshold=sched.low_spo2_threshold,
            severe_threshold=SEVERE_SPO2_THRESHOLD,
        )
    )

    # Lightweight check whether a new settled sleep finished since last eval
    latest_sleep_wk = 0
    try:
        with store.connect() as conn:
            row = conn.execute(
                """
                SELECT MAX(wakeup_ts_ms) AS wk
                FROM sleep_sessions
                WHERE device_id = ?
                  AND (is_awake = 0 OR COALESCE(total_min, 0) > 0)
                  AND COALESCE(total_min, 0) >= 120
                  AND COALESCE(source, '') NOT LIKE 'archive_%'
                  AND wakeup_ts_ms > start_ts_ms
                  AND wakeup_ts_ms <= ?
                """,
                (config.device_id, cur_ms + 3_600_000),
            ).fetchone()
            if row and row["wk"] is not None:
                latest_sleep_wk = int(row["wk"])
    except (sqlite3.Error, OSError, ValueError, TypeError):
        latest_sleep_wk = 0

    prev_spo2 = sched.last_signals.get("spo2") if isinstance(sched.last_signals, dict) else None
    spo2_changed = (
        not isinstance(prev_spo2, dict)
        or _spo2_fingerprint(low_spo2) != _spo2_fingerprint(prev_spo2)
    )
    fresh_sleep = bool(latest_sleep_wk > sched.last_eval_sleep_wakeup_ms)
    eval_due = (
        force
        or sched.last_eval_at <= 0.0
        or (cur - sched.last_eval_at) >= VIGILANCE_EVAL_INTERVAL_SEC
        or spo2_changed
        or fresh_sleep
    )
    if not eval_due:
        return sched.status_snapshot(now_wall=cur)

    # Perform slow SQLite / v6 / Brage reads OUTSIDE state lock so concurrent heartbeats never stall
    nocturnal, eval_sleep_wk, latest_primary_sleep = _compute_nocturnal_signals(store, config, now_ts=cur)
    brage_sig = _compute_brage_signal(store, config, now_ts=cur)

    # Reload latest snooze / auto-hold fields right before deciding escalation
    sched.reload()

    phys_triggers: list[str] = []
    phys_evidence_ts: list[float] = []
    if nocturnal["sleepHr"].get("triggered"):
        phys_triggers.append("sleep_hr_elevated")
        phys_evidence_ts.append(float(nocturnal["sleepHr"].get("evidenceTs") or cur))
    if nocturnal["hrv"].get("triggered"):
        phys_triggers.append("hrv_suppressed")
        phys_evidence_ts.append(float(nocturnal["hrv"].get("evidenceTs") or cur))
    if nocturnal["nocturnalResp"].get("triggered"):
        phys_triggers.append("nocturnal_rr_elevated")
        phys_evidence_ts.append(float(nocturnal["nocturnalResp"].get("evidenceTs") or cur))
    if brage_sig.get("triggered"):
        phys_triggers.append("brage_hr_residual")
        phys_evidence_ts.append(float(brage_sig.get("evidenceTs") or cur))

    max_phys_ev = max(phys_evidence_ts) if phys_evidence_ts else 0.0
    low_ev = float(low_spo2.get("latestLowTsSec") or 0.0)
    snoozed = sched.auto_snooze_until > cur
    new_hypoxemia_after_snooze = bool(
        low_spo2["confirmedLow"]
        and low_ev > 0.0
        and (not snoozed or low_ev > sched.auto_snooze_started_at)
    )

    reasons: list[str] = []
    elevated_until: float | None = None
    evidence_ts: float | None = None

    if new_hypoxemia_after_snooze:
        # Confirmed/severe hypoxemia escalates (and overrides snooze ONLY if newer than dismissal!)
        reasons.append(str(low_spo2["confirmReason"] or "confirmed_low_spo2"))
        reasons.extend(phys_triggers)
        ev = max(low_ev, max_phys_ev) if low_ev > 0 else cur
        evidence_ts = ev
        elevated_until = min(cur + AUTO_ELEVATED_SPO2_HOLD_SEC, ev + AUTO_ELEVATED_SPO2_HOLD_SEC)
    elif not snoozed and len(phys_triggers) >= 2:
        reasons.extend(phys_triggers)
        ev = max_phys_ev if max_phys_ev > 0 else cur
        evidence_ts = ev
        elevated_until = min(cur + AUTO_ELEVATED_PHYS_HOLD_SEC, ev + AUTO_ELEVATED_PHYS_HOLD_SEC)
    elif not snoozed and low_spo2["pendingConfirmation"] and len(phys_triggers) >= 1:
        reasons.append("low_spo2_with_phys_signal")
        reasons.extend(phys_triggers)
        ev = max(low_ev, max_phys_ev) if max(low_ev, max_phys_ev) > 0 else cur
        evidence_ts = ev
        elevated_until = min(cur + AUTO_ELEVATED_SPO2_HOLD_SEC, ev + AUTO_ELEVATED_SPO2_HOLD_SEC)

    # Early healthy-night recovery: ONLY when a genuinely SUBSEQUENT full (>=240m) settled sleep
    # started AFTER the prior trigger evidence with 0 physiological triggers and no low resting SpO2 in last 12h.
    clear_auto_early = False
    if elevated_until is None and sched.auto_elevated_until > cur and latest_primary_sleep is not None:
        ps_start = float(latest_primary_sleep.get("startTsMs") or 0) / 1000.0
        ps_tot = int(latest_primary_sleep.get("totalMin") or 0)
        cutoff_12h_ms = int((cur - 12.0 * 3600.0) * 1000)
        any_low_12h = any(
            bool(s.get("resting"))
            and int(s.get("tsMs") or 0) >= cutoff_12h_ms
            and int(s.get("spo2") or 100) <= sched.low_spo2_threshold
            for s in samples
        )
        if (
            ps_tot >= 240
            and sched.auto_trigger_evidence_ts > 0.0
            and ps_start >= sched.auto_trigger_evidence_ts
            and len(phys_triggers) == 0
            and not any_low_12h
        ):
            clear_auto_early = True

    signals_payload: dict[str, Any] = {
        "sleepHr": nocturnal["sleepHr"],
        "hrv": nocturnal["hrv"],
        "nocturnalResp": nocturnal["nocturnalResp"],
        "brageResidual": brage_sig,
        "spo2": {
            "latest": low_spo2["latest"],
            "latestResting": low_spo2["latestResting"],
            "latestLowTsSec": round(low_ev, 1),
            "recentRestingCount": low_spo2["recentRestingCount"],
            "recentLowCount": low_spo2["recentLowCount"],
            "pendingConfirmation": low_spo2["pendingConfirmation"],
            "confirmedLow": low_spo2["confirmedLow"],
            "confirmReason": low_spo2["confirmReason"],
            "summary": low_spo2["summary"],
        },
        "physTriggerCount": len(phys_triggers),
        "physTriggers": phys_triggers,
    }

    return sched.update_vigilance_state(
        reasons=reasons,
        elevated_until=elevated_until,
        evidence_ts=evidence_ts,
        confirmed_low_spo2=bool(low_spo2["confirmedLow"]),
        confirmed_low_reason=str(low_spo2["confirmReason"] or ""),
        confirmed_low_summary=str(low_spo2["summary"] or ""),
        last_signals=signals_payload,
        eval_sleep_wakeup_ms=max(eval_sleep_wk, latest_sleep_wk),
        clear_auto_early=clear_auto_early,
        allow_override_snooze_if_after_ts=low_ev if new_hypoxemia_after_snooze else 0.0,
        now_wall=cur,
    )


def evaluate_mobile_spo2_step(
    store: HealthRawStore,
    config: Config,
    coord: AutoPushCoordinator,
    band_state_info: dict[str, Any],
    pc_presence: dict[str, Any] | None = None,
    *,
    now_ts: float | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Run one SmartSpO2 heartbeat transition + stuck-ALL_DAY self-healing guard + vigilance refresh."""
    cur = float(time.time() if now_ts is None else now_ts)
    cur_ms = int(cur * 1000)
    commands: list[dict[str, Any]] = []
    sched = SmartSpo2Scheduler(coord)

    # Query recent 24h SpO2 samples once (indexed PK scan, <1ms) and classify freshly
    recent_samples = query_recent_spo2_samples(store, config.device_id, hours=24.0, now_ms=cur_ms, limit=200)
    low_spo2 = detect_low_spo2_status(
        recent_samples,
        now_ts=cur,
        low_threshold=sched.low_spo2_threshold,
        severe_threshold=SEVERE_SPO2_THRESHOLD,
    )

    # Refresh zero-drain vigilance tier (throttled to 15m or instant on new sleep / SpO2 state change)
    evaluate_physiological_vigilance(
        store,
        config,
        sched,
        recent_spo2_samples=recent_samples,
        low_spo2_override=low_spo2,
        now_ts=cur,
        force=False,
    )

    # Reload freshest windowOpen / manualSick state in case another thread mutated it concurrently
    sched.reload()

    if sched.window_open and sched.should_close_window(now_wall=cur):
        sched.mark_closed(now_wall=cur)
        commands.append({"type": "set_spo2_mode", "mode": 0, "reason": "window_elapsed"})
    elif not sched.window_open:
        # Self-healing stuck-ALL_DAY guard: ALWAYS active even when mobile_smart_spo2_enabled=False.
        # Uses capped authorized windows (`windowHistory` + 90s grace) so a legitimate normal + 15m
        # confirmation retest never false-trips (even if 2 samples fell inside the 4m window), while
        # runaway 10-min ALL_DAY samples outside authorized windows are killed immediately.
        cutoff_25m_ms = cur_ms - 25 * 60_000
        samples_25m = [s for s in recent_samples if int(s["tsMs"]) >= cutoff_25m_ms]
        unscheduled_25m = sum(
            1
            for s in samples_25m
            if not sched.is_ts_within_scheduled_window(float(s["tsMs"]) / 1000.0, post_grace_sec=90.0)
        )
        spo2_meta = coord.get_meta_section(SmartSpo2Scheduler.META_KEY)
        last_rec_close = float(spo2_meta.get("lastRecoveryCloseAt") or 0.0)
        since_last_done = (cur - sched.last_done_at) if sched.last_done_at > 0 else 9999.0
        if (
            (unscheduled_25m >= 2 or (unscheduled_25m >= 1 and len(samples_25m) >= 3))
            and since_last_done >= 300.0
            and (cur - last_rec_close) >= 180.0
        ):
            coord.update_meta_section(SmartSpo2Scheduler.META_KEY, {"lastRecoveryCloseAt": round(cur, 1)})
            commands.append({"type": "set_spo2_mode", "mode": 0, "reason": "stuck_all_day_guard"})
        elif getattr(config, "mobile_smart_spo2_enabled", True):
            latest_s = recent_samples[0] if recent_samples else None
            # Always use FRESH `low_spo2` (never stale cached `sched.last_signals`)!
            needs_retest_cand = bool(low_spo2["pendingConfirmation"]) or (
                bool(low_spo2["confirmedLow"]) and str(low_spo2.get("confirmReason") or "") == "severe_low_spo2"
            )
            latest_resting_s = low_spo2.get("latestResting")
            if needs_retest_cand and isinstance(latest_resting_s, dict):
                cand_ts_ms = int(latest_resting_s["tsMs"])
                cand_val = int(latest_resting_s["spo2"])
                cand_resting = True
            else:
                cand_ts_ms = int(latest_s["tsMs"]) if latest_s else store.get_latest_spo2_ts_ms(config.device_id)
                cand_val = int(latest_s["spo2"]) if latest_s else None
                cand_resting = bool(latest_s["resting"]) if latest_s else True
            ok_open, reason = sched.should_open_window(
                band_state_info,
                pc_presence,
                latest_spo2_ts_ms=cand_ts_ms,
                latest_spo2_value=cand_val,
                latest_spo2_resting=cand_resting,
                now_wall=cur,
            )
            if ok_open:
                retest_ts = cand_ts_ms if reason.startswith("low_spo2_retest(") else None
                sched.mark_opened(now_wall=cur, retest_for_ts_ms=retest_ts)
                commands.append(
                    {
                        "type": "set_spo2_mode",
                        "mode": 2,
                        "durationSec": int(round(sched.window_sec)),
                        "reason": reason,
                    }
                )

    return commands, sched.status_snapshot(now_wall=cur)


def get_spo2_scheduler_readonly_summary(
    config: Config,
    *,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Strictly read-only minimal scheduler status (zero disk writes, zero private health notes/signals)."""
    cur = float(time.time() if now_ts is None else now_ts)
    coord = AutoPushCoordinator(AutoPushStateStore(config.data_dir / "auto_push_state.json"))
    sched = SmartSpo2Scheduler(coord)
    snap = sched.status_snapshot(now_wall=cur)
    return {
        "enabled": bool(getattr(config, "mobile_smart_spo2_enabled", True)),
        "tier": snap["tier"],
        "mode": snap["mode"],
        "remainingSec": snap["remainingSec"],
        "effectiveAwakeIntervalSec": snap["effectiveAwakeIntervalSec"],
        "effectiveSleepIntervalSec": snap["effectiveSleepIntervalSec"],
        "windowOpen": snap["windowOpen"],
        "confirmedLowSpo2": snap["confirmedLowSpo2"],
    }


def get_spo2_scheduler_status(
    store: HealthRawStore,
    config: Config,
    *,
    force_eval: bool = False,
    min_force_gap_sec: float = 0.0,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Return full adaptive SmartSpO2 scheduler & physiological vigilance status for authenticated API/UI."""
    cur = float(time.time() if now_ts is None else now_ts)
    coord = AutoPushCoordinator(AutoPushStateStore(config.data_dir / "auto_push_state.json"))
    sched = SmartSpo2Scheduler(coord)
    eff_force = bool(force_eval)
    if eff_force and min_force_gap_sec > 0.0 and sched.last_eval_at > 0.0:
        if (cur - sched.last_eval_at) < float(min_force_gap_sec):
            eff_force = False
    snap = evaluate_physiological_vigilance(store, config, sched, now_ts=cur, force=eff_force)
    return {
        "ok": True,
        "enabled": bool(getattr(config, "mobile_smart_spo2_enabled", True)),
        "scheduler": snap,
    }


def set_spo2_manual_mode(
    store: HealthRawStore,
    config: Config,
    *,
    mode: str,
    duration_hours: float = 48.0,
    note: str = "",
    clear_auto: bool = True,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Manually toggle Sick/Elevated (`mode='sick'|'elevated'`) vs Normal (`mode='normal'`) SpO2 tier."""
    cur = float(time.time() if now_ts is None else now_ts)
    norm_mode = str(mode or "").strip().lower()
    if norm_mode not in ("sick", "elevated", "normal", "auto"):
        return {"ok": False, "error": "mode must be 'sick', 'elevated', 'normal', or 'auto'"}
    coord = AutoPushCoordinator(AutoPushStateStore(config.data_dir / "auto_push_state.json"))
    sched = SmartSpo2Scheduler(coord)
    if norm_mode in ("sick", "elevated"):
        snap = sched.set_manual_sick_mode(
            True,
            duration_hours=duration_hours,
            note=note,
            now_wall=cur,
        )
    elif norm_mode == "auto":
        sched.set_manual_sick_mode(False, clear_auto=False, snooze_auto_hours=0.0, now_wall=cur)
        sched.clear_auto_snooze()
        snap = evaluate_physiological_vigilance(store, config, sched, now_ts=cur, force=True)
    else:
        snap = sched.set_manual_sick_mode(
            False,
            clear_auto=bool(clear_auto),
            snooze_auto_hours=12.0 if clear_auto else 0.0,
            now_wall=cur,
        )
    return {
        "ok": True,
        "enabled": bool(getattr(config, "mobile_smart_spo2_enabled", True)),
        "scheduler": snap,
    }
