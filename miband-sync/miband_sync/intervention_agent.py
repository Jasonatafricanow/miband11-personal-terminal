"""Proactive Wearable Health Intervention Agent (Detect -> Recall -> Reason -> Guardrail -> Act -> Remember).

Closes the AI Systems Architect loop on top of Mi Band 11 physiological telemetry:
1. 28-day EWMA physiological baseline & readiness modeling over `health_raw.db` + `football.db`
2. Multi-signal anomaly detection with auditable SQLite evidence citations
3. Long-term episodic memory recall via MR-Mem TrueSpan v4.1.1 (isolated `health:wearable` scope)
   plus real-time semantic context via Statebar-MCP
4. Deterministic defense-in-depth safety guardrails (sleep/off-wrist, meeting, away/driving,
   per-signal cooldown, daily wrist budget, non-diagnostic medical boundary)
5. Grounded LLM reasoning (OpenAI-compatible JSON schema) with deterministic policy fallback
6. Multi-channel dispatch (Mi Band 11 SPPv2 outbox `desk_alert` + optional Agent webhook)
   and episodic memory writeback into MR-Mem & Statebar
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import sqlite3
import statistics
import time
import urllib.error
from bisect import bisect_right
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .aggregator import aggregate_day
from .band_bridge import load_water_state
from .config import Config
from .desk_coach import DeskCoach, load_pc_presence
from .football_bridge import build_football_dashboard_data
from .http_utils import post_json
from .memory_bridge import (
    MrMemClient,
    StatebarClient,
    recall_recent_illness_context,
    writeback_intervention_episode,
)
from .mobile_bridge import _is_phone_away_from_home, enqueue_mobile_outbox_command, load_mobile_host_state
from .raw_store import HealthRawStore

logger = logging.getLogger("miband_sync.intervention_agent")

INTERVENTION_LEDGER_FILE = "agent_intervention_ledger.json"
DEFAULT_MEDICAL_SAFETY_NOTE = (
    "仅作穿戴设备健康趋势与生活节律参考，不构成医疗诊断；若伴胸闷、头晕或持续不适请及时就医。"
)

_SEVERITY_RANK = {"low": 1, "medium": 2, "high": 3}

_ANOMALY_QUERY_TERMS: dict[str, str] = {
    "hrv_drop": "睡眠 HRV 下降 自主神经 恢复 熬夜 干预",
    "rhr_spike": "静息心率 偏高 疲劳 负荷 恢复",
    "sleep_debt": "睡眠不足 晚睡 作息 午休 精力",
    "acute_stress_sedentary": "高压力 久坐 呼吸 拉伸 喝水 放松",
    "spo2_dip": "血氧 偏低 呼吸 睡眠监测",
    "acute_load_mismatch": "运动负荷 足球 训练 减量 恢复 ACWR",
    "late_night_focus_cutoff": "熬夜 专注 通宵 作息 熔断 晚睡",
    "post_allnighter_noon_guard": "通宵 补觉 过午 起床 昼夜颠倒 午睡",
    "excessive_afternoon_nap": "午睡 午后补觉 睡眠碎片 昼夜节律",
    "circadian_sri_drift": "作息漂移 睡眠规律 SRI 生物钟 中点",
    "illness_recovery_watch": "感冒 发烧 生病 恢复 喝水 休息 HRV 血氧",
    "sleep_hr_elevation": "夜间心率 睡眠心率 发热 心动过速 感冒 恢复",
}


def _parse_hhmm_minutes(hhmm: str, default_min: int = 150) -> int:
    """Parse HH:MM string into minutes since midnight [0..1439]."""
    raw = str(hhmm or "").strip()
    if ":" not in raw:
        return default_min
    try:
        h_s, m_s = raw.split(":", 1)
        h, m = int(h_s), int(m_s)
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h * 60 + m
    except ValueError:
        pass
    return default_min


def _signed_bedtime_minutes(dt_local: datetime) -> int:
    """Return bedtime minutes relative to midnight: 18:00..23:59 -> [-360..-1], 00:00..17:59 -> [0..1079]."""
    m = dt_local.hour * 60 + dt_local.minute
    return m - 1440 if dt_local.hour >= 18 else m


def _atomic_write_json(path: Path, obj: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, ensure_ascii=False, indent=2) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _read_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def load_intervention_ledger(data_dir: Path, *, limit: int = 20) -> list[dict[str, Any]]:
    raw = _read_json(Path(data_dir) / INTERVENTION_LEDGER_FILE)
    entries = raw.get("entries") if isinstance(raw.get("entries"), list) else []
    return entries[-limit:] if limit > 0 else list(entries)


def _append_intervention_ledger(data_dir: Path, entry: dict[str, Any]) -> None:
    path = Path(data_dir) / INTERVENTION_LEDGER_FILE
    raw = _read_json(path)
    entries = raw.get("entries") if isinstance(raw.get("entries"), list) else []
    entries.append(entry)
    entries = entries[-100:]
    _atomic_write_json(path, {"entries": entries})


def _ewma(values: list[float], alpha: float = 0.22) -> float | None:
    clean = [float(v) for v in values if v is not None]
    if not clean:
        return None
    acc = clean[0]
    for v in clean[1:]:
        acc = alpha * v + (1.0 - alpha) * acc
    return acc


def compute_hrv_autonomic_metrics(
    history: list[dict[str, Any]],
    target_day: str,
) -> dict[str, Any]:
    """Plews & Buchheit sports-science HRV modeling: LnRMSSD, 7-day rolling mean/CV, and SWC (±0.5 SD)."""
    prior_ln = [
        math.log(float(h["sleepHrvMs"]))
        for h in history
        if h["date"] < target_day and h.get("sleepHrvMs") is not None and float(h["sleepHrvMs"]) > 0
    ]
    upto_ln = [
        math.log(float(h["sleepHrvMs"]))
        for h in history
        if h["date"] <= target_day and h.get("sleepHrvMs") is not None and float(h["sleepHrvMs"]) > 0
    ]
    cur_entry = next((h for h in reversed(history) if h["date"] == target_day), None)
    cur_hrv = float(cur_entry["sleepHrvMs"]) if (cur_entry and cur_entry.get("sleepHrvMs")) else None
    cur_ln = math.log(cur_hrv) if (cur_hrv is not None and cur_hrv > 0) else None

    last7 = upto_ln[-7:]
    avg_7d = (sum(last7) / float(len(last7))) if last7 else None
    sd_7d = (
        math.sqrt(sum((x - avg_7d) ** 2 for x in last7) / float(len(last7)))
        if (avg_7d is not None and len(last7) >= 2)
        else None
    )
    cv_7d_pct = (
        round(100.0 * sd_7d / avg_7d, 2)
        if (avg_7d is not None and sd_7d is not None and avg_7d > 1e-6)
        else None
    )

    base_ln = (sum(prior_ln) / float(len(prior_ln))) if prior_ln else None
    raw_sd = (
        math.sqrt(sum((x - base_ln) ** 2 for x in prior_ln) / float(len(prior_ln)))
        if (base_ln is not None and len(prior_ln) >= 2)
        else None
    )
    # Apply a physiological SD floor (0.08 ln units) during cold start to prevent tiny-sample false alarms
    eff_sd = max(0.08, raw_sd) if raw_sd is not None else (0.12 if base_ln is not None else None)
    swc_half = (0.5 * eff_sd) if eff_sd is not None else None
    swc_low = (base_ln - swc_half) if (base_ln is not None and swc_half is not None) else None
    swc_high = (base_ln + swc_half) if (base_ln is not None and swc_half is not None) else None
    z_score = (
        round((cur_ln - base_ln) / eff_sd, 2)
        if (cur_ln is not None and base_ln is not None and eff_sd and eff_sd > 1e-6)
        else None
    )

    status = "insufficient_data"
    if len(upto_ln) >= 2 and swc_low is not None and swc_high is not None:
        if len(last7) >= 4 and avg_7d is not None and avg_7d < swc_low and cv_7d_pct is not None and cv_7d_pct < 2.2:
            status = "sympathetic_saturation_risk"
        elif (cur_ln is not None and cur_ln < swc_low) or (avg_7d is not None and avg_7d < swc_low):
            status = "suppressed"
        elif avg_7d is not None and avg_7d > swc_high:
            status = "positive_adaptation"
        else:
            status = "normal"

    return {
        "currentLnRmssd": round(cur_ln, 3) if cur_ln is not None else None,
        "rolling7dLnRmssd": round(avg_7d, 3) if avg_7d is not None else None,
        "rolling7dCvPct": cv_7d_pct,
        "rolling7dSamples": len(last7),
        "baselineLnRmssd": round(base_ln, 3) if base_ln is not None else None,
        "baselineSd": round(eff_sd, 3) if eff_sd is not None else None,
        "swcLow": round(swc_low, 3) if swc_low is not None else None,
        "swcHigh": round(swc_high, 3) if swc_high is not None else None,
        "zScore": z_score,
        "autonomicStatus": status,
    }


def _circular_mean_sd_minutes(mins_of_day: list[float]) -> tuple[str | None, float | None]:
    """Compute circular mean HH:MM and circular standard deviation (minutes) across midnight-wrapping times."""
    if not mins_of_day:
        return (None, None)
    two_pi = 2.0 * math.pi
    sin_s = sum(math.sin(two_pi * m / 1440.0) for m in mins_of_day) / float(len(mins_of_day))
    cos_s = sum(math.cos(two_pi * m / 1440.0) for m in mins_of_day) / float(len(mins_of_day))
    r = min(1.0, max(1e-9, math.hypot(sin_s, cos_s)))
    ang = math.atan2(sin_s, cos_s)
    if ang < 0:
        ang += two_pi
    mean_min = int(round(ang * 1440.0 / two_pi)) % 1440
    mean_hhmm = f"{mean_min // 60:02d}:{mean_min % 60:02d}"
    if len(mins_of_day) < 2:
        return (mean_hhmm, 0.0)
    # Circular SD in radians = sqrt(-2 * ln(R)) -> convert to minutes
    circ_sd_rad = math.sqrt(max(0.0, -2.0 * math.log(r)))
    circ_sd_min = round(circ_sd_rad * 1440.0 / two_pi, 1)
    return (mean_hhmm, circ_sd_min)


def compute_sleep_regularity_index(
    store: HealthRawStore,
    config: Config,
    *,
    as_of_date: str | None = None,
    window_days: int = 14,
) -> dict[str, Any]:
    """Compute Phillips et al. (2017) / Windred et al. (2024) Sleep Regularity Index (SRI, 0..100).

    SRI = -100 + (200 / (M * (N - 1))) * sum_{j,i} I(s_{i,j} == s_{i+1,j}),
    measuring probability of being in the identical sleep/wake state 24h apart across all 1,440 min/day.
    """
    tz = config.tzinfo
    anchor_str = as_of_date or datetime.now(tz).strftime("%Y-%m-%d")
    try:
        anchor_date = datetime.strptime(anchor_str, "%Y-%m-%d").date()
    except ValueError:
        anchor_date = datetime.now(tz).date()
        anchor_str = anchor_date.strftime("%Y-%m-%d")

    win_n = max(3, min(30, int(window_days)))
    start_date = anchor_date - timedelta(days=win_n - 1)
    day_list = [(start_date + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(win_n)]
    day_index = {d: i for i, d in enumerate(day_list)}

    win_start_ms = int(datetime(start_date.year, start_date.month, start_date.day, tzinfo=tz).timestamp() * 1000)
    win_end_ms = int(
        (datetime(anchor_date.year, anchor_date.month, anchor_date.day, tzinfo=tz) + timedelta(days=1)).timestamp() * 1000
    )

    episodes = store.list_merged_sleep_episodes(device_id=config.device_id, limit_rows=120, merge_gap_min=15)
    days_with_sleep: set[str] = set()
    asleep_mins: set[int] = set()
    obs_lo_min: int | None = None
    obs_hi_min: int | None = None
    main_midpoints: list[float] = []
    main_bedtimes: list[float] = []
    main_waketimes: list[float] = []
    main_ep_records: list[dict[str, Any]] = []
    cutoff_min = _parse_hhmm_minutes(getattr(config, "circadian_cutoff_hhmm", "02:30"), default_min=150)
    late_wake_hour = int(getattr(config, "circadian_late_wake_hour", 12) or 12)

    for ep in episodes:
        st_ms = int(ep["start_ts_ms"])
        wk_ms = int(ep["wakeup_ts_ms"])
        if wk_ms <= win_start_ms or st_ms >= win_end_ms:
            continue
        cl_st = max(st_ms, win_start_ms)
        cl_wk = min(wk_ms, win_end_ms)
        m_start = cl_st // 60_000
        m_end = cl_wk // 60_000
        if m_end <= m_start:
            continue
        obs_lo_min = m_start if obs_lo_min is None else min(obs_lo_min, m_start)
        obs_hi_min = m_end if obs_hi_min is None else max(obs_hi_min, m_end)
        for m_cur in range(m_start, m_end):
            asleep_mins.add(m_cur)
        wk_day = datetime.fromtimestamp(cl_wk / 1000.0, tz=timezone.utc).astimezone(tz).strftime("%Y-%m-%d")
        if wk_day in day_index:
            days_with_sleep.add(wk_day)

        # Track main-sleep (>=150m) onset/midpoint/wakeup for circadian drift / social jetlag
        dur_min = int(ep.get("total_min") or ((wk_ms - st_ms) // 60_000))
        if dur_min >= 150 and st_ms >= win_start_ms - 12 * 3600_000 and wk_ms <= win_end_ms:
            st_loc = datetime.fromtimestamp(st_ms / 1000.0, tz=timezone.utc).astimezone(tz)
            wk_loc = datetime.fromtimestamp(wk_ms / 1000.0, tz=timezone.utc).astimezone(tz)
            mid_loc = datetime.fromtimestamp(((st_ms + wk_ms) / 2.0) / 1000.0, tz=timezone.utc).astimezone(tz)
            main_bedtimes.append(float(st_loc.hour * 60 + st_loc.minute))
            main_waketimes.append(float(wk_loc.hour * 60 + wk_loc.minute))
            main_midpoints.append(float(mid_loc.hour * 60 + mid_loc.minute))
            main_ep_records.append(
                {
                    "wakeDay": wk_loc.strftime("%Y-%m-%d"),
                    "startMs": st_ms,
                    "wakeMs": wk_ms,
                    "durMin": dur_min,
                    "bedSignedMin": _signed_bedtime_minutes(st_loc),
                    "wakeHour": wk_loc.hour + wk_loc.minute / 60.0,
                    "startHHMM": st_loc.strftime("%H:%M"),
                    "wakeHHMM": wk_loc.strftime("%H:%M"),
                }
            )

    # Deduplicate to longest main-sleep per wakeDay for longitudinal drift tail stats
    by_wake_day: dict[str, dict[str, Any]] = {}
    for rec in main_ep_records:
        wd = rec["wakeDay"]
        if wd not in by_wake_day or rec["durMin"] > by_wake_day[wd]["durMin"]:
            by_wake_day[wd] = rec
    ordered_mains = [by_wake_day[d] for d in sorted(by_wake_day)]

    jumps_ge_2h = 0
    for idx in range(1, len(ordered_mains)):
        prev_d = datetime.strptime(ordered_mains[idx - 1]["wakeDay"], "%Y-%m-%d").date()
        cur_d = datetime.strptime(ordered_mains[idx]["wakeDay"], "%Y-%m-%d").date()
        if (cur_d - prev_d).days == 1:
            if abs(ordered_mains[idx]["bedSignedMin"] - ordered_mains[idx - 1]["bedSignedMin"]) >= 120:
                jumps_ge_2h += 1

    late_ge_0300 = sum(1 for rec in ordered_mains if 180 <= rec["bedSignedMin"] < 720)
    allnighters_ge_0400 = sum(1 for rec in ordered_mains if 240 <= rec["bedSignedMin"] < 720)
    post_noon_wakes = sum(1 for rec in ordered_mains if late_wake_hour <= rec["wakeHour"] < 20.0)
    consecutive_late = 0
    for rec in reversed(ordered_mains):
        if cutoff_min <= rec["bedSignedMin"] < 720:
            consecutive_late += 1
        else:
            break

    # Exact Phillips (2017) contiguous 24h-pair comparison over observed span [obs_lo_min .. obs_hi_min],
    # avoiding artificial midnight/first-day/today-cutoff edge distortion.
    pair_matches = 0
    pair_total = 0
    day_pairs = 0
    if obs_lo_min is not None and obs_hi_min is not None and (obs_hi_min - obs_lo_min) > 1440:
        for m_cur in range(obs_lo_min, obs_hi_min - 1440):
            s0 = m_cur in asleep_mins
            s1 = (m_cur + 1440) in asleep_mins
            if s0 == s1:
                pair_matches += 1
            pair_total += 1
        day_pairs = max(1, pair_total // 1440)

    sri_score: float | None = None
    preliminary_tier = "insufficient_data"
    statistically_valid = day_pairs >= 6
    if pair_total >= 720:
        raw_sri = -100.0 + 200.0 * (pair_matches / float(pair_total))
        sri_score = round(max(0.0, min(100.0, raw_sri)), 1)
        preliminary_tier = (
            "excellent"
            if sri_score >= 80.0
            else ("good" if sri_score >= 65.0 else ("irregular" if sri_score >= 45.0 else "fragmented"))
        )
    tier = preliminary_tier if statistically_valid else ("preliminary" if sri_score is not None else "insufficient_data")

    avg_mid, mid_sd_min = _circular_mean_sd_minutes(main_midpoints)
    avg_bed, _ = _circular_mean_sd_minutes(main_bedtimes)
    avg_wake, _ = _circular_mean_sd_minutes(main_waketimes)

    drift_risk = "low"
    if (
        (statistically_valid and sri_score is not None and sri_score < 50.0)
        or allnighters_ge_0400 >= 3
        or (post_noon_wakes >= 2 and jumps_ge_2h >= 2)
    ):
        drift_risk = "severe"
    elif (
        (statistically_valid and sri_score is not None and sri_score < 60.0)
        or allnighters_ge_0400 >= 2
        or jumps_ge_2h >= 2
        or (len(ordered_mains) >= 3 and mid_sd_min is not None and mid_sd_min >= 120.0)
    ):
        drift_risk = "high"
    elif (
        consecutive_late >= 2
        or late_ge_0300 >= 2
        or post_noon_wakes >= 1
        or (mid_sd_min is not None and mid_sd_min >= 75.0)
    ):
        drift_risk = "moderate"

    return {
        "windowDays": win_n,
        "observedSleepDays": len(days_with_sleep),
        "consecutivePairs": day_pairs,
        "minRecommendedPairs": 6,
        "statisticallyValid": statistically_valid,
        "sriScore": sri_score,
        "tier": tier,
        "preliminaryTier": preliminary_tier,
        "avgBedtime": avg_bed,
        "avgMidpoint": avg_mid,
        "avgWakeTime": avg_wake,
        "midpointSdMin": mid_sd_min,
        "recentBedtimeJumpsGe2h": jumps_ge_2h,
        "recentLateNightsGe0300": late_ge_0300,
        "recentAllNightersGe0400": allnighters_ge_0400,
        "recentPostNoonWakes": post_noon_wakes,
        "consecutiveLateNights": consecutive_late,
        "driftRiskLevel": drift_risk,
    }


def evaluate_circadian_guardrails(
    store: HealthRawStore,
    config: Config,
    *,
    as_of_date: str | None = None,
    now_ts: float | None = None,
    band_state: dict[str, Any] | None = None,
    pc_presence: dict[str, Any] | None = None,
    seated_min: int = 0,
    sleep_regularity: dict[str, Any] | None = None,
    illness_active: bool = False,
) -> dict[str, Any]:
    """Evaluate personalized circadian guardrails grounded in 5-year longitudinal patterns:

    1. Late-night focus circuit-breaker (default 02:30 cutoff, escalates at 03:30+ or >=2 consecutive late nights)
    2. Post-all-nighter anti-post-noon lock-in (strictly scoped to overnight/morning `sleep_main`)
       + separate `excessive_afternoon_nap` guard (modulated gently during active illness recovery)
    3. Rolling 14-day SRI & circadian drift monitoring (captures both sustained chaos and cold-start jumps)
    """
    tz = config.tzinfo
    cur_ts = float(time.time() if now_ts is None else now_ts)
    now_loc = datetime.fromtimestamp(cur_ts, tz=timezone.utc).astimezone(tz)
    now_day = now_loc.strftime("%Y-%m-%d")
    target_day = as_of_date or now_day
    is_live_today = target_day == now_day

    sri = (
        sleep_regularity
        if sleep_regularity is not None
        else compute_sleep_regularity_index(store, config, as_of_date=target_day, window_days=14)
    )
    cutoff_min = _parse_hhmm_minutes(getattr(config, "circadian_cutoff_hhmm", "02:30"), default_min=150)
    cutoff_hhmm = f"{cutoff_min // 60:02d}:{cutoff_min % 60:02d}"
    late_wake_hour = int(getattr(config, "circadian_late_wake_hour", 12) or 12)
    target_sleep_h = float(getattr(config, "circadian_target_sleep_hours", 7.25) or 7.25)

    bstate = band_state or {}
    b_st = str(bstate.get("state") or "UNKNOWN")
    is_sleeping_or_off = b_st in ("SLEEP", "SUSPECTED_SLEEP", "OFF_WRIST") or bool(bstate.get("sleep_signal"))
    is_explicitly_awake = b_st in ("AWAKE_SEDENTARY", "ACTIVE_LIGHT", "ACTIVE_MODERATE", "ACTIVE_VIGOROUS")
    live_hr = int(bstate.get("hr") or 0)

    pc_active = False
    if isinstance(pc_presence, dict) and bool(pc_presence.get("online")):
        idle_s = pc_presence.get("idleSec")
        pc_active = (idle_s is None) or (float(idle_s) <= 600.0)

    # Separate primary overnight/morning sleeps (`start < 11:00` or previous night `>= 20:00`) from
    # daytime afternoon naps (`11:00 <= start < 19:00`) so a long afternoon nap NEVER falsely triggers
    # `post_allnighter_noon_guard` ("过午起床").
    episodes = store.list_merged_sleep_episodes(device_id=config.device_id, limit_rows=30, merge_gap_min=15)
    target_mains: list[dict[str, Any]] = []
    afternoon_naps: list[dict[str, Any]] = []
    for ep in episodes:
        st_ms = int(ep["start_ts_ms"])
        wk_ms = int(ep["wakeup_ts_ms"])
        dur_min = int(ep.get("total_min") or ((wk_ms - st_ms) // 60_000))
        st_loc = datetime.fromtimestamp(st_ms / 1000.0, tz=timezone.utc).astimezone(tz)
        wk_loc = datetime.fromtimestamp(wk_ms / 1000.0, tz=timezone.utc).astimezone(tz)
        wk_day = wk_loc.strftime("%Y-%m-%d")
        if wk_day != target_day:
            continue
        item = {
            "startLoc": st_loc,
            "wakeLoc": wk_loc,
            "durMin": dur_min,
            "bedSignedMin": _signed_bedtime_minutes(st_loc),
            "wakeHour": wk_loc.hour + wk_loc.minute / 60.0,
        }
        is_afternoon_start = 11 <= st_loc.hour < 19
        is_evening_same_day = st_loc.strftime("%Y-%m-%d") == target_day and st_loc.hour >= 19
        if is_afternoon_start and dur_min >= 20:
            afternoon_naps.append(item)
        elif not is_evening_same_day and dur_min >= 120:
            target_mains.append(item)

    afternoon_long_nap = any(n["durMin"] >= 90 for n in afternoon_naps)
    total_afternoon_nap_min = sum(n["durMin"] for n in afternoon_naps)

    already_slept_tonight = any(m["wakeLoc"] <= now_loc for m in target_mains)
    active_signals: list[dict[str, Any]] = []

    # 1. Late-night focus circuit-breaker (live clock in [cutoff_min .. 05:30], strictly awake, hasn't slept yet)
    now_min = now_loc.hour * 60 + now_loc.minute
    if is_live_today and (cutoff_min <= now_min <= 330) and not is_sleeping_or_off and not already_slept_tonight:
        has_focus_evidence = pc_active or (is_explicitly_awake and (live_hr >= 68 or int(seated_min) >= 20))
        if has_focus_evidence:
            consec_late = int(sri.get("consecutiveLateNights") or 0)
            elapsed_past = now_min - cutoff_min
            is_emergency = elapsed_past >= 60  # e.g. >= 03:30
            sev = "high" if (is_emergency or consec_late >= 2) else "medium"
            tier = "emergency_stop_loss" if is_emergency else ("consecutive_late_high" if consec_late >= 2 else "cutoff_warn")
            src_hint = "电脑持续活跃" if pc_active else f"手环清醒(心率{live_hr or '--'})"
            consec_note = f"且已连续 {consec_late} 晚晚睡" if consec_late >= 2 else ""
            if is_emergency:
                ev = (
                    f"已过 {now_loc.strftime('%H:%M')}（超 {cutoff_hhmm} 熔断线 {elapsed_past} 分钟，{src_hint}），"
                    f"进入通宵高危区；请立刻入睡并把闹钟掐在 11:00 前，绝不过午起"
                )
            else:
                ev = (
                    f"当前 {now_loc.strftime('%H:%M')} 已越过 {cutoff_hhmm} 专注熔断线（{src_hint}{consec_note}），"
                    f"建议立即收工入睡避免滑向通宵"
                )
            active_signals.append(
                {
                    "code": "late_night_focus_cutoff",
                    "severity": sev,
                    "tier": tier,
                    "metric": "localClockMin",
                    "observed": now_loc.strftime("%H:%M"),
                    "baseline": cutoff_hhmm,
                    "deltaPct": round(100.0 * elapsed_past / max(1.0, float(cutoff_min)), 1),
                    "evidence": ev,
                }
            )

    # 2. Post-all-nighter anti-post-noon lock-in (primary overnight/morning sleep ONLY)
    daytime_awake_ok = (not is_live_today) or ((8 * 60 <= now_min <= 22 * 60) and not is_sleeping_or_off)
    if target_mains and daytime_awake_ok:
        primary_main = max(target_mains, key=lambda x: x["durMin"])
        bed_s = primary_main["bedSignedMin"]
        wk_h = primary_main["wakeHour"]
        dur_h = round(primary_main["durMin"] / 60.0, 2)

        if late_wake_hour <= wk_h < 20.0 and bed_s >= 180:
            active_signals.append(
                {
                    "code": "post_allnighter_noon_guard",
                    "severity": "high",
                    "tier": "post_noon_wake",
                    "metric": "wakeHour",
                    "observed": primary_main["wakeLoc"].strftime("%H:%M"),
                    "baseline": f"<{late_wake_hour:02d}:00",
                    "deltaPct": round(100.0 * (wk_h - late_wake_hour) / max(1.0, float(late_wake_hour)), 1),
                    "evidence": (
                        f"{target_day} 主睡醒于 {primary_main['wakeLoc'].strftime('%H:%M')}（过午 {late_wake_hour:02d}:00 锁死红线；"
                        f"历史显示过午起次晚再熬到 04:00 概率飙升至 ~35%），下午严禁补觉，今晚 00:30-01:30 准时入睡"
                    ),
                }
            )
        elif 240 <= bed_s < 720 and dur_h < 6.0:
            active_signals.append(
                {
                    "code": "post_allnighter_noon_guard",
                    "severity": "high",
                    "tier": "allnighter_short_sleep",
                    "metric": "bedtime+sleepHours",
                    "observed": f"{primary_main['startLoc'].strftime('%H:%M')}/{dur_h:.1f}h",
                    "baseline": f"<02:30/{target_sleep_h:.1f}h",
                    "deltaPct": round(100.0 * (dur_h - target_sleep_h) / target_sleep_h, 1),
                    "evidence": (
                        f"{target_day} 极晚入睡（{primary_main['startLoc'].strftime('%H:%M')}）且仅睡 {dur_h:.1f}h，"
                        f"今日下午最多小憩 20-30 分钟、切忌长补觉，把睡压留给今晚 00:30-01:30 一次性补满"
                    ),
                }
            )
        elif is_live_today and dur_h < 5.5 and (12 * 60 + 30 <= now_min <= 16 * 60 + 30) and not afternoon_long_nap:
            active_signals.append(
                {
                    "code": "post_allnighter_noon_guard",
                    "severity": "low" if illness_active else "medium",
                    "tier": "short_main_afternoon_nap_guard",
                    "metric": "mainSleepHours",
                    "observed": dur_h,
                    "baseline": target_sleep_h,
                    "deltaPct": round(100.0 * (dur_h - target_sleep_h) / target_sleep_h, 1),
                    "evidence": (
                        f"{target_day} 主睡眠仅 {dur_h:.1f}h（目标 {target_sleep_h:.1f}h）；"
                        + (
                            "当前处于病程恢复期，可适度午休 45-60 分钟补充体力，但仍建议避免超过 90 分钟"
                            if illness_active
                            else "午后易昏睡：小憩请掐 25 分钟闹钟，避免睡满 2-3h 清空今晚睡压导致凌晨早醒"
                        )
                    ),
                }
            )

    # 2b. Dedicated Excessive Afternoon Nap Guard (distinct from overnight post-noon wake!)
    if afternoon_naps and (afternoon_long_nap or total_afternoon_nap_min >= 110):
        longest_nap = max(afternoon_naps, key=lambda x: x["durMin"])
        nap_min = int(longest_nap["durMin"])
        nap_span = f"{longest_nap['startLoc'].strftime('%H:%M')}-{longest_nap['wakeLoc'].strftime('%H:%M')}"
        if illness_active:
            nap_sev = "medium" if nap_min >= 135 else "low"
            nap_tier = "illness_modulated_long_nap"
            nap_ev = (
                f"{target_day} 午后补觉 {nap_min}m（{nap_span}，超常规 90m 上限）；"
                f"当前处于病程恢复期可适度放宽卧床补觉，但建议明日控制在 45-60m 内以防清空晚间睡压导致早醒"
            )
        else:
            nap_sev = "high" if (nap_min >= 120 or (longest_nap["wakeHour"] >= 16.0 and nap_min >= 90)) else "medium"
            nap_tier = "excessive_nap_gt120m" if nap_min >= 120 else "excessive_nap_gt90m"
            nap_ev = (
                f"{target_day} 午后补觉过长 {nap_min}m（{nap_span}，常规上限 30-45m / 警戒 90m），"
                f"易大幅消耗腺苷睡压导致今晚入睡延迟或半夜早醒；建议把补觉收口在 30m 内"
            )
        active_signals.append(
            {
                "code": "excessive_afternoon_nap",
                "severity": nap_sev,
                "tier": nap_tier,
                "metric": "afternoonNapMin",
                "observed": nap_min,
                "baseline": 45,
                "deltaPct": round(100.0 * (nap_min - 45.0) / 45.0, 1),
                "illnessModulated": bool(illness_active),
                "evidence": nap_ev,
            }
        )

    # 3. Rolling 14-day SRI & circadian drift signal
    sri_val = sri.get("sriScore")
    sri_valid = bool(sri.get("statisticallyValid"))
    jumps2h = int(sri.get("recentBedtimeJumpsGe2h") or 0)
    allnighters = int(sri.get("recentAllNightersGe0400") or 0)
    post_noon = int(sri.get("recentPostNoonWakes") or 0)
    mid_sd = sri.get("midpointSdMin")
    obs_days = int(sri.get("observedSleepDays") or 0)

    if sri_valid and sri_val is not None and float(sri_val) < 60.0:
        sev = "high" if float(sri_val) < 50.0 else "medium"
        active_signals.append(
            {
                "code": "circadian_sri_drift",
                "severity": sev,
                "tier": "sri_low_14d",
                "metric": "sriScore14d",
                "observed": float(sri_val),
                "baseline": 76.5,
                "deltaPct": round(100.0 * (float(sri_val) - 76.5) / 76.5, 1),
                "evidence": (
                    f"近14天睡眠规律指数 SRI={sri_val:.1f}/100（警戒线 <60，5年个人均值 76.5；"
                    f"入睡跳变>=2h共{jumps2h}次、>=04:00共{allnighters}晚、过午起{post_noon}次）"
                ),
            }
        )
    elif (jumps2h >= 2) or (allnighters >= 2) or (obs_days >= 3 and mid_sd is not None and float(mid_sd) >= 120.0):
        sev = "high" if (allnighters >= 3 or (jumps2h >= 3 and post_noon >= 1)) else "medium"
        sri_note = f"初步SRI={sri_val:.1f}" if sri_val is not None else "SRI累积中"
        sd_note = f"睡眠中点波动SD={mid_sd:.0f}m" if mid_sd is not None else ""
        active_signals.append(
            {
                "code": "circadian_sri_drift",
                "severity": sev,
                "tier": "early_drift_warning",
                "metric": "midpointSdMin",
                "observed": float(mid_sd) if mid_sd is not None else float(jumps2h),
                "baseline": 60.0,
                "deltaPct": round(100.0 * ((float(mid_sd) - 60.0) / 60.0), 1) if mid_sd is not None else 100.0,
                "evidence": (
                    f"作息漂移预警（{sri_note}，{sd_note}，近14天入睡跳变>=2h共{jumps2h}次、"
                    f">=04:00共{allnighters}晚、过午起{post_noon}次）"
                ),
            }
        )

    risk_status = "normal"
    if any(s["severity"] == "high" for s in active_signals):
        risk_status = "high_risk"
    elif active_signals:
        risk_status = "warning"

    return {
        "date": target_day,
        "status": risk_status,
        "cutoffHHMM": cutoff_hhmm,
        "lateWakeHour": late_wake_hour,
        "targetSleepHours": target_sleep_h,
        "sriScore": sri_val,
        "sriStatisticallyValid": sri_valid,
        "driftRiskLevel": sri.get("driftRiskLevel", "low"),
        "recentBedtimeJumpsGe2h": jumps2h,
        "recentAllNightersGe0400": allnighters,
        "recentPostNoonWakes": post_noon,
        "consecutiveLateNights": int(sri.get("consecutiveLateNights") or 0),
        "activeSignals": active_signals,
        "summary": active_signals[0]["evidence"] if active_signals else f"作息护栏平稳（熔断线 {cutoff_hhmm}，过午红线 {late_wake_hour:02d}:00）",
    }


def evaluate_live_circadian_wrist_alert(
    store: HealthRawStore,
    config: Config,
    *,
    band_state: dict[str, Any],
    pc_presence: dict[str, Any] | None,
    away_from_home: bool,
    state_coord: Any,
    seated_min: int = 0,
    now_ts: float | None = None,
) -> dict[str, Any] | None:
    """Fast heartbeat-safe circadian wrist alert dispatcher (02:30 cutoff + anti-post-noon guard).

    Persists dedup markers in `state_coord` meta section `circadianGuard` so restarts never double-fire
    and each night/day stays strictly rate-limited (max 2 late-night / 1 daytime alert).
    """
    if not getattr(config, "circadian_guard_enabled", True):
        return None
    cur_ts = float(time.time() if now_ts is None else now_ts)
    tz = config.tzinfo
    now_loc = datetime.fromtimestamp(cur_ts, tz=timezone.utc).astimezone(tz)
    local_day = now_loc.strftime("%Y-%m-%d")

    b_st = str((band_state or {}).get("state") or "UNKNOWN")
    if b_st in ("SLEEP", "SUSPECTED_SLEEP", "OFF_WRIST") or bool((band_state or {}).get("sleep_signal")):
        return None
    if isinstance(pc_presence, dict) and bool(pc_presence.get("inMeeting")):
        return None

    circ = evaluate_circadian_guardrails(
        store,
        config,
        as_of_date=local_day,
        now_ts=cur_ts,
        band_state=band_state,
        pc_presence=pc_presence,
        seated_min=seated_min,
    )
    # Only wrist-interrupt on actionable acute rules (not background SRI drift summaries)
    acute = [s for s in circ.get("activeSignals", []) if s["code"] in ("late_night_focus_cutoff", "post_allnighter_noon_guard")]
    if not acute:
        return None

    sig = acute[0]
    code = str(sig["code"])
    tier = str(sig.get("tier") or "default")
    # Daytime nap/noon alerts respect away_from_home (don't buzz while driving/outside);
    # late-night cutoff still fires if user is actively at PC or awake indoors past 02:30.
    if code == "post_allnighter_noon_guard" and away_from_home:
        return None

    meta = dict(state_coord.get_meta_section("circadianGuard") or {})
    sent_keys = dict(meta.get("sentKeys") or {})
    # Prune stale keys older than 3 days
    cutoff_prune = cur_ts - 3 * 86400.0
    sent_keys = {k: v for k, v in sent_keys.items() if float(v or 0.0) >= cutoff_prune}

    dedup_key = f"{local_day}:{code}:{tier}"
    if dedup_key in sent_keys:
        return None

    # Enforce >= 55 min spacing between late_night_focus_cutoff stage 1 & stage 2
    if code == "late_night_focus_cutoff":
        last_ln = float(meta.get("lastLateNightTs") or 0.0)
        if last_ln > 0 and (cur_ts - last_ln) < 55 * 60.0:
            return None
        meta["lastLateNightTs"] = round(cur_ts, 1)

    # Daytime anti-post-noon / nap guard fires at most ONCE per day across all tiers
    if code == "post_allnighter_noon_guard":
        if str(meta.get("lastNoonGuardDay") or "") == local_day:
            return None
        meta["lastNoonGuardDay"] = local_day

    if code == "late_night_focus_cutoff":
        if tier == "emergency_stop_loss":
            title = "防通宵紧急止损"
            body = "已过03:30！立刻停手睡觉，闹钟掐11:00前，绝不过午起。"
        else:
            title = f"{circ['cutoffHHMM']} 专注熔断"
            body = "已过晚睡滑坡线，停手洗漱入睡，避免滑向通宵锁死。"
    else:
        if tier == "post_noon_wake":
            title = "过午起床·防锁死"
            body = "今天醒过12:00，下午严禁补觉，今晚01:00准时入睡拉回。"
        elif tier == "allnighter_short_sleep":
            title = "通宵次日止损"
            body = "昨晚熬夜短睡，下午最多小憩25分钟，睡压留给今晚。"
        else:
            title = "午后控睡提醒"
            body = "昨晚主睡偏短，午睡请掐25分钟闹钟，防今晚早醒反弹。"

    sent_keys[dedup_key] = round(cur_ts, 1)
    meta["sentKeys"] = sent_keys
    state_coord.set_meta_section("circadianGuard", meta)

    trace_id = hashlib.sha256(f"{dedup_key}:{int(cur_ts)}".encode()).hexdigest()[:12]
    _append_intervention_ledger(
        config.data_dir,
        {
            "traceId": trace_id,
            "ts": round(cur_ts, 1),
            "timestamp": now_loc.replace(microsecond=0).isoformat(),
            "date": local_day,
            "fingerprint": hashlib.sha256(dedup_key.encode("utf-8")).hexdigest()[:12],
            "anomalyCodes": [code],
            "readinessScore": None,
            "channel": "band_wrist",
            "action": f"circadian_{tier}",
            "reasoner": "circadian_guardrail",
            "dryRun": False,
            "suppressedBy": [],
            "wristQueued": True,
            "memoryWritebackOk": False,
        },
    )

    return {
        "type": "desk_alert",
        "title": title[:16],
        "body": body[:80],
        "appName": "作息护栏",
        "launchRpk": "",
        "reason": f"circadian:{code}:{tier}",
        "traceId": trace_id,
    }


def compute_hr_motion_residuals(
    act_rows: list[dict[str, Any]],
    *,
    tz: Any = None,
    sleep_windows: list[tuple[int, int]] | list[tuple[int, int, str]] | None = None,
    workout_windows: list[tuple[int, int]] | None = None,
    post_workout_recovery_min: int = 45,
    min_bucket_samples: int = 15,
    residual_bpm_thresh: float = 22.0,
    z_thresh: float = 2.5,
    min_episode_min: int = 3,
) -> dict[str, Any]:
    """Brage (2004) / HR-Flex personal HR-vs-raw_intensity residual analyzer with 3-tier context separation.

    Separates low-motion (`raw_intensity <= 1, steps < 30`) into three physiological layers when context windows
    are provided:
    1. `sleep` (inside `sleep_windows`): dedicated nocturnal baseline (catching nocturnal fever/tachycardia that
       mixed sleep+awake `Bucket 0` thresholds mask).
    2. `post_workout` (during workout or within `post_workout_recovery_min` after `workout_windows` end):
       tracked separately as normal EPOC recovery (`POST_WORKOUT_RECOVERY`) so it is never conflated with
       unexplained non-mechanical stress/illness spikes.
    3. `awake_sedentary`: daytime resting baseline (`NON_MECH_HR_ELEV`).
    """
    norm_sleep: list[tuple[int, int, str]] = []
    for item in (sleep_windows or []):
        a, b = int(item[0]), int(item[1])
        if b <= a:
            continue
        wd = str(item[2]) if len(item) >= 3 and item[2] else ""
        if not wd and tz is not None:
            wd = datetime.fromtimestamp(b / 1000.0, tz=timezone.utc).astimezone(tz).strftime("%Y-%m-%d")
        norm_sleep.append((a, b, wd))
    norm_sleep.sort(key=lambda x: (x[0], x[1]))

    rec_ms = max(0, int(post_workout_recovery_min)) * 60_000
    norm_post_wk = sorted((int(a), int(b) + rec_ms) for a, b in (workout_windows or []) if int(b) > int(a))
    has_context_windows = bool(norm_sleep or norm_post_wk)

    def _match_sleep(ts_i: int) -> str | None:
        for a, b, wd in norm_sleep:
            if a <= ts_i <= b:
                return wd
            if a > ts_i:
                break
        return None

    def _in_windows(ts_i: int, wins: list[tuple[int, int]]) -> bool:
        for a, b in wins:
            if a <= ts_i <= b:
                return True
            if a > ts_i:
                break
        return False

    dedup_rows: dict[int, tuple[int, str, float, int, int, str, str]] = {}
    mech_ts_set: set[int] = set()
    for r in act_rows:
        if r.get("is_worn") == 0:
            continue
        ts_ms = r.get("ts_ms")
        if ts_ms is None:
            continue
        ts_i = int(ts_ms)
        inten_raw = r.get("raw_intensity")
        steps = max(0, int(r.get("steps") or 0))
        # Record mechanical activity timestamps across ALL worn rows (even during PPG HR dropout!)
        if (inten_raw is not None and int(inten_raw) >= 2) or steps >= 30:
            mech_ts_set.add(ts_i)
        hr = r.get("heart_rate")
        if hr is None or inten_raw is None:
            continue
        hr_f = float(hr)
        if not (math.isfinite(hr_f) and 35.0 <= hr_f <= 220.0):
            continue
        b = min(6, max(0, int(inten_raw)))
        ld = str(r.get("local_date") or "")
        if not ld and tz is not None:
            ld = datetime.fromtimestamp(ts_i / 1000.0, tz=timezone.utc).astimezone(tz).strftime("%Y-%m-%d")
        wake_d = ""
        sleep_wd = _match_sleep(ts_i) if norm_sleep else None
        if sleep_wd is not None:
            ctx = "sleep"
            wake_d = sleep_wd or ld
        elif norm_post_wk and _in_windows(ts_i, norm_post_wk):
            ctx = "post_workout"
        else:
            ctx = "awake_sedentary"
        dedup_rows[ts_i] = (ts_i, ld, hr_f, b, steps, ctx, wake_d)

    mech_timestamps = sorted(mech_ts_set)
    valid_rows = [dedup_rows[k] for k in sorted(dedup_rows.keys())]
    buckets: dict[int, list[float]] = {}
    ctx_buckets: dict[str, list[float]] = {"sleep": [], "awake_sedentary": [], "post_workout": []}
    for _ts_ms, _ld, hr_f, b, steps, ctx, _wd in valid_rows:
        # Exclude anomalous high-step minutes from low-motion resting baseline calibration (b <= 1)
        if b <= 1 and steps >= 30:
            continue
        if b <= 1:
            ctx_buckets[ctx].append(hr_f)
            # Keep both sleep and post-workout EPOC minutes strictly OUT of awake intensity buckets (b <= 1)
            if ctx == "awake_sedentary":
                buckets.setdefault(b, []).append(hr_f)
        else:
            buckets.setdefault(b, []).append(hr_f)

    def _fit_robust(vals: list[float]) -> tuple[float, float, dict[str, Any]] | None:
        if len(vals) < min_bucket_samples:
            return None
        svals = sorted(vals)
        med = statistics.median(svals)
        mad = statistics.median([abs(v - med) for v in svals])
        sigma = max(5.0, 1.4826 * mad)
        return med, sigma, {"medianHr": round(med, 1), "madSigma": round(sigma, 1), "samples": len(svals)}

    baseline: dict[str, dict[str, Any]] = {}
    bucket_stats: dict[int, tuple[float, float]] = {}
    for b in sorted(buckets.keys()):
        fitted = _fit_robust(buckets[b])
        if fitted is None:
            continue
        med, sigma, meta = fitted
        bucket_stats[b] = (med, sigma)
        key = "6+" if b == 6 else str(b)
        baseline[key] = meta

    context_baselines: dict[str, dict[str, Any]] = {}
    ctx_stats: dict[str, tuple[float, float]] = {}
    for ck in ("sleep", "awake_sedentary"):
        fitted = _fit_robust(ctx_buckets[ck])
        if fitted is not None:
            ctx_stats[ck] = (fitted[0], fitted[1])
            context_baselines[ck] = fitted[2]
    if ctx_buckets["post_workout"]:
        pw_vals = sorted(ctx_buckets["post_workout"])
        context_baselines["post_workout"] = {
            "medianHr": round(statistics.median(pw_vals), 1),
            "samples": len(pw_vals),
        }

    if not bucket_stats and not ctx_stats:
        return {
            "totalMinutes": len(act_rows),
            "validMinutes": len(valid_rows),
            "baselineByIntensity": baseline,
            "contextBaselines": context_baselines,
            "elevatedEpisodes": [],
            "postWorkoutRecoveryEpisodes": [],
            "dailySummary": [],
        }

    avail_bins = sorted(bucket_stats.keys())
    rest_bins = [b for b in avail_bins if b <= 1]

    def _ref(b: int, ctx: str) -> tuple[float, float] | None:
        if b <= 1:
            if has_context_windows:
                # Strict 3-tier context isolation: NEVER cross-fallback sleep <-> awake baselines!
                if ctx == "sleep":
                    return ctx_stats.get("sleep")
                return ctx_stats.get("awake_sedentary")
            # Legacy single-series mode (no context windows supplied): preserve exact per-intensity b=0 vs b=1
            if b in bucket_stats:
                return bucket_stats[b]
            if rest_bins:
                return bucket_stats[rest_bins[0]]
            return None
        if b in bucket_stats:
            return bucket_stats[b]
        if not avail_bins:
            return None
        nearest = min(avail_bins, key=lambda k: abs(k - b))
        return bucket_stats[nearest]

    daily_res: dict[str, list[float]] = {}
    flagged: list[dict[str, Any]] = []
    flagged_post_wk: list[dict[str, Any]] = []
    for row_idx, (ts_ms, ld, hr_f, b, steps, ctx, wake_d) in enumerate(valid_rows):
        ref = _ref(b, ctx)
        if ref is None:
            continue
        med, sigma = ref
        res_bpm = hr_f - med
        res_z = res_bpm / sigma
        if ld and not (b <= 1 and steps >= 30) and ctx != "post_workout":
            daily_res.setdefault(ld, []).append(res_bpm)
        # Context-aware floor: sleep elevation catches nocturnal fever/tachycardia (>= max(78, med + thresh)),
        # while awake sedentary uses >= max(85, med + thresh).
        abs_hr_floor = 78.0 if ctx == "sleep" else 85.0
        if (
            b <= 1
            and steps < 30
            and res_bpm >= residual_bpm_thresh
            and res_z >= z_thresh
            and hr_f >= max(abs_hr_floor, med + residual_bpm_thresh)
        ):
            item = {
                "rowIdx": row_idx,
                "tsMs": ts_ms,
                "localDate": ld,
                "wakeDate": wake_d,
                "hr": hr_f,
                "expectedHr": med,
                "residualBpm": res_bpm,
                "residualZ": res_z,
                "rawIntensity": b,
                "steps": steps,
                "context": ctx,
            }
            if ctx == "post_workout":
                flagged_post_wk.append(item)
            else:
                flagged.append(item)

    def _group_episodes(items: list[dict[str, Any]], *, force_label: str | None = None) -> list[dict[str, Any]]:
        out_eps: list[dict[str, Any]] = []
        i = 0
        while i < len(items):
            j = i
            while (
                j + 1 < len(items)
                and items[j + 1]["context"] == items[i]["context"]
                and (items[j + 1]["tsMs"] - items[j]["tsMs"]) <= 180_000
            ):
                t_a = items[j]["tsMs"]
                t_b = items[j + 1]["tsMs"]
                pos_m = bisect_right(mech_timestamps, t_a)
                if pos_m < len(mech_timestamps) and mech_timestamps[pos_m] < t_b:
                    break
                j += 1
            seg = items[i : j + 1]
            if len(seg) >= min_episode_min:
                st_ms = seg[0]["tsMs"]
                en_ms = seg[-1]["tsMs"] + 60_000
                dur_min = max(len(seg), int(round((en_ms - st_ms) / 60_000)))
                ctx_ep = seg[0]["context"]
                lbl = force_label or ("SLEEP_HR_ELEV" if ctx_ep == "sleep" else "NON_MECH_HR_ELEV")
                ep_obj: dict[str, Any] = {
                    "label": lbl,
                    "context": ctx_ep,
                    "localDate": seg[0]["localDate"],
                    "startTsMs": st_ms,
                    "endTsMs": en_ms,
                    "durationMin": dur_min,
                    "elevatedMin": len(seg),
                    "avgHr": round(sum(x["hr"] for x in seg) / len(seg), 1),
                    "peakHr": int(round(max(x["hr"] for x in seg))),
                    "avgExpectedHr": round(sum(x["expectedHr"] for x in seg) / len(seg), 1),
                    "avgResidualBpm": round(sum(x["residualBpm"] for x in seg) / len(seg), 1),
                    "peakResidualZ": round(max(x["residualZ"] for x in seg), 2),
                    "avgIntensity": round(sum(x["rawIntensity"] for x in seg) / len(seg), 2),
                }
                if ctx_ep == "sleep" and seg[0].get("wakeDate"):
                    ep_obj["wakeDate"] = seg[0]["wakeDate"]
                out_eps.append(ep_obj)
            i = j + 1
        return out_eps

    episodes = _group_episodes(flagged)
    post_wk_episodes = _group_episodes(flagged_post_wk, force_label="POST_WORKOUT_RECOVERY")

    daily_summary = [
        {
            "date": d,
            "validMin": len(vals),
            "meanResidualBpm": round(sum(vals) / len(vals), 2),
            "p95ResidualBpm": round(sorted(vals)[int(0.95 * (len(vals) - 1))], 1),
        }
        for d, vals in sorted(daily_res.items())
    ]

    return {
        "totalMinutes": len(act_rows),
        "validMinutes": len(valid_rows),
        "baselineByIntensity": baseline,
        "contextBaselines": context_baselines,
        "elevatedEpisodes": episodes,
        "postWorkoutRecoveryEpisodes": post_wk_episodes,
        "dailySummary": daily_summary,
    }


def evaluate_hr_motion_residuals(
    store: HealthRawStore,
    config: Config,
    *,
    as_of_date: str | None = None,
    lookback_days: int = 14,
) -> dict[str, Any]:
    """Production wrapper querying activity_minutes, sleep_sessions & sport_workouts for 3-tier Brage HR residuals."""
    end_day = as_of_date or datetime.now(config.tzinfo).strftime("%Y-%m-%d")
    end_dt = datetime.strptime(end_day, "%Y-%m-%d").replace(tzinfo=config.tzinfo) + timedelta(days=1)
    start_dt = end_dt - timedelta(days=max(3, int(lookback_days)))
    start_ms = int(start_dt.timestamp() * 1000)
    end_ms = int(end_dt.timestamp() * 1000)
    with store.connect() as conn:
        act_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT ts_ms, local_date, heart_rate, raw_intensity, steps, is_worn
                FROM activity_minutes
                WHERE device_id = ? AND ts_ms >= ? AND ts_ms < ?
                ORDER BY ts_ms ASC
                """,
                (config.device_id, start_ms, end_ms),
            ).fetchall()
        ]
        sleep_windows = [
            (int(r["start_ts_ms"]), int(r["wakeup_ts_ms"]), str(r["wake_date"] or ""))
            for r in conn.execute(
                """
                SELECT start_ts_ms, wakeup_ts_ms, wake_date
                FROM sleep_sessions
                WHERE device_id = ? AND wakeup_ts_ms >= ? AND start_ts_ms < ?
                  AND (is_awake = 0 OR COALESCE(total_min, 0) > 0)
                ORDER BY start_ts_ms ASC
                """,
                (config.device_id, start_ms, end_ms),
            ).fetchall()
            if r["start_ts_ms"] and r["wakeup_ts_ms"] and int(r["wakeup_ts_ms"]) > int(r["start_ts_ms"])
        ]
        workout_windows = [
            (int(r["start_ts_ms"]), int(r["end_ts_ms"]))
            for r in conn.execute(
                """
                SELECT start_ts_ms, end_ts_ms
                FROM sport_workouts
                WHERE device_id = ? AND end_ts_ms >= ? AND start_ts_ms < ?
                ORDER BY start_ts_ms ASC
                """,
                (config.device_id, start_ms - 3_600_000, end_ms),
            ).fetchall()
            if r["start_ts_ms"] and r["end_ts_ms"] and int(r["end_ts_ms"]) > int(r["start_ts_ms"])
        ]
    # Also include external football matches (`football.db`, read-only) & kettlebell sets (`focus_state.json`)
    # so post-workout 45-min EPOC recovery after FR935 / AWU matches or KB sessions is never flagged as resting stress.
    fb_path = config.data_dir / "football.db"
    if fb_path.is_file():
        fb_uri = fb_path.resolve().as_uri()
        fb_sql = """
            SELECT start_ts_ms, end_ts_ms
            FROM matches
            WHERE end_ts_ms >= ? AND start_ts_ms < ?
            ORDER BY start_ts_ms ASC
        """
        fb_rows = None
        for uri_opts in ("mode=ro", "mode=ro&immutable=1"):
            fb_conn: sqlite3.Connection | None = None
            try:
                fb_conn = sqlite3.connect(f"{fb_uri}?{uri_opts}", uri=True, timeout=30.0)
                fb_rows = fb_conn.execute(fb_sql, (start_ms - 3_600_000, end_ms)).fetchall()
                break
            except sqlite3.OperationalError:
                fb_rows = None
                continue
            except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
                logger.debug("Skipping football.db workout_windows for Brage residuals: %s", exc)
                fb_rows = None
                break
            finally:
                if fb_conn is not None:
                    fb_conn.close()
        for fb_row in fb_rows or ():
            st_f, en_f = int(fb_row[0] or 0), int(fb_row[1] or 0)
            if st_f > 0 and en_f > st_f:
                workout_windows.append((st_f, en_f))
    focus_path = config.data_dir / "focus_state.json"
    if focus_path.is_file():
        try:
            focus_raw = json.loads(focus_path.read_text(encoding="utf-8"))
            for item in focus_raw.get("kbHistory") or []:
                if not isinstance(item, dict):
                    continue
                try:
                    end_ts = float(item.get("ts") or 0.0)
                    if not math.isfinite(end_ts) or end_ts <= 1_700_000_000:
                        continue
                    dur_val = float(item.get("durationSec") or 120.0)
                    if not math.isfinite(dur_val):
                        dur_val = 120.0
                    dur_sec = max(15, min(7200, int(round(dur_val))))
                    en_k = int(round(end_ts * 1000))
                    st_k = max(0, en_k - dur_sec * 1000)
                except (TypeError, ValueError, OverflowError):
                    continue
                if en_k >= start_ms - 3_600_000 and st_k < end_ms and en_k > st_k:
                    workout_windows.append((st_k, en_k))
        except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
            logger.debug("Skipping focus_state.json kbHistory for Brage residuals: %s", exc)
    workout_windows.sort(key=lambda w: w[0])
    return compute_hr_motion_residuals(
        act_rows,
        tz=config.tzinfo,
        sleep_windows=sleep_windows,
        workout_windows=workout_windows,
    )


