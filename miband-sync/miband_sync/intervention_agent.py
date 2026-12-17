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
import statistics
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .aggregator import aggregate_day
from .config import Config
from .desk_coach import DeskCoach, load_pc_presence
from .football_bridge import build_football_dashboard_data
from .http_utils import post_json
from .memory_bridge import MrMemClient, StatebarClient, writeback_intervention_episode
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
}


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
    except Exception:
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
    }


def compute_ewma_readiness(
    store: HealthRawStore,
    config: Config,
    *,
    as_of_date: str | None = None,
    lookback_days: int = 28,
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
        history.append(
            {
                "date": day,
                "sleepHours": rec.sleep_hours,
                "deepSleepPct": rec.deep_sleep_pct,
                "rhrBpm": rec.rhr_bpm,
                "sleepHrvMs": hrv_avg,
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
        fb_dash = build_football_dashboard_data(store, config)
        lt = fb_dash.get("loadTrend") if isinstance(fb_dash, dict) else None
        if isinstance(lt, dict) and lt.get("ratio") is not None and float(lt.get("chronic") or 0.0) > 0:
            acwr_ratio = round(float(lt["ratio"]), 2)
            acwr_label = str(lt.get("label") or "")
    except Exception:
        pass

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

    readiness_score = int(max(15, min(100, round(score))))
    tier = (
        "optimal"
        if readiness_score >= 80
        else ("moderate" if readiness_score >= 62 else ("strained" if readiness_score >= 45 else "recovery_needed"))
    )
    hrv_autonomic = compute_hrv_autonomic_metrics(history, target_day)
    sleep_regularity = compute_sleep_regularity_index(store, config, as_of_date=target_day, window_days=14)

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
    return {
        "ok": True,
        "date": readiness["date"],
        "capturedAt": datetime.fromtimestamp(cur_ts, tz=timezone.utc).astimezone(config.tzinfo).replace(microsecond=0).isoformat(),
        "deviceId": config.device_id,
        "daily": readiness["current"],
        "ewmaBaseline": readiness["ewmaBaseline"],
        "hrvAutonomic": readiness.get("hrvAutonomic"),
        "sleepRegularity": readiness.get("sleepRegularity"),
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


def detect_physiological_anomalies(
    store: HealthRawStore,
    config: Config,
    *,
    as_of_date: str | None = None,
    now_ts: float | None = None,
    band_state_override: dict[str, Any] | None = None,
    stress_override: dict[str, Any] | None = None,
    seated_min_override: int | None = None,
) -> dict[str, Any]:
    """Detect structured multi-signal physiological anomalies against personal EWMA baselines."""
    cur_ts = float(time.time() if now_ts is None else now_ts)
    readiness = compute_ewma_readiness(store, config, as_of_date=as_of_date)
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
    if cur_sleep is not None:
        if float(cur_sleep) < 5.5 or (float(cur_sleep) < 6.2 and cur_deep is not None and float(cur_deep) < 12.0):
            sev = "high" if float(cur_sleep) < 4.5 else "medium"
            ref_sleep = float(base_sleep) if base_sleep else 7.2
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
    elif "acute_load_mismatch" in codes or ("hrv_drop" in codes and "rhr_spike" in codes):
        action = "reduce_training_load"
        title = "恢复偏弱·建议减量"
        hint = "结合历史记录，今日改为轻度拉伸与补水" if (prefers_deload or prefers_hydration) else "今日避免高强度冲刺，提前补水休息"
        body = f"HRV {detection['current'].get('sleepHrvMs', '--')}ms、静息心率偏高；{hint}。"
        launch_rpk = "com.jason.focus" if prefers_breathing else ""
    elif "acute_stress_sedentary" in codes:
        action = "breathing_1min" if prefers_breathing else "hydrate_and_stretch"
        title = "高压力久坐·起身"
        body = (
            "压力偏高且连续静坐，按你的有效习惯先做1分钟呼吸并补水250ml。"
            if (prefers_breathing or prefers_hydration)
            else f"压力{primary['observed']}且静坐{detection.get('seatedMinutes', 45)}m，起身活动并喝口水。"
        )
        launch_rpk = "com.jason.focus"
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
        except Exception as exc:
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
            except Exception as exc:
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
