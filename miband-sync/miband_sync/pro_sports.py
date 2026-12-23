"""Pro-Sports Telemetry & Endurance/Intermittent Performance Analytics.

Zero-dependency pure-Python implementation of peer-reviewed sports science models
spanning running, trail/hiking, road cycling, swimming, strength/HIIT, and team sports:

1. Minetti et al. (2002) 5th-order metabolic cost of running/walking on slopes (-45%..+45%),
   Grade-Adjusted Pace (GAP), Normalized Graded Speed/Pace (NGP, 30s 4th-power), and climbing VAM.
2. Friel / TrainingPeaks Aerobic Decoupling (Pa:Hr cardiac drift) & Efficiency Factor (EF),
   plus late-session cadence/stride form drift.
3. Submaximal VO2max estimation (ACSM running metabolic equation + Swain 1998 %HRR ≈ %VO2R)
   with strict steady-state quality gates, anchored by Uth et al. (2004) HR_max/HR_rest floor.
4. Jack Daniels & Gilbert (1979) VDOT fitness index, race-time equivalent predictor (5K..Marathon),
   and E/M/T/I training pace zones.
5. Mean-Maximal Speed Profile (MMP, 10s..60m) and 2-parameter hyperbolic Critical Speed (CS & D').
6. Universal Di Prampero (2005) / Osgnach (2010) Metabolic Power (W/kg, kJ/kg, high-power time)
   and Martin et al. (1998) Road Cycling Mechanical Power + Coggan 30s Normalized Power (NP/VI).
7. Banister/Coggan Performance Management Chart (CTL 42d, ATL 7d, TSB Form, 7d Ramp Rate),
   hrTSS normalization, Foster (1998) Weekly Training Monotony & Strain (2.0 risk threshold),
   and Seiler 3-Zone Training Intensity Distribution (TID) + Treff (2019/2024) Polarization Index.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from .config import load_timezone
from .xiaomi_sports import analyze_workout_telemetry

GRAVITY_MPS2 = 9.80665
MINETTI_FLAT_RUN_COST = 3.6
MINETTI_FLAT_WALK_COST = 2.5
_DEFAULT_TZ = load_timezone("Asia/Shanghai")


# ---------------------------------------------------------------------------
# 1. Minetti (2002) Slope Metabolic Cost, GAP, NGP & Climbing VAM
# ---------------------------------------------------------------------------


def minetti_energy_cost(grade: float, *, mode: str = "running") -> float:
    """Minetti et al. (2002, J Appl Physiol) net metabolic cost in J/(kg·m).

    Strictly clamped to calibrated gradient window [-0.45, +0.45] to prevent
    5th-order polynomial divergence on steep barometric spikes.
    """
    i = max(-0.45, min(0.45, float(grade)))
    i2 = i * i
    i3 = i2 * i
    i4 = i3 * i
    i5 = i4 * i
    if mode == "walking":
        cost = 280.5 * i5 - 58.7 * i4 - 76.8 * i3 + 51.9 * i2 + 19.6 * i + 2.5
    else:
        cost = 155.4 * i5 - 30.4 * i4 - 43.3 * i3 + 46.3 * i2 + 19.5 * i + 3.6
    return max(0.8, cost)


def grade_adjusted_speed_mps(speed_mps: float, grade: float, *, mode: str = "running") -> float:
    """Convert slope speed to equivalent flat-ground speed using Minetti (2002) cost ratio."""
    v = max(0.0, float(speed_mps))
    if v <= 0.0:
        return 0.0
    flat_cost = MINETTI_FLAT_WALK_COST if mode == "walking" else MINETTI_FLAT_RUN_COST
    ratio = minetti_energy_cost(grade, mode=mode) / flat_cost
    # Cap extreme downhill speed deflation so steep braking doesn't produce near-zero GAP
    ratio = max(0.55, min(4.5, ratio))
    return v * ratio


def _median_smooth(vals: Sequence[float | None], half_win: int = 2) -> list[float | None]:
    n = len(vals)
    out: list[float | None] = [None] * n
    for i in range(n):
        if vals[i] is None:
            continue
        win = [float(vals[j]) for j in range(max(0, i - half_win), min(n, i + half_win + 1)) if vals[j] is not None]
        out[i] = float(statistics.median(win)) if win else None
    return out


def _normalize_samples(samples: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    by_ts: dict[int, dict[str, Any]] = {}
    for raw in samples:
        ts = raw.get("ts_sec") if raw.get("ts_sec") is not None else raw.get("tsSec")
        if ts is None:
            continue
        ts_i = int(round(float(ts)))
        hr = raw.get("heart_rate") if raw.get("heart_rate") is not None else raw.get("hr")
        spd = raw.get("speed_mps") if raw.get("speed_mps") is not None else raw.get("speedMps")
        pace = raw.get("pace_sec_km") if raw.get("pace_sec_km") is not None else raw.get("paceSecKm")
        dist_dm = raw.get("dist_dm") if raw.get("dist_dm") is not None else raw.get("distDm")
        cad = raw.get("cadence_spm") if raw.get("cadence_spm") is not None else raw.get("cadenceSpm")
        steps = raw.get("steps")
        alt = (
            raw.get("alt_m")
            if raw.get("alt_m") is not None
            else (raw.get("altitude_m") if raw.get("altitude_m") is not None else raw.get("alt"))
        )
        stat = bool(raw.get("is_stationary") or raw.get("stationaryClamped"))

        spd_v: float | None = None
        if stat:
            spd_v = 0.0
        elif spd is not None and math.isfinite(float(spd)) and 0.0 <= float(spd) <= 30.0:
            spd_v = float(spd)
        elif pace is not None and 90 <= float(pace) <= 3600:
            spd_v = 1000.0 / float(pace)
        elif dist_dm is not None and 0 <= float(dist_dm) <= 250:
            spd_v = float(dist_dm) / 10.0

        alt_v = float(alt) if (alt is not None and math.isfinite(float(alt)) and -500.0 <= float(alt) <= 9000.0) else None
        hr_v = float(hr) if (hr is not None and 30 <= float(hr) <= 235) else None
        cad_v = float(cad) if (cad is not None and 0 <= float(cad) <= 260) else None
        steps_v = int(steps) if (steps is not None and 0 <= int(steps) <= 15) else None

        row = {
            "ts": ts_i,
            "hr": hr_v,
            "spd": spd_v,
            "cad": cad_v,
            "steps": steps_v,
            "alt": alt_v,
            "stat": stat,
        }
        prev = by_ts.get(ts_i)
        if prev is None:
            by_ts[ts_i] = row
        else:
            for k in ("hr", "spd", "cad", "steps", "alt"):
                if row[k] is not None:
                    prev[k] = row[k]
            prev["stat"] = bool(prev["stat"] or row["stat"])

    norm = [by_ts[t] for t in sorted(by_ts.keys())]
    if not norm:
        return []

    # Assign contiguous segment ids (pause break if gap > 5s) and per-sample dt
    seg = 0
    norm[0]["dt"] = 1
    norm[0]["seg"] = 0
    for i in range(1, len(norm)):
        gap = norm[i]["ts"] - norm[i - 1]["ts"]
        if gap > 5:
            seg += 1
            norm[i]["dt"] = 1
        else:
            norm[i]["dt"] = max(1, gap)
        norm[i]["seg"] = seg

    # Smooth altitude & compute grade over >= 20m contiguous horizontal span
    sm_alt = _median_smooth([r["alt"] for r in norm], half_win=2)
    cum_dist = [0.0] * len(norm)
    for i in range(len(norm)):
        norm[i]["alt_sm"] = sm_alt[i]
        v = float(norm[i]["spd"] or 0.0)
        step_d = v * norm[i]["dt"]
        cum_dist[i] = (cum_dist[i - 1] if (i > 0 and norm[i]["seg"] == norm[i - 1]["seg"]) else 0.0) + step_d
        norm[i]["cum_d"] = cum_dist[i]

    for i in range(len(norm)):
        if norm[i]["alt_sm"] is None:
            norm[i]["grade"] = 0.0
            continue
        seg_i = norm[i]["seg"]
        lo = i
        while lo > 0 and norm[lo - 1]["seg"] == seg_i and (norm[i]["cum_d"] - norm[lo]["cum_d"]) < 15.0:
            lo -= 1
        hi = i
        while hi + 1 < len(norm) and norm[hi + 1]["seg"] == seg_i and (norm[hi]["cum_d"] - norm[i]["cum_d"]) < 15.0:
            hi += 1
        dh = norm[hi]["cum_d"] - norm[lo]["cum_d"]
        if dh >= 20.0 and norm[hi]["alt_sm"] is not None and norm[lo]["alt_sm"] is not None:
            dz = float(norm[hi]["alt_sm"]) - float(norm[lo]["alt_sm"])
            norm[i]["grade"] = max(-0.45, min(0.45, dz / dh))
        else:
            norm[i]["grade"] = 0.0

    # Derive instantaneous longitudinal acceleration (m/s^2) via central diff within segment
    for i in range(len(norm)):
        v_cur = norm[i]["spd"]
        if v_cur is None:
            norm[i]["accel"] = 0.0
            continue
        prev_ok = i > 0 and norm[i - 1]["seg"] == norm[i]["seg"] and norm[i - 1]["spd"] is not None
        next_ok = i + 1 < len(norm) and norm[i + 1]["seg"] == norm[i]["seg"] and norm[i + 1]["spd"] is not None
        if prev_ok and next_ok:
            dt_span = max(1.0, float(norm[i + 1]["ts"] - norm[i - 1]["ts"]))
            acc = (float(norm[i + 1]["spd"]) - float(norm[i - 1]["spd"])) / dt_span
        elif prev_ok:
            dt_span = max(1.0, float(norm[i]["ts"] - norm[i - 1]["ts"]))
            acc = (float(v_cur) - float(norm[i - 1]["spd"])) / dt_span
        else:
            acc = 0.0
        norm[i]["accel"] = max(-5.0, min(5.0, acc))

    return norm


def compute_gap_and_elevation(
    norm: Sequence[dict[str, Any]],
    *,
    mode: str = "running",
) -> dict[str, Any]:
    """Compute elevation gain/loss (with 1.5m hysteresis), Minetti GAP, 30s NGP, and climbing VAM."""
    has_alt = sum(1 for r in norm if r["alt_sm"] is not None) >= 10
    gain_m = 0.0
    loss_m = 0.0
    if has_alt:
        anchor: float | None = None
        prev_seg: int | None = None
        for r in norm:
            a = r["alt_sm"]
            if a is None:
                continue
            if prev_seg != r["seg"] or anchor is None:
                anchor = float(a)
                prev_seg = r["seg"]
                continue
            delta = float(a) - anchor
            if delta >= 1.5:
                gain_m += delta
                anchor = float(a)
            elif delta <= -1.5:
                loss_m += -delta
                anchor = float(a)

    gap_speeds: list[float] = []
    moving_d = 0.0
    moving_t = 0.0
    gap_weighted_d = 0.0
    climb_gain_m = 0.0
    climb_time_s = 0.0
    rolling_30s_gap4: list[float] = []

    for r in norm:
        v = float(r["spd"] or 0.0)
        g = float(r["grade"] or 0.0) if has_alt else 0.0
        gv = grade_adjusted_speed_mps(v, g, mode=mode) if v >= 0.4 else 0.0
        gap_speeds.append(gv)
        dt = float(r["dt"])
        if v >= 0.4:
            moving_d += v * dt
            moving_t += dt
            gap_weighted_d += gv * dt
            if has_alt and g >= 0.03:
                climb_gain_m += v * g * dt
                climb_time_s += dt

    # 30-second rolling average raised to the 4th power -> Normalized Graded Speed/Pace (NGP)
    n = len(norm)
    for i in range(n):
        if (norm[i]["spd"] or 0.0) < 0.4:
            continue
        t_cur = norm[i]["ts"]
        seg_i = norm[i]["seg"]
        lo = i
        while lo > 0 and norm[lo - 1]["seg"] == seg_i and (t_cur - norm[lo - 1]["ts"]) <= 29:
            lo -= 1
        win = [gap_speeds[k] for k in range(lo, i + 1) if gap_speeds[k] > 0.0]
        if len(win) >= 10:
            mean_v = sum(win) / len(win)
            rolling_30s_gap4.append(mean_v ** 4)

    gap_avg_v = (gap_weighted_d / moving_t) if moving_t > 10.0 else None
    ngp_v = (sum(rolling_30s_gap4) / len(rolling_30s_gap4)) ** 0.25 if rolling_30s_gap4 else gap_avg_v
    vam = (climb_gain_m / (climb_time_s / 3600.0)) if (has_alt and climb_time_s >= 60.0 and climb_gain_m >= 10.0) else None

    return {
        "hasAltitude": has_alt,
        "elevationGainM": round(gain_m, 1) if has_alt else None,
        "elevationLossM": round(loss_m, 1) if has_alt else None,
        "gapAvgSpeedMps": round(gap_avg_v, 3) if gap_avg_v else None,
        "gapPaceSecKm": round(1000.0 / gap_avg_v, 1) if (gap_avg_v and gap_avg_v >= 0.5) else None,
        "ngpSpeedMps": round(ngp_v, 3) if ngp_v else None,
        "ngpPaceSecKm": round(1000.0 / ngp_v, 1) if (ngp_v and ngp_v >= 0.5) else None,
        "vamMetersPerHour": round(vam, 1) if vam is not None else None,
        "_gapSeries": gap_speeds,
    }


# ---------------------------------------------------------------------------
# 2. Aerobic Decoupling (Pa:Hr) & Form Drift
# ---------------------------------------------------------------------------


def compute_aerobic_decoupling(
    norm: Sequence[dict[str, Any]],
    gap_series: Sequence[float] | None = None,
    *,
    min_moving_sec: int = 720,
) -> dict[str, Any]:
    """Joe Friel / TrainingPeaks Aerobic Decoupling (Pa:Hr) and cadence/stride drift.

    Excludes initial warm-up kinetic lag (first 5 min or 15% of session) and compares
    Efficiency Factor (EF = speed_m_per_min / HR) between first and second steady halves.
    """
    valid_idxs: list[int] = []
    for i, r in enumerate(norm):
        v = gap_series[i] if (gap_series is not None and i < len(gap_series) and gap_series[i] > 0.0) else float(r["spd"] or 0.0)
        if v >= 1.2 and r["hr"] is not None and not r["stat"]:
            valid_idxs.append(i)

    moving_sec = sum(int(norm[i]["dt"]) for i in valid_idxs)
    if moving_sec < min_moving_sec or len(valid_idxs) < 120:
        return {
            "decouplingPct": None,
            "efFirstHalf": None,
            "efSecondHalf": None,
            "efOverall": None,
            "status": "insufficient_duration",
            "steadyDurationSec": moving_sec,
            "cadenceDriftPct": None,
            "strideDriftPct": None,
        }

    # Trim warm-up (300s if session >= 30min, else 15% of moving samples)
    trim_n = min(int(len(valid_idxs) * 0.2), 300 if moving_sec >= 1800 else int(len(valid_idxs) * 0.15))
    steady = valid_idxs[trim_n:]
    if len(steady) < 100:
        steady = valid_idxs
    mid = len(steady) // 2
    h1, h2 = steady[:mid], steady[mid:]

    def _half_stats(idxs: list[int]) -> tuple[float, float, float | None, float | None]:
        vs = [
            gap_series[i] if (gap_series is not None and i < len(gap_series) and gap_series[i] > 0.0) else float(norm[i]["spd"] or 0.0)
            for i in idxs
        ]
        hrs = [float(norm[i]["hr"]) for i in idxs]
        mean_v = sum(vs) / len(vs)
        mean_hr = sum(hrs) / len(hrs)
        ef = (mean_v * 60.0) / max(1.0, mean_hr)  # meters per heartbeat!
        cads = [float(norm[i]["cad"]) for i in idxs if norm[i]["cad"] is not None and norm[i]["cad"] >= 80.0]
        strides = [
            (float(norm[i]["spd"]) * 60.0) / float(norm[i]["cad"])
            for i in idxs
            if norm[i]["cad"] is not None and norm[i]["cad"] >= 80.0 and (norm[i]["spd"] or 0.0) >= 1.2
        ]
        c_mean = (sum(cads) / len(cads)) if len(cads) >= 20 else None
        s_mean = (sum(strides) / len(strides)) if len(strides) >= 20 else None
        return ef, mean_hr, c_mean, s_mean

    ef1, _, c1, s1 = _half_stats(h1)
    ef2, _, c2, s2 = _half_stats(h2)
    ef_all, _, _, _ = _half_stats(steady)
    decoupling = ((ef1 - ef2) / ef1) * 100.0 if ef1 > 1e-6 else 0.0

    if decoupling < 5.0:
        status = "aerobic_coupled"
    elif decoupling <= 10.0:
        status = "mild_drift"
    else:
        status = "decoupled"

    cad_drift = round(((c2 - c1) / c1) * 100.0, 2) if (c1 and c2 and c1 > 0) else None
    str_drift = round(((s2 - s1) / s1) * 100.0, 2) if (s1 and s2 and s1 > 0) else None

    return {
        "decouplingPct": round(decoupling, 2),
        "efFirstHalf": round(ef1, 3),
        "efSecondHalf": round(ef2, 3),
        "efOverall": round(ef_all, 3),
        "status": status,
        "steadyDurationSec": sum(int(norm[i]["dt"]) for i in steady),
        "cadenceDriftPct": cad_drift,
        "strideDriftPct": str_drift,
    }


# ---------------------------------------------------------------------------
# 3. VO2max (Uth Anchor + ACSM/Swain Submaximal) & Jack Daniels VDOT
# ---------------------------------------------------------------------------


def estimate_vo2max_uth(rhr_bpm: float, hr_max_bpm: float) -> float | None:
    """Uth et al. (2004, Eur J Appl Physiol) non-exercise resting VO2max anchor: 15.3 * HRmax / RHR."""
    if rhr_bpm < 32.0 or rhr_bpm > 110.0 or hr_max_bpm < 120.0 or hr_max_bpm <= rhr_bpm + 40.0:
        return None
    val = 15.3 * (float(hr_max_bpm) / float(rhr_bpm))
    return round(max(20.0, min(88.0, val)), 1)


def estimate_vo2max_submax_running(
    norm: Sequence[dict[str, Any]],
    *,
    rhr_bpm: float,
    hr_max_bpm: float,
    window_sec: int = 240,
) -> dict[str, Any]:
    """Submaximal outdoor running VO2max using ACSM running metabolic cost + Swain (1998) %HRR ≈ %VO2R.

    Quality gates:
    - Running speed >= 2.22 m/s (8.0 km/h, ACSM running model lower bound)
    - Moderate grade |grade| <= 0.08
    - Steady cardiovascular zone %HRR in [0.60, 0.90] with low HR CV (<= 5%)
    - Rolling 4-minute contiguous steady windows; median across valid windows.
    """
    hr_span = max(35.0, float(hr_max_bpm) - float(rhr_bpm))
    estimates: list[float] = []
    n = len(norm)
    if n < 120:
        return {"vo2max": None, "validWindows": 0, "gateReason": "insufficient_samples"}

    # Step every 30s across contiguous segments
    step = 30
    for start_i in range(0, n, step):
        seg_id = norm[start_i]["seg"]
        t0 = norm[start_i]["ts"]
        end_i = start_i
        while end_i < n and norm[end_i]["seg"] == seg_id and (norm[end_i]["ts"] - t0) < window_sec:
            end_i += 1
        if end_i - start_i < int(window_sec * 0.75):
            continue
        if (norm[end_i - 1]["ts"] - t0) < int(window_sec * 0.85):
            continue
        win = norm[start_i:end_i]
        vs = [float(r["spd"]) for r in win if r["spd"] is not None and not r["stat"]]
        hrs = [float(r["hr"]) for r in win if r["hr"] is not None]
        grades = [float(r["grade"] or 0.0) for r in win]
        if len(vs) < len(win) * 0.85 or len(hrs) < len(win) * 0.85:
            continue
        mean_v = sum(vs) / len(vs)
        if mean_v < 2.22 or mean_v > 6.5:
            continue
        mean_g = sum(grades) / len(grades)
        if abs(mean_g) > 0.08:
            continue
        mean_hr = sum(hrs) / len(hrs)
        hr_sd = statistics.pstdev(hrs) if len(hrs) > 1 else 0.0
        if mean_hr <= 0 or (hr_sd / mean_hr) > 0.055:
            continue
        hrr = (mean_hr - rhr_bpm) / hr_span
        if not (0.60 <= hrr <= 0.90):
            continue

        # ACSM running equation: VO2 = 3.5 + 0.2 * v(m/min) + 0.9 * v(m/min) * grade
        v_m_per_min = mean_v * 60.0
        vo2_sub = 3.5 + 0.2 * v_m_per_min + 0.9 * v_m_per_min * max(-0.05, mean_g)
        if vo2_sub <= 15.0:
            continue
        # Swain (1998): %VO2R ≈ %HRR  =>  VO2max = 3.5 + (VO2 - 3.5) / %HRR
        vo2max_est = 3.5 + (vo2_sub - 3.5) / hrr
        if 25.0 <= vo2max_est <= 85.0:
            estimates.append(vo2max_est)

    if not estimates:
        return {"vo2max": None, "validWindows": 0, "gateReason": "no_steady_running_window_in_60_90_hrr"}

    med = round(float(statistics.median(estimates)), 1)
    return {
        "vo2max": med,
        "validWindows": len(estimates),
        "gateReason": "ok",
    }


def compute_daniels_vdot(distance_m: float, duration_sec: float) -> float | None:
    """Jack Daniels & Jimmy Gilbert (1979) VDOT score from a maximal effort (1500m..42195m)."""
    if distance_m < 1200.0 or duration_sec < 210.0:
        return None
    t_min = float(duration_sec) / 60.0
    v_m_min = float(distance_m) / t_min
    if not (100.0 <= v_m_min <= 450.0):
        return None
    vo2 = -4.60 + 0.182258 * v_m_min + 0.000104 * (v_m_min ** 2)
    pct_vo2max = 0.8 + 0.1894393 * math.exp(-0.012778 * t_min) + 0.2989558 * math.exp(-0.1932605 * t_min)
    if pct_vo2max <= 0.1 or vo2 <= 10.0:
        return None
    vdot = vo2 / pct_vo2max
    return round(vdot, 1) if 20.0 <= vdot <= 88.0 else None


def _vdot_velocity_for_vo2(target_vo2: float) -> float:
    """Invert Daniels oxygen cost quadratic (-4.60 + 0.182258*v + 0.000104*v^2 = target_vo2) to m/min."""
    a, b, c = 0.000104, 0.182258, -4.60 - float(target_vo2)
    disc = max(0.0, b * b - 4.0 * a * c)
    return (-b + math.sqrt(disc)) / (2.0 * a)


def predict_race_times_from_vdot(vdot: float) -> dict[str, Any]:
    """Invert Daniels/Gilbert VDOT via bisection for 5K / 10K / Half / Marathon predictions & E/M/T/I paces."""
    vdot_f = max(22.0, min(85.0, float(vdot)))

    def _solve_time_sec(dist_m: float) -> int:
        lo_t = dist_m / 420.0  # minutes (world-record floor)
        hi_t = dist_m / 80.0   # minutes (slow jog ceiling)
        for _ in range(40):
            mid_t = 0.5 * (lo_t + hi_t)
            val = compute_daniels_vdot(dist_m, mid_t * 60.0) or 0.0
            if val > vdot_f:
                lo_t = mid_t
            else:
                hi_t = mid_t
        return int(round(0.5 * (lo_t + hi_t) * 60.0))

    def _pace_for_pct(pct: float) -> int:
        v_m_min = _vdot_velocity_for_vo2(vdot_f * pct)
        return int(round((1000.0 / max(60.0, v_m_min)) * 60.0))

    return {
        "vdot": round(vdot_f, 1),
        "predictedSec": {
            "5k": _solve_time_sec(5000.0),
            "10k": _solve_time_sec(10000.0),
            "halfMarathon": _solve_time_sec(21097.5),
            "marathon": _solve_time_sec(42195.0),
        },
        "trainingPacesSecKm": {
            "easy": [_pace_for_pct(0.74), _pace_for_pct(0.65)],
            "marathon": _pace_for_pct(0.81),
            "threshold": _pace_for_pct(0.88),
            "interval": _pace_for_pct(0.98),
        },
    }


# ---------------------------------------------------------------------------
# 4. Mean-Maximal Speed Profile (MMP) & 2-Parameter Critical Speed (CS / D')
# ---------------------------------------------------------------------------


MMP_DURATIONS_SEC = (10, 30, 60, 180, 300, 600, 1200, 1800, 3600)


def compute_mean_maximal_speed_curve(
    norm: Sequence[dict[str, Any]],
    *,
    durations_sec: Sequence[int] = MMP_DURATIONS_SEC,
) -> dict[str, Any]:
    """Compute best sustained speed (m/s) across standard durations within contiguous segments."""
    best_by_dur: dict[int, float] = {}
    # Group into contiguous non-pause segments
    n = len(norm)
    s_i = 0
    while s_i < n:
        e_i = s_i
        seg_id = norm[s_i]["seg"]
        while e_i + 1 < n and norm[e_i + 1]["seg"] == seg_id:
            e_i += 1
        seg = norm[s_i : e_i + 1]
        s_i = e_i + 1
        if len(seg) < 10:
            continue
        # Prefix sums of time and distance
        m = len(seg)
        pref_t = [0.0] * (m + 1)
        pref_d = [0.0] * (m + 1)
        for k in range(m):
            dt = float(seg[k]["dt"])
            v = float(seg[k]["spd"] or 0.0) if not seg[k]["stat"] else 0.0
            pref_t[k + 1] = pref_t[k] + dt
            pref_d[k + 1] = pref_d[k] + v * dt
        total_seg_t = pref_t[m]
        for dur in durations_sec:
            if total_seg_t < dur:
                continue
            hi = 0
            best_v = best_by_dur.get(dur, 0.0)
            for lo in range(m):
                while hi < m and (pref_t[hi] - pref_t[lo]) < dur:
                    hi += 1
                span_t = pref_t[hi] - pref_t[lo]
                if span_t >= dur:
                    v_avg = (pref_d[hi] - pref_d[lo]) / span_t
                    if v_avg > best_v:
                        best_v = v_avg
            if best_v > 0.2:
                best_by_dur[dur] = best_v

    curve = [
        {
            "durationSec": d,
            "speedMps": round(v, 3),
            "speedKmh": round(v * 3.6, 2),
            "distanceM": round(v * d, 1),
            "paceSecKm": round(1000.0 / v, 1) if v >= 0.5 else None,
        }
        for d, v in sorted(best_by_dur.items())
    ]
    return {"curve": curve, "bestBySec": {str(d): round(v, 3) for d, v in sorted(best_by_dur.items())}}


def fit_critical_speed(best_by_dur_sec: dict[int, float]) -> dict[str, Any] | None:
    """Fit 2-parameter linear distance-time Critical Speed model: d(t) = CS * t + D'.

    Uses maximal endurance efforts in [180s, 1800s] (3..30 min) per Jones & Vanhatalo (2017).
    """
    pts = [(float(t), float(v) * float(t)) for t, v in sorted(best_by_dur_sec.items()) if 180 <= t <= 1800 and v >= 1.5]
    if len(pts) < 3:
        return None
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    mx = sum(xs) / len(xs)
    my = sum(ys) / len(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx <= 1e-6:
        return None
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True))
    cs = sxy / sxx
    d_prime = my - cs * mx
    if cs < 1.2 or cs > 7.5 or d_prime < 0.0 or d_prime > 800.0:
        return None
    ss_tot = sum((y - my) ** 2 for y in ys)
    ss_res = sum((y - (cs * x + d_prime)) ** 2 for x, y in zip(xs, ys, strict=True))
    r2 = 1.0 - (ss_res / ss_tot) if ss_tot > 1e-6 else 1.0
    return {
        "csMps": round(cs, 3),
        "csKmh": round(cs * 3.6, 2),
        "csPaceSecKm": round(1000.0 / cs, 1),
        "dPrimeM": round(d_prime, 1),
        "r2": round(max(0.0, min(1.0, r2)), 4),
        "pointCount": len(pts),
    }


# ---------------------------------------------------------------------------
# 5. Universal Metabolic Power (Di Prampero/Osgnach) & Cycling Mechanical Power (Martin 1998)
# ---------------------------------------------------------------------------


def compute_metabolic_power_profile(
    norm: Sequence[dict[str, Any]],
    *,
    terrain_factor: float = 1.0,
    high_power_wkg_thresh: float = 20.0,
) -> dict[str, Any]:
    """Di Prampero (2005) / Osgnach (2010) instantaneous metabolic power (W/kg & kJ/kg) across all running/field sports."""
    total_energy_j_kg = 0.0
    moving_t = 0.0
    peak_p = 0.0
    high_p_sec = 0.0
    high_p_dist = 0.0
    for r in norm:
        v = float(r["spd"] or 0.0)
        if v < 0.4 or r["stat"]:
            continue
        dt = float(r["dt"])
        acc = float(r["accel"] or 0.0)
        grade = float(r["grade"] or 0.0)
        es = max(-0.45, min(0.45, (acc / GRAVITY_MPS2) + grade))
        em = math.sqrt(1.0 + es * es)
        cost = minetti_energy_cost(es, mode="running")
        p_wkg = max(0.0, cost * em * v * float(terrain_factor))
        total_energy_j_kg += p_wkg * dt
        moving_t += dt
        if p_wkg > peak_p:
            peak_p = p_wkg
        if p_wkg >= high_power_wkg_thresh:
            high_p_sec += dt
            high_p_dist += v * dt

    return {
        "avgPowerWkg": round(total_energy_j_kg / moving_t, 2) if moving_t > 10.0 else 0.0,
        "peakPowerWkg": round(peak_p, 2),
        "totalEnergyKjKg": round(total_energy_j_kg / 1000.0, 2),
        "highPowerSec": int(round(high_p_sec)),
        "highPowerDistM": round(high_p_dist, 1),
    }


def estimate_cycling_power(
    norm: Sequence[dict[str, Any]],
    *,
    rider_mass_kg: float = 72.0,
    bike_mass_kg: float = 9.5,
    cda_m2: float = 0.36,
    crr: float = 0.0045,
    air_density_kg_m3: float = 1.225,
    drivetrain_eff: float = 0.975,
) -> dict[str, Any]:
    """Martin et al. (1998, J Appl Biomech) road cycling mechanical power model + Coggan 30s Normalized Power (NP)."""
    total_mass = max(45.0, float(rider_mass_kg) + float(bike_mass_kg))
    eff = max(0.85, min(0.995, float(drivetrain_eff)))
    powers: list[float] = []
    moving_t = 0.0
    total_j = 0.0
    peak_p = 0.0

    for r in norm:
        v = float(r["spd"] or 0.0)
        if v < 0.8 or r["stat"]:
            powers.append(0.0)
            continue
        g = float(r["grade"] or 0.0)
        acc = float(r["accel"] or 0.0)
        p_aero = 0.5 * air_density_kg_m3 * cda_m2 * (v ** 3)
        p_roll = crr * total_mass * GRAVITY_MPS2 * v
        p_grav = total_mass * GRAVITY_MPS2 * g * v
        p_acc = total_mass * acc * v
        p_mech = max(0.0, min(1800.0, (p_aero + p_roll + p_grav + p_acc) / eff))
        powers.append(p_mech)
        dt = float(r["dt"])
        total_j += p_mech * dt
        moving_t += dt
        if p_mech > peak_p:
            peak_p = p_mech

    # Coggan 30s rolling average^4 -> Normalized Power (NP)
    n = len(norm)
    roll4: list[float] = []
    for i in range(n):
        if powers[i] <= 0.0:
            continue
        t_cur = norm[i]["ts"]
        seg_i = norm[i]["seg"]
        lo = i
        while lo > 0 and norm[lo - 1]["seg"] == seg_i and (t_cur - norm[lo - 1]["ts"]) <= 29:
            lo -= 1
        win = powers[lo : i + 1]
        if len(win) >= 15:
            roll4.append((sum(win) / len(win)) ** 4)

    avg_p = (total_j / moving_t) if moving_t > 10.0 else 0.0
    np_w = (sum(roll4) / len(roll4)) ** 0.25 if roll4 else avg_p
    vi = (np_w / avg_p) if avg_p > 10.0 else 1.0
    return {
        "avgPowerW": round(avg_p, 1),
        "normalizedPowerW": round(np_w, 1),
        "peakPowerW": round(peak_p, 1),
        "avgPowerWkg": round(avg_p / max(40.0, rider_mass_kg), 2),
        "variabilityIndex": round(vi, 3),
        "totalWorkKj": round(total_j / 1000.0, 1),
    }


# ---------------------------------------------------------------------------
# 6. hrTSS, Coggan PMC (CTL/ATL/TSB), Foster Monotony/Strain & Seiler TID/PI
# ---------------------------------------------------------------------------


def compute_hr_tss(
    *,
    banister_trimp: float | None = None,
    duration_sec: float = 0.0,
    avg_hr: float | None = None,
    rhr_bpm: float = 58.0,
    hr_max_bpm: float = 190.0,
    sex: str = "male",
) -> float:
    """Normalize Banister TRIMP to Coggan hrTSS scale (1 hour @ LTHR ~0.85 HRR = 100 hrTSS)."""
    k = 1.67 if str(sex).lower().startswith("f") else 1.92
    # 60 minutes at lactate threshold HRR ≈ 0.85
    trimp_1h_lthr = 60.0 * 0.85 * 0.64 * math.exp(k * 0.85)
    if banister_trimp is not None and banister_trimp > 0.0:
        return round((float(banister_trimp) / trimp_1h_lthr) * 100.0, 1)
    if duration_sec <= 0.0 or avg_hr is None:
        return 0.0
    hr_span = max(30.0, float(hr_max_bpm) - float(rhr_bpm))
    hrr = max(0.0, min(1.0, (float(avg_hr) - float(rhr_bpm)) / hr_span))
    trimp = (float(duration_sec) / 60.0) * hrr * 0.64 * math.exp(k * hrr)
    return round((trimp / trimp_1h_lthr) * 100.0, 1)


def compute_pmc_and_foster(
    daily_tss_by_date: dict[str, float],
    *,
    as_of_date: str | None = None,
    ctl_tau_days: float = 42.0,
    atl_tau_days: float = 7.0,
    history_days: int = 90,
) -> dict[str, Any]:
    """Banister/Coggan Performance Management Chart (CTL/ATL/TSB/Ramp) + Foster (1998) Monotony & Strain."""
    if not daily_tss_by_date:
        return {
            "ctl": 0.0,
            "atl": 0.0,
            "tsb": 0.0,
            "ctlRamp7d": 0.0,
            "peakCtlAllTime": 0.0,
            "peakCtlDate": None,
            "formStatus": "no_data",
            "monotony7d": 0.0,
            "strain7d": 0.0,
            "weeklyLoad7d": 0.0,
            "monotonyRisk": "normal",
            "history": [],
        }

    parsed_dates = sorted(date.fromisoformat(d) for d in daily_tss_by_date.keys())
    end_d = date.fromisoformat(as_of_date) if as_of_date else max(parsed_dates[-1], date.today())
    start_d = min(parsed_dates[0], end_d - timedelta(days=max(history_days, 42)))

    ctl = 0.0
    atl = 0.0
    peak_ctl = 0.0
    peak_ctl_date: str | None = None
    series: list[dict[str, Any]] = []
    cur = start_d
    last_7_loads: list[float] = []
    ctl_7d_ago = 0.0
    target_7d_ago = end_d - timedelta(days=7)

    while cur <= end_d:
        ds = cur.isoformat()
        load = max(0.0, float(daily_tss_by_date.get(ds, 0.0)))
        # Standard Coggan PMC convention: today's TSB reflects form entering today (CTL_prev - ATL_prev)
        tsb = ctl - atl
        ctl = ctl + (load - ctl) / ctl_tau_days
        atl = atl + (load - atl) / atl_tau_days
        if ctl > peak_ctl:
            peak_ctl = ctl
            peak_ctl_date = ds
        if cur == target_7d_ago:
            ctl_7d_ago = ctl
        if (end_d - cur).days < 7:
            last_7_loads.append(load)
        if (end_d - cur).days < history_days:
            series.append(
                {
                    "date": ds,
                    "tss": round(load, 1),
                    "ctl": round(ctl, 1),
                    "atl": round(atl, 1),
                    "tsb": round(tsb, 1),
                }
            )
        cur += timedelta(days=1)

    latest_tsb = series[-1]["tsb"] if series else round(ctl - atl, 1)
    ramp_7d = round(ctl - ctl_7d_ago, 1)

    if ctl < 5.0 and atl < 5.0:
        form_status = "detrained_or_baseline"
    elif latest_tsb < -25.0:
        form_status = "high_risk_overload"
    elif latest_tsb < -10.0:
        form_status = "optimal_build"
    elif latest_tsb <= 5.0:
        form_status = "grey_transition"
    elif latest_tsb <= 25.0:
        form_status = "fresh_race_ready"
    else:
        form_status = "transition_detraining"

    # Foster (1998): Monotony = mean(7d) / sd(7d); Strain = sum(7d) * Monotony
    while len(last_7_loads) < 7:
        last_7_loads.insert(0, 0.0)
    weekly_sum = sum(last_7_loads)
    weekly_mean = weekly_sum / 7.0
    weekly_sd = statistics.stdev(last_7_loads) if len(last_7_loads) > 1 else 0.0
    if weekly_sum <= 1e-6:
        monotony = 0.0
    elif weekly_sd < 1e-3:
        # Identical non-zero daily load every single day -> extreme monotony capped at 10.0
        monotony = 10.0
    else:
        monotony = min(10.0, weekly_mean / weekly_sd)
    strain = weekly_sum * monotony
    monotony_risk = "high_overtraining_risk" if monotony >= 2.0 else ("moderate" if monotony >= 1.5 else "normal")

    return {
        "ctl": round(ctl, 1),
        "atl": round(atl, 1),
        "tsb": round(latest_tsb, 1),
        "ctlRamp7d": ramp_7d,
        "peakCtlAllTime": round(peak_ctl, 1),
        "peakCtlDate": peak_ctl_date,
        "formStatus": form_status,
        "monotony7d": round(monotony, 2),
        "strain7d": round(strain, 1),
        "weeklyLoad7d": round(weekly_sum, 1),
        "monotonyRisk": monotony_risk,
        "history": series,
    }


def compute_seiler_tid(z1_sec: float, z2_sec: float, z3_sec: float) -> dict[str, Any]:
    """Seiler 3-Zone Training Intensity Distribution (TID) & Treff et al. (2019/2024) Polarization Index (PI).

    Mapping from 5-zone HR:
      - Seiler Z1 (< LT1, easy aerobic): HR Z1 + Z2 (< 70% HRmax)
      - Seiler Z2 (LT1..LT2, tempo/threshold): HR Z3 (70..80% HRmax)
      - Seiler Z3 (> LT2, VO2max/intervals): HR Z4 + Z5 (>= 80% HRmax)

    Treff (2019) PI = log10((z1 / z2) * z3 * 100); PI > 2.00 indicates Polarized (POL).
    """
    a = max(0.0, float(z1_sec))
    b = max(0.0, float(z2_sec))
    c = max(0.0, float(z3_sec))
    tot = a + b + c
    if tot <= 0.0:
        return {
            "totalSec": 0,
            "z1Pct": 0.0,
            "z2Pct": 0.0,
            "z3Pct": 0.0,
            "polarizationIndex": None,
            "classification": "no_data",
            "z2Clamped": False,
        }
    z1, z2, z3 = a / tot, b / tot, c / tot
    z2_clamped = False
    if z1 <= 1e-6 or z3 <= 1e-6:
        pi = 0.0
    elif z2 <= 1e-6:
        # Treff (2024) zero-Z2 safeguard: substitute 0.01 when Z1 > 0 and Z3 > 0
        z2_clamped = True
        pi = math.log10((z1 / 0.01) * z3 * 100.0)
    else:
        pi = math.log10((z1 / z2) * z3 * 100.0)

    if z3 <= 0.01 and z2 <= 0.05:
        cls = "low_intensity_base"
    elif z1 <= 0.05 and z3 >= 0.50:
        cls = "high_intensity"
    elif pi > 2.0 and z1 > z3 and z1 > z2:
        cls = "polarized"
    elif z1 >= z2 >= z3:
        cls = "pyramidal"
    elif z2 > z1 or z2 > z3:
        cls = "threshold"
    else:
        cls = "mixed"

    return {
        "totalSec": int(round(tot)),
        "z1Pct": round(z1 * 100.0, 1),
        "z2Pct": round(z2 * 100.0, 1),
        "z3Pct": round(z3 * 100.0, 1),
        "polarizationIndex": round(pi, 2),
        "classification": cls,
        "z2Clamped": z2_clamped,
    }


# ---------------------------------------------------------------------------
# 7. Unified Single-Workout Pro Analysis & Longitudinal Athlete Profile
# ---------------------------------------------------------------------------


def analyze_pro_workout(
    samples: Sequence[dict[str, Any]],
    *,
    exercise_type: str = "running",
    rhr_bpm: float = 58.0,
    hr_max_bpm: float = 190.0,
    body_mass_kg: float = 72.0,
    sex: str = "male",
) -> dict[str, Any]:
    """Comprehensive cross-sport single-session analysis (running, trail, hiking, cycling, strength, team sports)."""
    ex_l = str(exercise_type or "running").strip().lower()
    base = analyze_workout_telemetry(
        list(samples),
        exercise_type=ex_l,
        rhr_bpm=rhr_bpm,
        hr_max_bpm=hr_max_bpm,
        sex=sex,
    )
    norm = _normalize_samples(samples)
    if not norm:
        return {
            "exerciseType": ex_l,
            "base": base,
            "hrTss": 0.0,
            "seilerTid": compute_seiler_tid(0, 0, 0),
        }

    is_walk_hike = ex_l in ("walking", "walk", "hiking")
    is_cycling = ex_l in ("biking", "cycling", "biking_stationary", "indoor_cycling")
    is_running_like = ex_l in ("running", "run", "treadmill", "running_treadmill", "soccer", "football")
    minetti_mode = "walking" if is_walk_hike else "running"

    gap_info = compute_gap_and_elevation(norm, mode=minetti_mode)
    gap_series = gap_info.pop("_gapSeries", None)
    decoupling = compute_aerobic_decoupling(norm, gap_series if not is_cycling else None)
    mmp = compute_mean_maximal_speed_curve(norm)
    mmp_map = {int(k): float(v) for k, v in mmp["bestBySec"].items()}
    cs_fit = fit_critical_speed(mmp_map) if (is_running_like or is_cycling) else None

    # Best-effort VDOT from >= 12m running MMP effort
    vdot_est: float | None = None
    if is_running_like:
        for dur_s in (3600, 1800, 1200, 600):
            if dur_s in mmp_map:
                cand = compute_daniels_vdot(mmp_map[dur_s] * dur_s, dur_s)
                if cand is not None and (vdot_est is None or cand > vdot_est):
                    vdot_est = cand

    vo2_sub = (
        estimate_vo2max_submax_running(norm, rhr_bpm=rhr_bpm, hr_max_bpm=hr_max_bpm)
        if is_running_like
        else {"vo2max": None, "validWindows": 0, "gateReason": "non_running_sport"}
    )
    met_power = (
        compute_metabolic_power_profile(
            norm,
            terrain_factor=1.29 if ex_l in ("soccer", "football") else 1.0,
        )
        if not is_cycling
        else None
    )
    cyc_power = estimate_cycling_power(norm, rider_mass_kg=body_mass_kg) if is_cycling else None

    hr_tss = compute_hr_tss(
        banister_trimp=base.get("banisterTrimp"),
        duration_sec=base.get("durationSec") or 0,
        rhr_bpm=rhr_bpm,
        hr_max_bpm=hr_max_bpm,
        sex=sex,
    )
    hz = base.get("hrZonesSec") or {}
    tid = compute_seiler_tid(
        z1_sec=(hz.get("Z1") or 0) + (hz.get("Z2") or 0),
        z2_sec=(hz.get("Z3") or 0),
        z3_sec=(hz.get("Z4") or 0) + (hz.get("Z5") or 0),
    )

    return {
        "exerciseType": ex_l,
        "durationSec": base.get("durationSec", 0),
        "totalDistanceM": base.get("totalDistanceM", 0.0),
        "banisterTrimp": base.get("banisterTrimp", 0.0),
        "edwardsTrimp": base.get("edwardsTrimp", 0.0),
        "hrTss": hr_tss,
        "peakEpocMlKg": base.get("peakEpocMlKg", 0.0),
        "hrr60": base.get("hrr60"),
        "hrr120": base.get("hrr120"),
        "hrrGateReason": base.get("hrrGateReason"),
        "hrZonesSec": hz,
        "seilerTid": tid,
        "gap": gap_info,
        "aerobicDecoupling": decoupling,
        "vo2maxSubmax": vo2_sub,
        "vdotBestEffort": vdot_est,
        "criticalSpeed": cs_fit,
        "metabolicPower": met_power,
        "cyclingPower": cyc_power,
        "mmpCurve": mmp["curve"],
    }


def compute_athlete_performance_profile(
    store: Any,
    device_id: str,
    *,
    tz: ZoneInfo = _DEFAULT_TZ,
    hr_max_fallback: int = 190,
    body_mass_kg: float = 72.0,
    sex: str = "male",
    history_days: int = 90,
    as_of_date: str | None = None,
) -> dict[str, Any]:
    """Build longitudinal Pro Sports Performance Profile across ALL unified historical + live workouts."""
    today_d = date.fromisoformat(as_of_date) if as_of_date else datetime.now(timezone.utc).astimezone(tz).date()

    # 1. Resolve physiological anchors (14d live RHR median + 8-year max observed HR + latest weight)
    with store.connect() as conn:
        rhr_rows = conn.execute(
            """
            SELECT hr_resting FROM daily_summaries
            WHERE device_id = ? AND hr_resting BETWEEN 35 AND 100
            ORDER BY day_date DESC LIMIT 14
            """,
            (device_id,),
        ).fetchall()
        rhr_bpm = float(statistics.median([int(r["hr_resting"]) for r in rhr_rows])) if rhr_rows else 58.0

        mx_row = conn.execute(
            """
            SELECT MAX(hr_max) AS m1 FROM (
                SELECT hr_max FROM daily_summaries WHERE device_id = ? AND hr_max BETWEEN 140 AND 220
                UNION ALL
                SELECT hr_max FROM sport_workouts WHERE device_id = ? AND hr_max BETWEEN 140 AND 220
            )
            """,
            (device_id, device_id),
        ).fetchone()
        hr_max_bpm = float(max(int(mx_row["m1"] or 0), int(hr_max_fallback))) if mx_row else float(hr_max_fallback)

        w_row = conn.execute(
            """
            SELECT value FROM body_metrics
            WHERE device_id = ? AND metric IN ('weight_kg', 'weight') AND value BETWEEN 35 AND 180
            ORDER BY day_date DESC LIMIT 1
            """,
            (device_id,),
        ).fetchone()
        mass_kg = float(w_row["value"]) if (w_row and w_row["value"]) else float(body_mass_kg)

        workouts = conn.execute(
            """
            SELECT start_ts_ms, end_ts_ms, duration_sec, exercise_type, title,
                   distance_m, calories, hr_avg, hr_max, speed_max_kmh, source
            FROM sport_workouts
            WHERE device_id = ? AND duration_sec >= 60
              AND COALESCE(exercise_type, '') != 'deep_focus'
            ORDER BY start_ts_ms ASC
            """,
            (device_id,),
        ).fetchall()

    # 2. Aggregate daily hrTSS across entire unified history for true CTL/ATL/TSB + sport breakdown
    daily_tss: dict[str, float] = {}
    sport_mix_90d: dict[str, dict[str, Any]] = {}
    z1_90d = z2_90d = z3_90d = 0.0
    z1_28d = z2_28d = z3_28d = 0.0
    cutoff_90 = today_d - timedelta(days=90)
    cutoff_28 = today_d - timedelta(days=28)

    # Track recent detailed workouts with 1 Hz samples for VO2max / Pa:Hr / VDOT / CS
    recent_sample_workouts: list[dict[str, Any]] = []
    best_vdot: float | None = None
    vo2_samples: list[float] = []
    decoupling_samples: list[dict[str, Any]] = []

    for w in workouts:
        st_ms = int(w["start_ts_ms"])
        dur_s = int(w["duration_sec"] or 0)
        ex_type = str(w["exercise_type"] or "exercise_other")
        hr_avg = float(w["hr_avg"]) if w["hr_avg"] is not None else None
        dist_m = float(w["distance_m"]) if w["distance_m"] is not None else 0.0
        local_d = datetime.fromtimestamp(st_ms / 1000.0, tz=timezone.utc).astimezone(tz).date()
        if local_d > today_d:
            continue
        ds = local_d.isoformat()

        # Guard against forgotten-to-stop watch recordings (e.g. 24-33h timer left running)
        eff_dur_s = min(dur_s, 43_200)
        if hr_avg is not None and 50.0 <= hr_avg <= 220.0:
            tss = min(
                450.0,
                compute_hr_tss(duration_sec=eff_dur_s, avg_hr=hr_avg, rhr_bpm=rhr_bpm, hr_max_bpm=hr_max_bpm, sex=sex),
            )
        else:
            # Conservative duration-only fallback (~45 TSS/hour for un-HR-tracked sessions, capped at 250)
            tss = min(250.0, round((eff_dur_s / 3600.0) * 45.0, 1))
        daily_tss[ds] = daily_tss.get(ds, 0.0) + tss

        # Session-level approximate Seiler zone allocation (overridden when 1 Hz samples exist below)
        if local_d >= cutoff_90:
            bucket = sport_mix_90d.setdefault(
                ex_type, {"sessions": 0, "durationMin": 0.0, "distanceKm": 0.0, "tss": 0.0}
            )
            bucket["sessions"] += 1
            bucket["durationMin"] = round(bucket["durationMin"] + dur_s / 60.0, 1)
            bucket["distanceKm"] = round(bucket["distanceKm"] + dist_m / 1000.0, 2)
            bucket["tss"] = round(bucket["tss"] + tss, 1)

            if hr_avg is not None:
                pct = hr_avg / max(100.0, hr_max_bpm)
                if pct < 0.70:
                    z1_90d += dur_s
                    if local_d >= cutoff_28:
                        z1_28d += dur_s
                elif pct < 0.80:
                    z2_90d += dur_s
                    if local_d >= cutoff_28:
                        z2_28d += dur_s
                else:
                    z3_90d += dur_s
                    if local_d >= cutoff_28:
                        z3_28d += dur_s

        # Running summary VDOT candidate (only for substantial outdoor runs >= 3km)
        if ex_type in ("running", "run") and dist_m >= 3000.0 and dur_s >= 600:
            cand_vdot = compute_daniels_vdot(dist_m, dur_s)
            if cand_vdot is not None and (best_vdot is None or cand_vdot > best_vdot):
                best_vdot = cand_vdot

    # 3. Enrich last 12 workouts that have 1 Hz `sport_workout_samples`
    with store.connect() as conn:
        rich_rows = conn.execute(
            """
            SELECT sw.start_ts_ms, sw.exercise_type, sw.title, sw.source, COUNT(s.ts_sec) AS n_pts
            FROM sport_workouts sw
            JOIN sport_workout_samples s
              ON s.device_id = sw.device_id AND s.workout_start_ms = sw.start_ts_ms
            WHERE sw.device_id = ?
              AND COALESCE(sw.exercise_type, '') != 'deep_focus'
            GROUP BY sw.start_ts_ms
            HAVING n_pts >= 120
            ORDER BY sw.start_ts_ms DESC
            LIMIT 12
            """,
            (device_id,),
        ).fetchall()

        for rr in rich_rows:
            ws = int(rr["start_ts_ms"])
            s_rows = conn.execute(
                """
                SELECT ts_sec, heart_rate, steps, cadence_spm, pace_sec_km, dist_dm,
                       alt_m, speed_mps, is_stationary
                FROM sport_workout_samples
                WHERE device_id = ? AND workout_start_ms = ?
                ORDER BY ts_sec ASC
                """,
                (device_id, ws),
            ).fetchall()
            pro = analyze_pro_workout(
                [dict(x) for x in s_rows],
                exercise_type=str(rr["exercise_type"] or "running"),
                rhr_bpm=rhr_bpm,
                hr_max_bpm=hr_max_bpm,
                body_mass_kg=mass_kg,
                sex=sex,
            )
            local_d = datetime.fromtimestamp(ws / 1000.0, tz=timezone.utc).astimezone(tz).date().isoformat()
            if pro.get("vo2maxSubmax", {}).get("vo2max") is not None:
                vo2_samples.append(float(pro["vo2maxSubmax"]["vo2max"]))
            if pro.get("aerobicDecoupling", {}).get("decouplingPct") is not None:
                decoupling_samples.append(
                    {
                        "date": local_d,
                        "title": str(rr["title"] or ""),
                        "decouplingPct": pro["aerobicDecoupling"]["decouplingPct"],
                        "ef": pro["aerobicDecoupling"]["efOverall"],
                    }
                )
            if pro.get("vdotBestEffort") is not None:
                v_c = float(pro["vdotBestEffort"])
                if best_vdot is None or v_c > best_vdot:
                    best_vdot = v_c
            recent_sample_workouts.append(
                {
                    "date": local_d,
                    "startTsMs": ws,
                    "title": str(rr["title"] or ""),
                    "exerciseType": pro["exerciseType"],
                    "source": str(rr["source"] or ""),
                    "hrTss": pro["hrTss"],
                    "gapPaceSecKm": pro["gap"].get("gapPaceSecKm"),
                    "elevationGainM": pro["gap"].get("elevationGainM"),
                    "decouplingPct": pro["aerobicDecoupling"].get("decouplingPct"),
                    "vo2max": pro["vo2maxSubmax"].get("vo2max"),
                    "hrr60": pro.get("hrr60"),
                    "metabolicPowerAvgWkg": (pro.get("metabolicPower") or {}).get("avgPowerWkg"),
                    "cyclingNpW": (pro.get("cyclingPower") or {}).get("normalizedPowerW"),
                }
            )

    pmc = compute_pmc_and_foster(daily_tss, as_of_date=today_d.isoformat(), history_days=history_days)
    vo2_uth = estimate_vo2max_uth(rhr_bpm, hr_max_bpm)
    vo2_dynamic = round(float(statistics.median(vo2_samples)), 1) if vo2_samples else None

    return {
        "ok": True,
        "asOfDate": today_d.isoformat(),
        "anchors": {
            "rhrBpm": round(rhr_bpm, 1),
            "hrMaxBpm": round(hr_max_bpm, 1),
            "bodyMassKg": round(mass_kg, 1),
            "totalUnifiedWorkouts": len(workouts),
        },
        "pmc": pmc,
        "seilerTid28d": compute_seiler_tid(z1_28d, z2_28d, z3_28d),
        "seilerTid90d": compute_seiler_tid(z1_90d, z2_90d, z3_90d),
        "vo2max": {
            "uthRestingAnchor": vo2_uth,
            "submaxRunningMedian": vo2_dynamic,
            "submaxSampleCount": len(vo2_samples),
        },
        "vdot": predict_race_times_from_vdot(best_vdot) if best_vdot is not None else None,
        "sportMix90d": sport_mix_90d,
        "aerobicDecouplingHistory": decoupling_samples[:10],
        "recentProWorkouts": recent_sample_workouts,
    }