def compute_ewma_readiness(
    store: HealthRawStore,
    config: Config,
    *,
    as_of_date: str | None = None,
    lookback_days: int = 28,
    football_dash_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute 28-day EWMA physiological baselines and composite readiness score (0..100)."""
    all_dates = store.list_all_dates(device_id=config.device_id)
    if as_of_date:
        dates = [d for d in all_dates if d <= as_of_date]
    else:
        dates = list(all_dates)
    window_dates = dates[-max(1, int(lookback_days)) :]

    history: list[dict[str, Any]] = []
    for day in window_dates:
        rec = aggregate_day(store, day, device_id=config.device_id, tz=config.tzinfo)
        hrv_avg = store.get_day_sleep_hrv_avg(config.device_id, day)
        hrv_min_sess = store.get_day_sleep_hrv_min(config.device_id, day)
        ep_count = len(rec.sleep_episodes)
        max_ep_min = max((int(ep.get("totalMin") or 0) for ep in rec.sleep_episodes), default=0)
        history.append(
            {
                "date": day,
                "sleepHours": rec.sleep_hours,
                "deepSleepPct": rec.deep_sleep_pct,
                "rhrBpm": rec.rhr_bpm,
                "sleepHrvMs": hrv_avg,
                "minSessionHrvMs": hrv_min_sess,
                "sleepEpisodesCount": ep_count,
                "maxSleepEpisodeMin": max_ep_min,
                "spo2Min": rec.spo2_min,
                "spo2Avg": rec.spo2_avg,
                "stressAvg": rec.stress_avg,
                "steps": rec.steps,
                "activeKcal": rec.active_kcal,
            }
        )

    target_day = as_of_date or (window_dates[-1] if window_dates else datetime.now(config.tzinfo).strftime("%Y-%m-%d"))
    current = next((h for h in reversed(history) if h["date"] == target_day), None)
    if current is None and history:
        current = history[-1]
        target_day = current["date"]

    # Exclude target_day from personal baseline so an acute dip doesn't dilute its own reference
    prior = [h for h in history if h["date"] < target_day]
    hrv_prior = [float(h["sleepHrvMs"]) for h in prior if h.get("sleepHrvMs") is not None]
    rhr_prior = [float(h["rhrBpm"]) for h in prior if h.get("rhrBpm") is not None]
    sleep_prior = [float(h["sleepHours"]) for h in prior if h.get("sleepHours") is not None]
    stress_prior = [float(h["stressAvg"]) for h in prior if h.get("stressAvg") is not None]

    hrv_ewma = round(_ewma(hrv_prior), 1) if hrv_prior else None
    rhr_ewma = round(_ewma(rhr_prior), 1) if rhr_prior else None
    sleep_ewma = round(_ewma(sleep_prior), 2) if sleep_prior else None
    stress_ewma = round(_ewma(stress_prior), 1) if stress_prior else None

    acwr_ratio: float | None = None
    acwr_label = ""
    try:
        fb_dash = (
            football_dash_override
            if football_dash_override is not None
            else build_football_dashboard_data(store, config, as_of_date=target_day)
        )
        lt = fb_dash.get("loadTrend") if isinstance(fb_dash, dict) else None
        chronic_val = float(lt.get("chronic_28d") or lt.get("chronic") or 0.0) if isinstance(lt, dict) else 0.0
        sessions_28d = int(lt.get("sessions_28d") or len(lt.get("history") or [])) if isinstance(lt, dict) else 0
        active_days_28d = int(lt.get("active_days_28d") or 0) if isinstance(lt, dict) else 0
        if isinstance(lt, dict):
            acwr_label = str(lt.get("label") or "")
            # Require >=3 sessions across >=3 distinct training days (matching compute_28d_load_trend's guardrail)
            # so Day-1 single workouts or multi-set kettlebell sessions never emit a 3.6x ACWR alert.
            if lt.get("ratio") is not None and chronic_val >= 5.0 and sessions_28d >= 3 and active_days_28d >= 3:
                acwr_ratio = round(float(lt["ratio"]), 2)
    except (sqlite3.Error, OSError, ValueError, TypeError, KeyError) as exc:
        logger.warning("Failed to compute ACWR loadTrend for EWMA readiness: %s", exc)

    hrv_autonomic = compute_hrv_autonomic_metrics(history, target_day)
    sleep_regularity = compute_sleep_regularity_index(store, config, as_of_date=target_day, window_days=14)
    circadian_risk = evaluate_circadian_guardrails(
        store,
        config,
        as_of_date=target_day,
        sleep_regularity=sleep_regularity,
    )
    hr_motion_residuals: dict[str, Any] | None = None
    try:
        hr_motion_residuals = evaluate_hr_motion_residuals(store, config, as_of_date=target_day, lookback_days=14)
    except (sqlite3.Error, OSError, ValueError, TypeError, KeyError) as exc:
        logger.warning("Failed to evaluate Brage HR motion residuals: %s", exc)
        hr_motion_residuals = None

    score = 85.0
    breakdown: list[dict[str, Any]] = []
    if current is not None:
        cur_hrv = current.get("sleepHrvMs")
        if cur_hrv is not None and hrv_ewma and hrv_ewma > 0:
            hrv_delta_pct = round(100.0 * (float(cur_hrv) - hrv_ewma) / hrv_ewma, 1)
            if hrv_delta_pct <= -25.0:
                score -= 22.0
                breakdown.append({"factor": "sleep_hrv", "delta": -22, "detail": f"HRV {cur_hrv}ms ({hrv_delta_pct:+.1f}% vs EWMA {hrv_ewma}ms)"})
            elif hrv_delta_pct <= -15.0:
                score -= 12.0
                breakdown.append({"factor": "sleep_hrv", "delta": -12, "detail": f"HRV {cur_hrv}ms ({hrv_delta_pct:+.1f}% vs EWMA {hrv_ewma}ms)"})
            elif hrv_delta_pct >= 8.0:
                score += 6.0
                breakdown.append({"factor": "sleep_hrv", "delta": 6, "detail": f"HRV {cur_hrv}ms ({hrv_delta_pct:+.1f}% vs EWMA {hrv_ewma}ms)"})
        elif cur_hrv is not None and cur_hrv < 35:
            score -= 15.0
            breakdown.append({"factor": "sleep_hrv", "delta": -15, "detail": f"HRV {cur_hrv}ms (<35ms 冷启动阈值)"})

        cur_rhr = current.get("rhrBpm")
        if cur_rhr is not None and rhr_ewma is not None:
            rhr_diff = round(float(cur_rhr) - rhr_ewma, 1)
            if rhr_diff >= 8.0:
                score -= 18.0
                breakdown.append({"factor": "rhr", "delta": -18, "detail": f"静息心率 {cur_rhr}bpm (+{rhr_diff:.1f} vs EWMA {rhr_ewma})"})
            elif rhr_diff >= 5.0:
                score -= 10.0
                breakdown.append({"factor": "rhr", "delta": -10, "detail": f"静息心率 {cur_rhr}bpm (+{rhr_diff:.1f} vs EWMA {rhr_ewma})"})
            elif rhr_diff <= -2.0:
                score += 4.0
                breakdown.append({"factor": "rhr", "delta": 4, "detail": f"静息心率 {cur_rhr}bpm ({rhr_diff:+.1f} vs EWMA {rhr_ewma})"})

        cur_sleep = current.get("sleepHours")
        ep_count = int(current.get("sleepEpisodesCount") or 0)
        max_ep_min = int(current.get("maxSleepEpisodeMin") or 0)
        # Fragmented only when split across >=2 chunks without any consolidated >=4h main sleep block
        is_fragmented_sleep = ep_count >= 2 and 0 < max_ep_min < 240
        if cur_sleep is not None:
            if cur_sleep < 4.5:
                score -= 22.0
                breakdown.append({"factor": "sleep", "delta": -22, "detail": f"睡眠 {cur_sleep:.1f}h (<4.5h)"})
            elif cur_sleep < 5.5:
                score -= 14.0
                breakdown.append({"factor": "sleep", "delta": -14, "detail": f"睡眠 {cur_sleep:.1f}h (<5.5h)"})
            elif cur_sleep < 6.5:
                score -= 6.0
                breakdown.append({"factor": "sleep", "delta": -6, "detail": f"睡眠 {cur_sleep:.1f}h (<6.5h)"})
            elif is_fragmented_sleep:
                score -= 6.0
                breakdown.append(
                    {
                        "factor": "sleep_fragmentation",
                        "delta": -6,
                        "detail": f"睡眠 {cur_sleep:.1f}h 分散为 {ep_count} 段（最长单段 {max_ep_min/60.0:.1f}h）",
                    }
                )
            elif cur_sleep >= 7.2:
                score += 5.0
                breakdown.append({"factor": "sleep", "delta": 5, "detail": f"睡眠 {cur_sleep:.1f}h 充足"})

        cur_spo2_min = current.get("spo2Min")
        if cur_spo2_min is not None and cur_spo2_min <= 93:
            pen = 18.0 if cur_spo2_min <= 91 else 9.0
            score -= pen
            breakdown.append({"factor": "spo2", "delta": -int(pen), "detail": f"最低血氧 {cur_spo2_min}%"})

        cur_stress = current.get("stressAvg")
        if cur_stress is not None and cur_stress >= 68:
            score -= 8.0
            breakdown.append({"factor": "stress", "delta": -8, "detail": f"日均压力 {cur_stress:.0f}"})

        circ_status = str((circadian_risk or {}).get("status") or "")
        drift_level = str((sleep_regularity or {}).get("driftRiskLevel") or "")
        sri_val = (sleep_regularity or {}).get("sriScore")
        sri_note = f", SRI={sri_val}" if sri_val is not None else ""
        # Monotonic circadian penalty aligned with evaluate_circadian_guardrails ({normal, warning, high_risk})
        # and compute_sleep_regularity_index ({low, moderate, high, severe}).
        if circ_status == "high_risk":
            score -= 10.0
            breakdown.append({"factor": "circadian", "delta": -10, "detail": f"昼夜节律高风险{sri_note}"})
        elif circ_status == "warning" or drift_level == "severe":
            score -= 6.0
            breakdown.append({"factor": "circadian", "delta": -6, "detail": f"昼夜节律告警/严重漂移{sri_note}"})
        elif drift_level == "high":
            score -= 5.0
            breakdown.append({"factor": "circadian", "delta": -5, "detail": f"昼夜节律高漂移{sri_note}"})
        elif drift_level == "moderate":
            score -= 3.0
            breakdown.append({"factor": "circadian", "delta": -3, "detail": f"昼夜节律中度漂移{sri_note}"})

        # Wire mature ACWR (>=3 sessions across >=3 distinct training days) into composite readiness score
        if acwr_ratio is not None:
            if acwr_ratio >= 1.50:
                score -= 10.0
                breakdown.append({"factor": "acwr", "delta": -10, "detail": f"28天心肺负荷比 ACWR={acwr_ratio:.2f}（过高，需减量恢复）"})
            elif acwr_ratio >= 1.35:
                score -= 6.0
                breakdown.append({"factor": "acwr", "delta": -6, "detail": f"28天心肺负荷比 ACWR={acwr_ratio:.2f}（偏高）"})
            elif acwr_ratio >= 1.25:
                score -= 3.0
                breakdown.append({"factor": "acwr", "delta": -3, "detail": f"28天心肺负荷比 ACWR={acwr_ratio:.2f}（温和上冲）"})

    readiness_score = int(max(15, min(100, round(score))))
    tier = (
        "optimal"
        if readiness_score >= 80
        else ("moderate" if readiness_score >= 62 else ("strained" if readiness_score >= 45 else "recovery_needed"))
    )

    return {
        "ok": True,
        "date": target_day,
        "lookbackDays": len(window_dates),
        "baselineSampleDays": {
            "hrv": len(hrv_prior),
            "rhr": len(rhr_prior),
            "sleep": len(sleep_prior),
            "stress": len(stress_prior),
        },
        "ewmaBaseline": {
            "sleepHrvMs": hrv_ewma,
            "rhrBpm": rhr_ewma,
            "sleepHours": sleep_ewma,
            "stressAvg": stress_ewma,
            "acwrRatio": acwr_ratio,
            "acwrLabel": acwr_label,
        },
        "hrvAutonomic": hrv_autonomic,
        "sleepRegularity": sleep_regularity,
        "circadianRisk": circadian_risk,
        "hrMotionResiduals": hr_motion_residuals,
        "current": current or {},
        "readinessScore": readiness_score,
        "readinessTier": tier,
        "scoreBreakdown": breakdown,
        "history": history[-14:],
    }


def build_physiological_snapshot(
    store: HealthRawStore,
    config: Config,
    *,
    as_of_date: str | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Assemble live + daily physiological snapshot for MCP tools & health agent."""
    cur_ts = float(time.time() if now_ts is None else now_ts)
    readiness = compute_ewma_readiness(store, config, as_of_date=as_of_date)
    bstate = store.classify_band_activity_state(config.device_id, now_ms=int(cur_ts * 1000))
    sinfo = store.get_latest_stress(config.device_id, now_ms=int(cur_ts * 1000))
    pc = load_pc_presence(config.data_dir, now_ts=cur_ts)
    coach = DeskCoach(config.data_dir)
    seated_min = coach.current_seated_minutes(band_state=bstate, now_ts=cur_ts)
    away_now = _is_phone_away_from_home(config.data_dir, now_ms=int(cur_ts * 1000))
    mob = load_mobile_host_state(config.data_dir) or {}
    illness_rec = evaluate_illness_recovery_tracker(
        store,
        config,
        readiness=readiness,
        as_of_date=readiness["date"],
    )
    return {
        "ok": True,
        "date": readiness["date"],
        "capturedAt": datetime.fromtimestamp(cur_ts, tz=timezone.utc).astimezone(config.tzinfo).replace(microsecond=0).isoformat(),
        "deviceId": config.device_id,
        "daily": readiness["current"],
        "ewmaBaseline": readiness["ewmaBaseline"],
        "hrvAutonomic": readiness.get("hrvAutonomic"),
        "sleepRegularity": readiness.get("sleepRegularity"),
        "illnessRecovery": illness_rec,
        "circadianRisk": evaluate_circadian_guardrails(
            store,
            config,
            as_of_date=readiness["date"],
            now_ts=cur_ts,
            band_state=bstate,
            pc_presence=pc,
            seated_min=seated_min,
            sleep_regularity=readiness.get("sleepRegularity"),
            illness_active=bool(illness_rec.get("active")),
        ),
        "readinessScore": readiness["readinessScore"],
        "readinessTier": readiness["readinessTier"],
        "bandState": bstate,
        "latestStress": sinfo,
        "seatedMinutes": seated_min,
        "pcPresence": pc,
        "awayFromHome": away_now,
        "mobileBridge": {
            "connected": bool(mob.get("connected")) and bool(mob.get("fresh")),
            "battery": mob.get("battery"),
            "appVersion": mob.get("appVersion"),
        },
    }


def evaluate_illness_recovery_tracker(
    store: HealthRawStore,
    config: Config,
    *,
    readiness: dict[str, Any],
    as_of_date: str | None = None,
    illness_context: dict[str, Any] | None = None,
    mrmem_context_client: MrMemClient | None = None,
) -> dict[str, Any]:
    """Cross-reference read-only MR-Mem illness mentions with wearable physiological recovery markers.

    Tracks day-by-day HRV, latest sleep HR elevation (which catches acute illness faster than
    lagging daily RHR), SpO2 floor, sleep fragmentation, and hydration gap, producing an objective
    recovery stage (`acute_flare` / `recovering` / `near_baseline`) and return-to-load gate.
    """
    tz = config.tzinfo
    target_day = (as_of_date or readiness.get("date") or "").strip() or datetime.now(tz).strftime("%Y-%m-%d")
    ctx = (
        dict(illness_context)
        if illness_context is not None
        else recall_recent_illness_context(
            config,
            as_of_date=target_day,
            lookback_days=10,
            client=mrmem_context_client,
        )
    )
    if not ctx.get("active"):
        return {
            "active": False,
            "status": str(ctx.get("status") or "none"),
            "asOfDate": target_day,
            "onsetDate": ctx.get("onsetDate"),
            "daysSinceOnset": int(ctx.get("daysSinceOnset") or 0),
            "symptoms": list(ctx.get("symptoms") or []),
            "recoveryMentionedAt": ctx.get("recoveryMentionedAt"),
            "recoveryStage": "resolved" if ctx.get("status") == "resolved" else "none",
            "summary": "当前未检索到进行中的感冒/生病记录。",
        }

    base = readiness.get("ewmaBaseline") or {}
    current = readiness.get("current") or {}
    history = list(readiness.get("history") or [])
    base_hrv = float(base["sleepHrvMs"]) if base.get("sleepHrvMs") else None
    base_rhr = float(base["rhrBpm"]) if base.get("rhrBpm") else None

    # Inspect recent sleep episodes (up to 36h back from target_day end) so crossing midnight
    # at 00:xx does not blank out the evening's fresh sleep HRV / sleep HR markers!
    try:
        as_of_end_dt = datetime.strptime(target_day, "%Y-%m-%d").replace(tzinfo=tz) + timedelta(days=1)
    except ValueError:
        as_of_end_dt = datetime.now(tz) + timedelta(hours=1)
    recent_cutoff_ms = int((as_of_end_dt - timedelta(hours=42)).timestamp() * 1000)
    as_of_end_ms = int(as_of_end_dt.timestamp() * 1000)

    episodes = store.list_merged_sleep_episodes(device_id=config.device_id, limit_rows=20, merge_gap_min=15)
    today_eps = [
        ep
        for ep in episodes
        if datetime.fromtimestamp(int(ep["wakeup_ts_ms"]) / 1000.0, tz=timezone.utc).astimezone(tz).strftime("%Y-%m-%d")
        == target_day
    ]
    recent_eps = [
        ep
        for ep in episodes
        if recent_cutoff_ms <= int(ep["wakeup_ts_ms"]) <= as_of_end_ms
    ]
    latest_ep = max(today_eps or recent_eps, key=lambda ep: int(ep["wakeup_ts_ms"])) if (today_eps or recent_eps) else None
    latest_sleep_hr: float | None = None
    latest_sleep_hrv: int | None = None
    if latest_ep is not None:
        ep_rows, _ = store.get_activity_window(
            config.device_id, int(latest_ep["start_ts_ms"]), int(latest_ep["wakeup_ts_ms"])
        )
        ep_hrs = [int(r["heart_rate"]) for r in ep_rows if r.get("heart_rate") and 35 <= int(r["heart_rate"]) <= 130]
        if ep_hrs:
            latest_sleep_hr = round(float(statistics.median(ep_hrs)), 1)
        if latest_ep.get("hrv_avg") is not None:
            latest_sleep_hrv = int(latest_ep["hrv_avg"])
        else:
            ep_hrvs = [
                int(h["hrv_ms"])
                for h in store.list_hrv_samples(config.device_id, since_ms=int(latest_ep["start_ts_ms"]) - 1, limit=200)
                if int(latest_ep["start_ts_ms"]) <= int(h.get("ts_ms") or 0) <= int(latest_ep["wakeup_ts_ms"])
                and int(h.get("hrv_ms") or 0) > 0
            ]
            if ep_hrvs:
                latest_sleep_hrv = int(round(sum(ep_hrvs) / len(ep_hrvs)))

    eff_hrv = latest_sleep_hrv if latest_sleep_hrv is not None else current.get("sleepHrvMs")
    hrv_delta_pct = (
        round(100.0 * (float(eff_hrv) - base_hrv) / base_hrv, 1)
        if (eff_hrv is not None and base_hrv and base_hrv > 0)
        else None
    )
    # Use apples-to-apples baseline sleep HR median from prior pre-illness sleep episodes when available
    # (avoids Xiaomi daily_summaries.hr_resting spikes distorting the reference), falling back to RHR+4.
    onset_date = str(ctx.get("onsetDate") or target_day)
    prior_sleep_meds: list[float] = []
    for ep in episodes:
        ep_day = datetime.fromtimestamp(int(ep["wakeup_ts_ms"]) / 1000.0, tz=timezone.utc).astimezone(tz).strftime("%Y-%m-%d")
        if ep_day < onset_date and int(ep.get("total_min") or 0) >= 120:
            p_rows, _ = store.get_activity_window(config.device_id, int(ep["start_ts_ms"]), int(ep["wakeup_ts_ms"]))
            p_hrs = [int(r["heart_rate"]) for r in p_rows if r.get("heart_rate") and 35 <= int(r["heart_rate"]) <= 130]
            if len(p_hrs) >= 15:
                prior_sleep_meds.append(float(statistics.median(p_hrs)))
    if prior_sleep_meds:
        ref_sleep_hr = float(statistics.median(prior_sleep_meds))
    else:
        pre_ill_rhrs = [
            float(h["rhrBpm"])
            for h in history
            if h.get("rhrBpm") is not None and str(h.get("date") or "") < onset_date
        ]
        all_prior_rhrs = [
            float(h["rhrBpm"])
            for h in history
            if h.get("rhrBpm") is not None and str(h.get("date") or "") < target_day
        ]
        rhr_ref_src = pre_ill_rhrs or all_prior_rhrs
        if rhr_ref_src:
            ref_rhr = float(statistics.median(rhr_ref_src))
        elif base_rhr is not None:
            ref_rhr = base_rhr
        else:
            ref_rhr = 58.0
        ref_sleep_hr = ref_rhr + 4.0
    sleep_hr_elev = round(latest_sleep_hr - ref_sleep_hr, 1) if latest_sleep_hr is not None else None
    spo2_min = current.get("spo2Min")
    if spo2_min is None:
        recent_spo2 = [h.get("spo2Min") for h in reversed(history) if h.get("spo2Min") is not None]
        spo2_min = recent_spo2[0] if recent_spo2 else None
    spo2_avg = current.get("spo2Avg")

    water_st = load_water_state(config.data_dir, "")
    water_cnt = int(water_st.get("count") or 0) if isinstance(water_st, dict) else 0
    water_tgt = max(1, int(water_st.get("target") or 8)) if isinstance(water_st, dict) else 8

    # Build multi-day physiological trajectory starting 1 day before onset
    try:
        traj_start = (datetime.strptime(onset_date, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
    except ValueError:
        traj_start = onset_date
    trajectory = [
        {
            "date": h["date"],
            "sleepHrvMs": h.get("sleepHrvMs"),
            "rhrBpm": h.get("rhrBpm"),
            "spo2Min": h.get("spo2Min"),
            "sleepHours": h.get("sleepHours"),
        }
        for h in history
        if str(h.get("date") or "") >= traj_start
    ]

    # Classify objective physiological recovery stage
    days_on = int(ctx.get("daysSinceOnset") or 1)
    acute_flags = 0
    if hrv_delta_pct is not None and hrv_delta_pct <= -15.0:
        acute_flags += 1
    if sleep_hr_elev is not None and sleep_hr_elev >= 5.0:
        acute_flags += 1
    if spo2_min is not None and int(spo2_min) <= 94:
        acute_flags += 1

    has_objective_vitals = (eff_hrv is not None) or (latest_sleep_hr is not None)
    near_base_ok = (
        has_objective_vitals
        and (hrv_delta_pct is None or hrv_delta_pct >= -8.0)
        and (sleep_hr_elev is None or sleep_hr_elev <= 3.0)
        and (spo2_min is None or int(spo2_min) >= 96)
    )
    if acute_flags >= 1 or days_on <= 2:
        stage = "acute_flare"
        stage_label = "急性反应期（体征受压）" if acute_flags >= 1 else "病程初期（重点观察）"
    elif near_base_ok and days_on >= 3:
        stage = "near_baseline"
        stage_label = "接近基线（准备收尾）"
    else:
        stage = "recovering"
        stage_label = "稳步恢复期"

    syms_txt = " / ".join(ctx.get("symptoms") or ["不适"])
    vitals_bits: list[str] = []
    if eff_hrv is not None:
        d_s = f" ({hrv_delta_pct:+.1f}% vs 基线 {base_hrv:.0f}ms)" if (hrv_delta_pct is not None and base_hrv) else ""
        vitals_bits.append(f"最近睡眠 HRV {eff_hrv}ms{d_s}")
    if latest_sleep_hr is not None:
        e_s = f" ({sleep_hr_elev:+.1f} bpm vs 常态)" if sleep_hr_elev is not None else ""
        vitals_bits.append(f"睡眠心率中位 {latest_sleep_hr:.0f} bpm{e_s}")
    if spo2_min is not None:
        vitals_bits.append(f"血氧最低 {spo2_min}%")
    vitals_bits.append(f"饮水 {water_cnt}/{water_tgt} 杯")

    checklist = [
        f"补水优先：当前仅 {water_cnt}/{water_tgt} 杯，感冒期建议温水补足至 {water_tgt} 杯以上"
        if water_cnt < max(4, water_tgt // 2)
        else f"饮水达标（{water_cnt}/{water_tgt} 杯），继续保持温水补液",
        "体能红线：连续 2 晚 HRV 回升至基线 -10% 内且睡眠心率回落至基线 +3 bpm 内，再恢复高强度踢球/壶铃",
        "血氧与呼吸监测：若夜间最低 SpO2 连续 <=94% 或出现高热/胸闷，请及时线下就医",
    ]
    summary = (
        f"病程第 {days_on} 天（起始 {onset_date}，症状：{syms_txt}，阶段：{stage_label}）；"
        + "；".join(vitals_bits)
        + "。"
    )

    return {
        "active": True,
        "status": "active",
        "asOfDate": target_day,
        "onsetDate": onset_date,
        "lastMentionDate": ctx.get("lastMentionDate"),
        "daysSinceOnset": days_on,
        "symptoms": list(ctx.get("symptoms") or []),
        "medicationMentioned": bool(ctx.get("medicationMentioned")),
        "recoveryStage": stage,
        "recoveryStageLabel": stage_label,
        "vitals": {
            "latestSleepHrvMs": latest_sleep_hrv,
            "dailySleepHrvMs": current.get("sleepHrvMs"),
            "baselineHrvMs": base_hrv,
            "hrvDeltaPct": hrv_delta_pct,
            "latestSleepHrBpm": latest_sleep_hr,
            "baselineSleepHrRef": round(ref_sleep_hr, 1),
            "sleepHrElevationBpm": sleep_hr_elev,
            "rhrBpm": current.get("rhrBpm"),
            "spo2Min": spo2_min,
            "spo2Avg": spo2_avg,
            "sleepEpisodeCountToday": len(today_eps),
            "waterCount": water_cnt,
            "waterTarget": water_tgt,
        },
        "trajectory": trajectory,
        "mentions": [
            {"date": m.get("date"), "localTime": m.get("localTime"), "symptoms": m.get("symptoms") or []}
            for m in list(ctx.get("mentions") or [])[:4]
        ],
        "checklist": checklist,
        "summary": summary,
    }


def detect_physiological_anomalies(
    store: HealthRawStore,
    config: Config,
    *,
    as_of_date: str | None = None,
    now_ts: float | None = None,
    band_state_override: dict[str, Any] | None = None,
    pc_presence_override: dict[str, Any] | None = None,
    stress_override: dict[str, Any] | None = None,
    seated_min_override: int | None = None,
    illness_context_override: dict[str, Any] | None = None,
    football_dash_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Detect structured multi-signal physiological anomalies against personal EWMA baselines."""
    cur_ts = float(time.time() if now_ts is None else now_ts)
    readiness = compute_ewma_readiness(
        store,
        config,
        as_of_date=as_of_date,
        football_dash_override=football_dash_override,
    )
    current = readiness.get("current") or {}
    base = readiness.get("ewmaBaseline") or {}

    bstate = (
        dict(band_state_override)
        if band_state_override is not None
        else store.classify_band_activity_state(config.device_id, now_ms=int(cur_ts * 1000))
    )
    sinfo = (
        dict(stress_override)
        if stress_override is not None
        else store.get_latest_stress(config.device_id, now_ms=int(cur_ts * 1000))
    )
    coach = DeskCoach(config.data_dir)
    seated_min = (
        int(seated_min_override)
        if seated_min_override is not None
        else coach.current_seated_minutes(band_state=bstate, now_ts=cur_ts)
    )

    anomalies: list[dict[str, Any]] = []

    # 1. Sleep HRV (RMSSD / LnRMSSD + Plews SWC) drop
    cur_hrv = current.get("sleepHrvMs")
    base_hrv = base.get("sleepHrvMs")
    hrv_auto = readiness.get("hrvAutonomic") or {}
    auto_status = str(hrv_auto.get("autonomicStatus") or "")
    if cur_hrv is not None:
        if base_hrv and float(base_hrv) > 0:
            delta_pct = round(100.0 * (float(cur_hrv) - float(base_hrv)) / float(base_hrv), 1)
            swc_breached = auto_status == "sympathetic_saturation_risk" or (
                hrv_auto.get("zScore") is not None and float(hrv_auto["zScore"]) <= -1.25
            )
            if delta_pct <= -20.0 or int(cur_hrv) < 32 or swc_breached:
                sev = "high" if (delta_pct <= -28.0 or int(cur_hrv) < 30 or auto_status == "sympathetic_saturation_risk") else "medium"
                ln_note = ""
                if hrv_auto.get("currentLnRmssd") is not None and hrv_auto.get("swcLow") is not None:
                    ln_note = f"（LnRMSSD {hrv_auto['currentLnRmssd']} vs SWC下限 {hrv_auto['swcLow']}"
                    if hrv_auto.get("rolling7dCvPct") is not None:
                        ln_note += f", 7日CV {hrv_auto['rolling7dCvPct']}%"
                    ln_note += "）"
                anomalies.append(
                    {
                        "code": "hrv_drop",
                        "severity": sev,
                        "metric": "sleepHrvMs",
                        "observed": int(cur_hrv),
                        "baseline": float(base_hrv),
                        "deltaPct": delta_pct,
                        "autonomicStatus": auto_status,
                        "evidence": f"{readiness['date']} 睡眠 HRV(RMSSD) 均值 {cur_hrv}ms，较个人 EWMA 基线 {base_hrv}ms 下降 {abs(delta_pct):.1f}%{ln_note}",
                    }
                )
        elif int(cur_hrv) < 35:
            anomalies.append(
                {
                    "code": "hrv_drop",
                    "severity": "high" if int(cur_hrv) < 28 else "medium",
                    "metric": "sleepHrvMs",
                    "observed": int(cur_hrv),
                    "baseline": 45.0,
                    "deltaPct": round(100.0 * (float(cur_hrv) - 45.0) / 45.0, 1),
                    "evidence": f"{readiness['date']} 睡眠 HRV(RMSSD) 偏低（{cur_hrv}ms，冷启动参考 45ms）",
                }
            )

    # 2. Resting Heart Rate spike
    cur_rhr = current.get("rhrBpm")
    base_rhr = base.get("rhrBpm")
    if cur_rhr is not None and base_rhr is not None:
        diff = round(float(cur_rhr) - float(base_rhr), 1)
        if diff >= 5.0:
            sev = "high" if diff >= 8.0 else "medium"
            anomalies.append(
                {
                    "code": "rhr_spike",
                    "severity": sev,
                    "metric": "rhrBpm",
                    "observed": int(cur_rhr),
                    "baseline": float(base_rhr),
                    "deltaPct": round(100.0 * diff / max(1.0, float(base_rhr)), 1),
                    "evidence": f"{readiness['date']} 静息心率 {cur_rhr} bpm，高于个人 EWMA 基线 {base_rhr} bpm (+{diff:.1f} bpm)",
                }
            )

    # 3. Sleep debt / low deep sleep
    cur_sleep = current.get("sleepHours")
    cur_deep = current.get("deepSleepPct")
    base_sleep = base.get("sleepHours")
    target_sleep_cfg = float(getattr(config, "circadian_target_sleep_hours", 7.25) or 7.25)
    if cur_sleep is not None:
        if float(cur_sleep) < 5.5 or (float(cur_sleep) < 6.2 and cur_deep is not None and float(cur_deep) < 12.0):
            sev = "high" if float(cur_sleep) < 4.5 else "medium"
            ref_sleep = float(base_sleep) if base_sleep else target_sleep_cfg
            anomalies.append(
                {
                    "code": "sleep_debt",
                    "severity": sev,
                    "metric": "sleepHours",
                    "observed": round(float(cur_sleep), 2),
                    "baseline": round(ref_sleep, 2),
                    "deltaPct": round(100.0 * (float(cur_sleep) - ref_sleep) / max(1.0, ref_sleep), 1),
                    "evidence": (
                        f"{readiness['date']} 睡眠 {cur_sleep:.1f}h"
                        + (f"（深睡 {cur_deep:.0f}%）" if cur_deep is not None else "")
                        + f"，低于基线 {ref_sleep:.1f}h"
                    ),
                }
            )

    # 4. Sustained acute stress + awake sedentary work
    live_stress = int(sinfo.get("stress") or 0) if isinstance(sinfo, dict) and sinfo.get("fresh", True) else 0
    day_stress = float(current.get("stressAvg") or 0.0)
    eff_stress = max(live_stress, int(round(day_stress)))
    is_awake_sed = str(bstate.get("state") or "") == "AWAKE_SEDENTARY" or seated_min >= 45
    if eff_stress >= 72 and is_awake_sed and seated_min >= 45:
        sev = "high" if (eff_stress >= 80 and seated_min >= 60) else "medium"
        anomalies.append(
            {
                "code": "acute_stress_sedentary",
                "severity": sev,
                "metric": "stress+seatedMin",
                "observed": eff_stress,
                "baseline": float(base.get("stressAvg") or 45.0),
                "deltaPct": round(100.0 * (eff_stress - float(base.get("stressAvg") or 45.0)) / max(1.0, float(base.get("stressAvg") or 45.0)), 1),
                "evidence": f"当前压力 {eff_stress}/100 且连续静坐 {seated_min} 分钟",
            }
        )

    # 5. Resting SpO2 dip
    cur_spo2_min = current.get("spo2Min")
    if cur_spo2_min is not None and int(cur_spo2_min) <= 93:
        sev = "high" if int(cur_spo2_min) <= 91 else "medium"
        anomalies.append(
            {
                "code": "spo2_dip",
                "severity": sev,
                "metric": "spo2Min",
                "observed": int(cur_spo2_min),
                "baseline": 97.0,
                "deltaPct": round(100.0 * (int(cur_spo2_min) - 97.0) / 97.0, 1),
                "evidence": f"{readiness['date']} 静息血氧最低 {cur_spo2_min}%（偏低阈值 <=93%）",
            }
        )

    # 6. Multi-modal acute load mismatch (ACWR >= 1.35 + recovery deficit)
    acwr = base.get("acwrRatio")
    recovery_deficit = any(a["code"] in ("hrv_drop", "rhr_spike", "sleep_debt") for a in anomalies)
    if acwr is not None and float(acwr) >= 1.35 and recovery_deficit:
        anomalies.append(
            {
                "code": "acute_load_mismatch",
                "severity": "high" if float(acwr) >= 1.50 else "medium",
                "metric": "acwrRatio",
                "observed": float(acwr),
                "baseline": 1.0,
                "deltaPct": round(100.0 * (float(acwr) - 1.0), 1),
                "evidence": f"28天运动负荷比 ACWR={acwr:.2f} 偏高且叠加恢复不足",
            }
        )

    # 7. Cross-scope read-only MR-Mem illness recovery tracker (modulates circadian/nap guardrails)
    illness_recovery = evaluate_illness_recovery_tracker(
        store,
        config,
        readiness=readiness,
        as_of_date=readiness["date"],
        illness_context=illness_context_override,
    )
    if illness_recovery.get("active"):
        stage = str(illness_recovery.get("recoveryStage") or "recovering")
        iv = illness_recovery.get("vitals") or {}
        anomalies.append(
            {
                "code": "illness_recovery_watch",
                "severity": "medium" if stage == "acute_flare" else "low",
                "tier": stage,
                "metric": "illnessDays",
                "observed": int(illness_recovery.get("daysSinceOnset") or 1),
                "baseline": 0,
                "deltaPct": float(iv.get("hrvDeltaPct") or 0.0),
                "evidence": str(illness_recovery.get("summary") or ""),
            }
        )

    # 8. Circadian guardrails (02:30 focus cutoff, post-all-nighter anti-noon lock-in, afternoon nap cap, 14d SRI)
    pc_live = (
        pc_presence_override
        if pc_presence_override is not None
        else load_pc_presence(config.data_dir, now_ts=cur_ts)
    )
    circadian_risk = evaluate_circadian_guardrails(
        store,
        config,
        as_of_date=readiness["date"],
        now_ts=cur_ts,
        band_state=bstate,
        pc_presence=pc_live,
        seated_min=seated_min,
        sleep_regularity=readiness.get("sleepRegularity"),
        illness_active=bool(illness_recovery.get("active")),
    )
    anomalies.extend(circadian_risk.get("activeSignals") or [])

    # 9. Context-separated nocturnal sleep HR elevation (Brage 3-tier Sleep baseline)
    hmr = readiness.get("hrMotionResiduals")
    if isinstance(hmr, dict):
        sleep_elevs = [
            ep
            for ep in (hmr.get("elevatedEpisodes") or [])
            if ep.get("context") == "sleep" and (ep.get("wakeDate") or ep.get("localDate")) == readiness["date"]
        ]
        if sleep_elevs:
            top_ep = max(sleep_elevs, key=lambda e: float(e.get("peakResidualZ") or 0.0))
            anomalies.append(
                {
                    "code": "sleep_hr_elevation",
                    "severity": "high" if float(top_ep.get("peakResidualZ") or 0.0) >= 4.0 else "medium",
                    "metric": "sleepHrResidual",
                    "observed": float(top_ep.get("avgHr") or 0.0),
                    "baseline": float(top_ep.get("avgExpectedHr") or 0.0),
                    "deltaPct": round(
                        100.0
                        * float(top_ep.get("avgResidualBpm") or 0.0)
                        / max(1.0, float(top_ep.get("avgExpectedHr") or 60.0)),
                        1,
                    ),
                    "evidence": (
                        f"{readiness['date']} 夜间睡眠心率异常抬高 {top_ep.get('durationMin')} 分钟"
                        f"（均 {top_ep.get('avgHr')} / 峰 {top_ep.get('peakHr')} bpm，高于睡眠基线 +{top_ep.get('avgResidualBpm')} bpm / {top_ep.get('peakResidualZ')}σ）"
                    ),
                }
            )

    anomalies.sort(key=lambda a: _SEVERITY_RANK.get(str(a.get("severity") or "low"), 0), reverse=True)
    highest = anomalies[0]["severity"] if anomalies else "none"
    return {
        "ok": True,
        "date": readiness["date"],
        "readinessScore": readiness["readinessScore"],
        "readinessTier": readiness["readinessTier"],
        "ewmaBaseline": base,
        "hrvAutonomic": readiness.get("hrvAutonomic"),
        "sleepRegularity": readiness.get("sleepRegularity"),
        "circadianRisk": circadian_risk,
        "illnessRecovery": illness_recovery,
        "hrMotionResiduals": hmr,
        "current": current,
        "bandState": bstate,
        "seatedMinutes": seated_min,
        "anomalyCount": len(anomalies),
        "highestSeverity": highest,
        "anomalies": anomalies,
    }


def recall_long_term_context(
    anomalies: list[dict[str, Any]],
    readiness: dict[str, Any],
    config: Config,
    *,
    query_override: str | None = None,
    mrmem_client: MrMemClient | None = None,
    statebar_client: StatebarClient | None = None,
) -> dict[str, Any]:
    """Query MR-Mem TrueSpan v4.1.1 + Statebar-MCP for longitudinal habits & prior interventions."""
    if query_override and query_override.strip():
        query = query_override.strip()
    else:
        terms = [_ANOMALY_QUERY_TERMS[a["code"]] for a in anomalies if a.get("code") in _ANOMALY_QUERY_TERMS]
        query = " ".join(terms[:3]) if terms else "穿戴体征 睡眠 HRV 恢复 偏好 干预历史"

    mm = mrmem_client or MrMemClient.from_config(config)
    mm_res = mm.search(query, preset="v4.1_interactive", include_spans=True, include_standing=True, limit=6)
    mm_out = {
        "status": "ok" if mm_res.get("ok") else ("auth_required" if mm_res.get("status") == 401 else "unavailable"),
        "httpStatus": mm_res.get("status"),
        "userId": mm_res.get("userId"),
        "scope": mm_res.get("scope"),
        "abstained": bool(mm_res.get("abstained", True)),
        "hitCount": int(mm_res.get("hitCount") or 0),
        "hits": mm_res.get("hits") or [],
        "standing": mm_res.get("standing") or [],
        "error": mm_res.get("error"),
    }

    sb = statebar_client or StatebarClient.from_config(config)
    sb_snap = sb.get_snapshot(query=query)
    sb_state = sb.get_state()
    sb_out = {
        "status": "ok" if (sb_snap.get("ok") or sb_state.get("ok")) else "unavailable",
        "subjectId": sb.subject_id,
        "snapshot": sb_snap.get("data") if sb_snap.get("ok") else {},
        "activeStates": sb_state.get("states") or [],
    }

    return {
        "query": query,
        "date": readiness.get("date"),
        "mrmem": mm_out,
        "statebar": sb_out,
    }


def evaluate_guardrails(
    config: Config,
    *,
    anomalies: list[dict[str, Any]],
    band_state: dict[str, Any],
    pc_presence: dict[str, Any] | None,
    away_from_home: bool,
    now_ts: float | None = None,
    force: bool = False,
    ledger: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Deterministic defense-in-depth guardrails that override LLM channel choices."""
    cur_ts = float(time.time() if now_ts is None else now_ts)
    today_str = datetime.fromtimestamp(cur_ts, tz=timezone.utc).astimezone(config.tzinfo).strftime("%Y-%m-%d")
    codes = sorted({str(a.get("code") or "") for a in anomalies if a.get("code")})
    fp_raw = f"{today_str}:{','.join(codes)}"
    fingerprint = hashlib.sha256(fp_raw.encode("utf-8")).hexdigest()[:12]

    suppressed_by: list[str] = []
    if not anomalies:
        suppressed_by.append("no_anomalies")

    b_st = str((band_state or {}).get("state") or "UNKNOWN")
    if b_st in ("SLEEP", "SUSPECTED_SLEEP", "OFF_WRIST") or bool((band_state or {}).get("sleep_signal")):
        suppressed_by.append("sleep_or_off_wrist_guard")

    if isinstance(pc_presence, dict) and bool(pc_presence.get("inMeeting")):
        suppressed_by.append("meeting_guard")

    if away_from_home:
        suppressed_by.append("away_or_driving_guard")

    entries = ledger if ledger is not None else load_intervention_ledger(config.data_dir, limit=100)
    wrist_today = 0
    cooldown_sec = max(60, int(config.agent_cooldown_min) * 60)
    in_cooldown = False
    for row in entries:
        if not isinstance(row, dict):
            continue
        if str(row.get("channel") or "") != "band_wrist" or row.get("dryRun"):
            continue
        if str(row.get("date") or "") == today_str:
            wrist_today += 1
        row_ts = float(row.get("ts") or 0.0)
        if str(row.get("fingerprint") or "") == fingerprint and (cur_ts - row_ts) < cooldown_sec:
            in_cooldown = True

    if not force:
        if in_cooldown:
            suppressed_by.append("cooldown_guard")
        if wrist_today >= int(config.agent_max_daily_wrist_alerts):
            suppressed_by.append("daily_budget_guard")

    allow_wrist = len(suppressed_by) == 0
    allow_webhook = bool(anomalies) and ("cooldown_guard" not in suppressed_by)
    max_channel = "band_wrist" if allow_wrist else ("agent_webhook" if (allow_webhook and config.agent_webhook_url) else "memory_only")

    return {
        "allowWrist": allow_wrist,
        "allowWebhook": allow_webhook,
        "effectiveMaxChannel": max_channel,
        "suppressedBy": suppressed_by,
        "wristAlertsToday": wrist_today,
        "dailyBudget": int(config.agent_max_daily_wrist_alerts),
        "cooldownMin": int(config.agent_cooldown_min),
        "fingerprint": fingerprint,
    }


def _call_openai_compatible_llm(
    config: Config,
    system_prompt: str,
    user_prompt: str,
    *,
    timeout: float = 20.0,
) -> dict[str, Any]:
    url = config.agent_llm_base_url.rstrip("/")
    if not url.endswith("/chat/completions"):
        url = f"{url}/chat/completions"
    payload = {
        "model": config.agent_llm_model,
        "temperature": 0.2,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    status, data = post_json(url, payload, token=config.agent_llm_api_key, timeout=timeout)
    if not (200 <= status < 300):
        raise RuntimeError(f"LLM HTTP {status}: {data}")
    content = (
        (((data.get("choices") or [{}])[0]).get("message") or {}).get("content")
        if isinstance(data, dict)
        else ""
    )
    if not isinstance(content, str) or not content.strip():
        raise ValueError("LLM returned empty content")
    clean = content.strip()
    if clean.startswith("```"):
        clean = clean.strip("`").lstrip("json").strip()
    parsed = json.loads(clean)
    if not isinstance(parsed, dict):
        raise ValueError("LLM JSON output is not an object")
    return parsed


def _deterministic_policy_decision(
    detection: dict[str, Any],
    memory_context: dict[str, Any],
    guardrail: dict[str, Any],
) -> dict[str, Any]:
    """Deterministic grounded intervention synthesizer used when offline or LLM is unavailable."""
    anomalies = detection.get("anomalies") or []
    if not anomalies:
        return {
            "should_intervene": False,
            "urgency": "low",
            "channel": "memory_only",
            "wrist_title": "状态平稳",
            "wrist_body": f"恢复指数 {detection.get('readinessScore', '--')}/100，保持当前节奏。",
            "rationale": "各项核心体征均在个人 EWMA 基线正常波动范围内，无需打扰。",
            "recommended_action": "maintain_routine",
            "launch_rpk": "",
            "memory_citations": [],
            "safety_note": DEFAULT_MEDICAL_SAFETY_NOTE,
        }

    codes = {a["code"] for a in anomalies}
    primary = anomalies[0]
    urgency = str(primary.get("severity") or "medium")
    mm_hits = (memory_context.get("mrmem") or {}).get("hits") or []
    mm_standing = (memory_context.get("mrmem") or {}).get("standing") or []
    citations = [str(h.get("text") or "")[:120] for h in (mm_hits[:2] + mm_standing[:1]) if h.get("text")]
    mem_blob = " ".join(citations)

    prefers_breathing = any(k in mem_blob for k in ("呼吸", "正念", "breathing", "冥想"))
    prefers_hydration = any(k in mem_blob for k in ("喝水", "补水", "250ml", "hydration"))
    prefers_deload = any(k in mem_blob for k in ("减量", "低强度", "取消高强度", "deload", "恢复跑"))

    if "spo2_dip" in codes:
        action = "rest_and_monitor"
        title = "血氧波动提醒"
        body = f"静息血氧低至{primary['observed']}%，先深呼吸并静坐复测；如感不适请及时就医。"
        launch_rpk = ""
    elif "late_night_focus_cutoff" in codes:
        ln = next(a for a in anomalies if a["code"] == "late_night_focus_cutoff")
        action = "circadian_cutoff_sleep_now"
        if ln.get("tier") == "emergency_stop_loss":
            title = "防通宵紧急止损"
            body = "已过03:30！立刻停手睡觉，闹钟掐11:00前，绝不过午起。"
        else:
            title = "02:30 专注熔断"
            body = "已越过02:30晚睡滑坡线，停手洗漱入睡，避免滑向通宵。"
        launch_rpk = ""
    elif "post_allnighter_noon_guard" in codes:
        ng = next(a for a in anomalies if a["code"] == "post_allnighter_noon_guard")
        action = "circadian_anti_noon_lockin"
        if ng.get("tier") == "post_noon_wake":
            title = "过午起床·防锁死"
            body = "醒过12:00次晚通宵概率飙升至35%，下午禁补觉，今晚01:00准时睡。"
        elif ng.get("tier") == "allnighter_short_sleep":
            title = "通宵次日止损"
            body = "昨晚熬夜短睡，下午最多小憩25分钟，把睡压留给今晚一次补满。"
        else:
            title = "午后控睡提醒"
            body = "昨晚主睡偏短，午睡请掐25分钟闹钟，避免清空今晚睡压。"
        launch_rpk = ""
    elif "excessive_afternoon_nap" in codes:
        en = next(a for a in anomalies if a["code"] == "excessive_afternoon_nap")
        action = "cap_afternoon_nap"
        if en.get("illnessModulated"):
            title = "病程恢复·控午睡"
            body = f"今天午休{en['observed']}分，生病期可多休但明日建议收在60分内防早醒。"
        else:
            title = "午后补觉过长"
            body = f"今日午睡{en['observed']}分易耗尽晚间睡压，明日建议闹钟掐30分钟内。"
        launch_rpk = ""
    elif "illness_recovery_watch" in codes and len(codes) == 1:
        ir = next(a for a in anomalies if a["code"] == "illness_recovery_watch")
        action = "rest_and_hydrate"
        title = "感冒恢复追踪"
        body = f"{ir['evidence'][:72]}"
        launch_rpk = ""
    elif "acute_load_mismatch" in codes or ("hrv_drop" in codes and "rhr_spike" in codes):
        action = "reduce_training_load"
        title = "恢复偏弱·建议减量"
        hint = "结合历史记录，今日改为轻度拉伸与补水" if (prefers_deload or prefers_hydration) else "今日避免高强度冲刺，提前补水休息"
        body = f"HRV {detection['current'].get('sleepHrvMs', '--')}ms、静息心率偏高；{hint}。"
        launch_rpk = "com.jason.focus" if prefers_breathing else ""
    elif "sleep_hr_elevation" in codes:
        sh = next(a for a in anomalies if a["code"] == "sleep_hr_elevation")
        action = "rest_and_monitor"
        title = "夜间心率偏高"
        obs_hr = sh.get("observed")
        base_hr = sh.get("baseline")
        if obs_hr is not None and base_hr is not None and float(obs_hr) > 0.0 and float(base_hr) > 0.0:
            body = f"夜间睡眠心率均{obs_hr}（基线{base_hr}bpm），今日减量并留意体温与恢复。"
        else:
            body = "夜间睡眠心率异常抬高，今日建议减量休息并留意体温与恢复状态。"
        launch_rpk = ""
    elif "acute_stress_sedentary" in codes:
        action = "breathing_1min" if prefers_breathing else "hydrate_and_stretch"
        title = "高压力久坐·起身"
        body = (
            "压力偏高且连续静坐，按你的有效习惯先做1分钟呼吸并补水250ml。"
            if (prefers_breathing or prefers_hydration)
            else f"压力{primary['observed']}且静坐{detection.get('seatedMinutes', 45)}m，起身活动并喝口水。"
        )
        launch_rpk = "com.jason.focus"
    elif "circadian_sri_drift" in codes:
        dr = next(a for a in anomalies if a["code"] == "circadian_sri_drift")
        action = "stabilize_circadian_anchor"
        title = "作息漂移预警"
        body = f"{dr['evidence'][:68]}。建议稳住01:30入睡与午后控睡。"
        launch_rpk = ""
    elif "hrv_drop" in codes or "sleep_debt" in codes:
        action = "early_wind_down"
        title = "恢复透支·早休"
        body = (
            "结合过往恢复经验：今晚提前30分钟收工、做1分钟呼吸并补足水分。"
            if (prefers_breathing or prefers_hydration)
            else "睡眠/HRV 低于个人基线，建议减少晚间高强度用脑并提早入睡。"
        )
        launch_rpk = ""
    else:
        action = "hydrate_and_stretch"
        title = "体征波动提醒"
        body = f"{primary['evidence'][:64]}，建议放缓节奏并注意恢复。"
        launch_rpk = ""

    evidence_summary = "；".join(a["evidence"] for a in anomalies[:3])
    mem_clause = f" 检索到 {len(citations)} 条长期记忆线索辅助决策。" if citations else " 暂无相关历史干预记忆，按基线安全策略执行。"
    rationale = f"检测到 {len(anomalies)} 项体征偏离：{evidence_summary}。{mem_clause}"

    return {
        "should_intervene": True,
        "urgency": urgency,
        "channel": guardrail["effectiveMaxChannel"],
        "wrist_title": title[:16],
        "wrist_body": body[:80],
        "rationale": rationale,
        "recommended_action": action,
        "launch_rpk": launch_rpk if guardrail["allowWrist"] else "",
        "memory_citations": citations,
        "safety_note": DEFAULT_MEDICAL_SAFETY_NOTE,
    }


def synthesize_intervention(
    detection: dict[str, Any],
    memory_context: dict[str, Any],
    guardrail: dict[str, Any],
    config: Config,
    *,
    llm_fn: Callable[[str, str], dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], str]:
    """Synthesize a grounded intervention via LLM (when configured) or deterministic policy fallback."""
    anomalies = detection.get("anomalies") or []
    if not anomalies:
        return _deterministic_policy_decision(detection, memory_context, guardrail), "deterministic_noop"

    use_llm = llm_fn is not None or bool(config.agent_llm_base_url)
    reasoner = "deterministic_policy"
    decision: dict[str, Any] | None = None

    if use_llm:
        system_prompt = (
            "You are a cautious wearable physiological telemetry agent. "
            "Ground EVERY claim strictly in the provided SQLite telemetry, EWMA baselines, and MR-Mem/Statebar memory hits. "
            "Never diagnose diseases. Output STRICT JSON with keys: "
            "should_intervene (bool), urgency (low|medium|high), channel (band_wrist|agent_webhook|memory_only), "
            "wrist_title (<=16 Chinese chars), wrist_body (<=80 Chinese chars), rationale (concise Chinese), "
            "recommended_action (breathing_1min|hydrate_and_stretch|early_wind_down|reduce_training_load|rest_and_monitor), "
            "launch_rpk ('' or 'com.jason.focus'), memory_citations (list[str]), safety_note (string)."
        )
        user_prompt = json.dumps(
            {
                "date": detection.get("date"),
                "readinessScore": detection.get("readinessScore"),
                "ewmaBaseline": detection.get("ewmaBaseline"),
                "current": detection.get("current"),
                "anomalies": anomalies,
                "guardrail": guardrail,
                "mrmemHits": (memory_context.get("mrmem") or {}).get("hits") or [],
                "mrmemStanding": (memory_context.get("mrmem") or {}).get("standing") or [],
                "statebarStates": (memory_context.get("statebar") or {}).get("activeStates") or [],
            },
            ensure_ascii=False,
        )
        try:
            raw_dec = (
                llm_fn(system_prompt, user_prompt)
                if llm_fn is not None
                else _call_openai_compatible_llm(config, system_prompt, user_prompt)
            )
            decision = {
                "should_intervene": bool(raw_dec.get("should_intervene", True)),
                "urgency": str(raw_dec.get("urgency") or anomalies[0]["severity"]).lower(),
                "channel": str(raw_dec.get("channel") or guardrail["effectiveMaxChannel"]).lower(),
                "wrist_title": str(raw_dec.get("wrist_title") or "健康恢复提醒")[:16],
                "wrist_body": str(raw_dec.get("wrist_body") or anomalies[0]["evidence"])[:80],
                "rationale": str(raw_dec.get("rationale") or anomalies[0]["evidence"])[:400],
                "recommended_action": str(raw_dec.get("recommended_action") or "hydrate_and_stretch")[:40],
                "launch_rpk": str(raw_dec.get("launch_rpk") or "")[:32],
                "memory_citations": [str(x)[:160] for x in (raw_dec.get("memory_citations") or [])[:5]],
                "safety_note": str(raw_dec.get("safety_note") or DEFAULT_MEDICAL_SAFETY_NOTE)[:200],
            }
            if decision["urgency"] not in ("low", "medium", "high"):
                decision["urgency"] = anomalies[0]["severity"]
            if decision["channel"] not in ("band_wrist", "agent_webhook", "memory_only"):
                decision["channel"] = guardrail["effectiveMaxChannel"]
            reasoner = "llm_json_schema"
        except (
            OSError,
            urllib.error.URLError,
            json.JSONDecodeError,
            ValueError,
            KeyError,
            TypeError,
            RuntimeError,
        ) as exc:
            logger.warning("LLM synthesis failed, falling back to deterministic policy: %s", exc)
            decision = None

    if decision is None:
        decision = _deterministic_policy_decision(detection, memory_context, guardrail)
        reasoner = "deterministic_policy"

    # Hard defense-in-depth override: LLM can NEVER bypass deterministic safety guardrails
    overridden = False
    if decision["channel"] == "band_wrist" and not guardrail["allowWrist"]:
        decision["channel"] = guardrail["effectiveMaxChannel"]
        decision["launch_rpk"] = ""
        overridden = True
    if decision["channel"] == "agent_webhook" and not guardrail["allowWebhook"]:
        decision["channel"] = "memory_only"
        overridden = True
    decision["guardrailOverridden"] = overridden
    return decision, reasoner


def run_proactive_health_cycle(
    store: HealthRawStore,
    config: Config,
    *,
    as_of_date: str | None = None,
    now_ts: float | None = None,
    dry_run: bool = True,
    write_memory: bool = False,
    force: bool = False,
    mrmem_client: MrMemClient | None = None,
    statebar_client: StatebarClient | None = None,
    llm_fn: Callable[[str, str], dict[str, Any]] | None = None,
    webhook_fn: Callable[[str, str, dict[str, Any]], tuple[int, Any]] | None = None,
    band_state_override: dict[str, Any] | None = None,
    pc_presence_override: dict[str, Any] | None = None,
    stress_override: dict[str, Any] | None = None,
    seated_min_override: int | None = None,
    away_override: bool | None = None,
) -> dict[str, Any]:
    """Execute one complete auditable closed-loop health agent cycle."""
    t0 = time.monotonic()
    cur_ts = float(time.time() if now_ts is None else now_ts)
    ts_iso = datetime.fromtimestamp(cur_ts, tz=timezone.utc).astimezone(config.tzinfo).replace(microsecond=0).isoformat()

    # Stage 1: Multi-signal EWMA anomaly detection
    t_det0 = time.monotonic()
    detection = detect_physiological_anomalies(
        store,
        config,
        as_of_date=as_of_date,
        now_ts=cur_ts,
        band_state_override=band_state_override,
        pc_presence_override=pc_presence_override,
        stress_override=stress_override,
        seated_min_override=seated_min_override,
    )
    det_ms = int((time.monotonic() - t_det0) * 1000)

    # Stage 2: Long-term memory & live state recall (MR-Mem + Statebar)
    t_mem0 = time.monotonic()
    memory_context = recall_long_term_context(
        detection["anomalies"],
        detection,
        config,
        mrmem_client=mrmem_client,
        statebar_client=statebar_client,
    )
    mem_ms = int((time.monotonic() - t_mem0) * 1000)

    # Stage 3: Defense-in-depth guardrails
    pc_presence = pc_presence_override if pc_presence_override is not None else load_pc_presence(config.data_dir, now_ts=cur_ts)
    away_now = (
        bool(away_override)
        if away_override is not None
        else _is_phone_away_from_home(config.data_dir, now_ms=int(cur_ts * 1000))
    )
    guardrail = evaluate_guardrails(
        config,
        anomalies=detection["anomalies"],
        band_state=detection["bandState"],
        pc_presence=pc_presence,
        away_from_home=away_now,
        now_ts=cur_ts,
        force=force,
    )

    # Stage 4: Grounded LLM or deterministic policy synthesis
    t_syn0 = time.monotonic()
    decision, reasoner = synthesize_intervention(
        detection,
        memory_context,
        guardrail,
        config,
        llm_fn=llm_fn,
    )
    syn_ms = int((time.monotonic() - t_syn0) * 1000)

    trace_seed = f"{detection['date']}:{guardrail['fingerprint']}:{int(cur_ts)}"
    trace_id = hashlib.sha256(trace_seed.encode("utf-8")).hexdigest()[:12]

    # Stage 5: Action dispatch (wrist outbox / companion agent webhook)
    dispatch: dict[str, Any] = {
        "dryRun": bool(dry_run),
        "channel": decision["channel"],
        "wristQueued": False,
        "webhookSent": False,
    }
    if decision["should_intervene"] and not dry_run:
        if decision["channel"] == "band_wrist":
            cmd = {
                "type": "desk_alert",
                "title": decision["wrist_title"],
                "body": decision["wrist_body"],
                "appName": "健康Agent",
                "launchRpk": decision.get("launch_rpk") or "",
                "reason": f"health_agent:{','.join(a['code'] for a in detection['anomalies'][:2])}",
                "traceId": trace_id,
            }
            q_res = enqueue_mobile_outbox_command(config.data_dir, cmd)
            dispatch["wristQueued"] = bool(q_res.get("ok"))
            dispatch["outboxCommand"] = cmd
            dispatch["pendingOutboxCount"] = q_res.get("pendingCount")
        if config.agent_webhook_url and (decision["channel"] in ("agent_webhook", "band_wrist")):
            wh_payload = {
                "traceId": trace_id,
                "timestamp": ts_iso,
                "date": detection["date"],
                "readinessScore": detection["readinessScore"],
                "anomalies": detection["anomalies"],
                "decision": decision,
                "guardrail": guardrail,
            }
            try:
                if webhook_fn is not None:
                    wh_status, wh_body = webhook_fn(config.agent_webhook_url, config.agent_webhook_token, wh_payload)
                else:
                    wh_status, wh_body = post_json(
                        config.agent_webhook_url,
                        wh_payload,
                        token=config.agent_webhook_token,
                        timeout=10.0,
                    )
                dispatch["webhookSent"] = 200 <= int(wh_status) < 300
                dispatch["webhookStatus"] = wh_status
                dispatch["webhookResponse"] = wh_body
            except (OSError, urllib.error.URLError, ValueError, TypeError, RuntimeError) as exc:
                dispatch["webhookError"] = str(exc)

    # Stage 6: Closed-loop episodic writeback to MR-Mem & Statebar
    writeback: dict[str, Any] = {"skipped": True, "reason": "dry_run_or_noop"}
    should_writeback = bool(detection["anomalies"]) and ((not dry_run) or write_memory)
    if should_writeback:
        writeback = writeback_intervention_episode(
            config,
            trace_id=trace_id,
            timestamp_iso=ts_iso,
            day_date=detection["date"],
            anomalies=detection["anomalies"],
            decision=decision,
            dispatch_result=dispatch,
            mrmem_client=mrmem_client,
            statebar_client=statebar_client,
        )

    ledger_entry = {
        "traceId": trace_id,
        "ts": round(cur_ts, 1),
        "timestamp": ts_iso,
        "date": detection["date"],
        "fingerprint": guardrail["fingerprint"],
        "anomalyCodes": [a["code"] for a in detection["anomalies"]],
        "readinessScore": detection["readinessScore"],
        "channel": decision["channel"],
        "action": decision["recommended_action"],
        "reasoner": reasoner,
        "dryRun": bool(dry_run),
        "suppressedBy": guardrail["suppressedBy"],
        "wristQueued": dispatch["wristQueued"],
        "memoryWritebackOk": bool((writeback.get("mrmem") or {}).get("ok")),
    }
    _append_intervention_ledger(config.data_dir, ledger_entry)

    total_ms = int((time.monotonic() - t0) * 1000)
    return {
        "ok": True,
        "traceId": trace_id,
        "timestamp": ts_iso,
        "dryRun": bool(dry_run),
        "reasoner": reasoner,
        "latencyMs": {
            "detect": det_ms,
            "memoryRecall": mem_ms,
            "synthesize": syn_ms,
            "total": total_ms,
        },
        "detection": detection,
        "memoryContext": memory_context,
        "guardrail": guardrail,
        "decision": decision,
        "dispatch": dispatch,
        "memoryWriteback": writeback,
    }
