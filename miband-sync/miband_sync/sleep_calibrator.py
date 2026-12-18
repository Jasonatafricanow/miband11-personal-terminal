"""Evidence-based Sleep Boundary Calibration & Physiological Stage Reconstruction.

Addresses two hardware/firmware limitations observed on Mi Band 11 (`4.100.161`):
1. **Truncated onset/wakeup boundaries** (e.g. falling asleep right after a breathing exercise,
   where firmware misses the first 40–60 min and drops total duration below the 180-min staging
   threshold even though `activity_minutes` HR/motion and `hrv_samples` already entered sleep).
2. **Firmware micro-arousal hysteresis (`AWAKE` inflation)** — after a brief wrist buzz or turn,
   firmware often holds `raw_stage=0 (AWAKE)` for 15–33 min despite 0 steps, 0 motion intensity,
   and sleep-level heart rate (`raw_kind=7`).

All calibrations remain strictly transparent (`source='manual_calibrated'` on `sleep_sessions`,
`source='algo_calibrated'` on `sleep_stages`) and strictly derived from persisted raw telemetry
(`activity_minutes`, `hrv_samples`, `mindfulness_sessions`) — never fabricated.
"""

from __future__ import annotations

import json
import math
import statistics
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .raw_store import HealthRawStore, SleepStageRow
from .v6_highfreq import load_v6_highfreq_for_window

STAGE_CODE_DEEP = 2
STAGE_CODE_LIGHT = 3
STAGE_CODE_REM = 4
STAGE_CODE_AWAKE = 5

STAGE_NAMES = {
    STAGE_CODE_DEEP: "DEEP",
    STAGE_CODE_LIGHT: "LIGHT",
    STAGE_CODE_REM: "REM",
    STAGE_CODE_AWAKE: "AWAKE",
}


def _compute_sleep_hr_baseline(
    minutes: list[dict[str, Any]],
    fallback_rhr: int | None = None,
) -> float:
    hrs = [int(m["heart_rate"]) for m in minutes if m.get("heart_rate") and 35 <= int(m["heart_rate"]) <= 130]
    if hrs:
        return float(statistics.median(hrs))
    if fallback_rhr and 35 <= fallback_rhr <= 110:
        return float(fallback_rhr + 4)
    return 62.0


def _last_phone_screen_off_before(data_dir: Path, lo_ms: int, hi_ms: int) -> int | None:
    """Return latest `phone_screen_off` timestamp inside `[lo_ms, hi_ms]` so onset never intrudes into phone use."""
    path = Path(data_dir) / "mobile_timeline.jsonl"
    if not path.is_file():
        return None
    best: int | None = None
    try:
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines()[-500:]:
            if "phone_screen_off" not in line:
                continue
            obj = json.loads(line)
            if str(obj.get("kind") or "") != "phone_screen_off":
                continue
            ts = int(obj.get("tsMs") or 0)
            if lo_ms <= ts <= hi_ms and (best is None or ts > best):
                best = ts
    except Exception:
        return None
    return best


def detect_calibrated_boundaries(
    store: HealthRawStore,
    device_id: str,
    *,
    raw_start_ms: int,
    raw_wake_ms: int,
    max_onset_extend_min: int = 90,
    max_wake_extend_min: int = 60,
    v6_highfreq: dict[str, Any] | None = None,
    phone_screen_off_ms: int | None = None,
) -> dict[str, Any]:
    """Scan persisted minute telemetry (+ optional v6 1Hz motion) before/after raw bounds for missed sleep."""
    lo_ms = raw_start_ms - max_onset_extend_min * 60_000
    hi_ms = raw_wake_ms + max_wake_extend_min * 60_000
    rows, rhr = store.get_activity_window(device_id, lo_ms, hi_ms)
    by_min = {int(r["ts_ms"]) // 60_000: r for r in rows}
    mot1hz = (v6_highfreq or {}).get("motion1hzByMin") or {}

    core_rows = [r for r in rows if raw_start_ms <= int(r["ts_ms"]) <= raw_wake_ms]
    sleep_hr_med = _compute_sleep_hr_baseline(core_rows, rhr)
    # Early-night N1/N2 sleep physiologically runs +5..+7 bpm above deep-sleep median;
    # keep cap bounded below waking desk/settling HR while never crushing it below `sleep_hr_med + 4`
    # when an acute cold/illness elevates nightly HR above a stale healthy daily RHR.
    hr_cap = max(sleep_hr_med + 4.0, min(sleep_hr_med + 7.0, float((rhr or 60) + 12)))

    # Never pull sleep onset inside pre-sleep breathing/mindfulness or active phone screen usage
    mind_rows = store.list_mindfulness_sessions(device_id, since_ms=lo_ms - 3600_000, limit=20)
    earliest_allowed_ms = lo_ms
    recent_breathing_end_ms: int | None = None
    for ms in mind_rows:
        end_m = int(ms.get("end_ts_ms") or 0)
        if lo_ms <= end_m <= raw_start_ms:
            earliest_allowed_ms = max(earliest_allowed_ms, end_m + 60_000)
            if (raw_start_ms - end_m) <= 25 * 60_000:
                if recent_breathing_end_ms is None or end_m > recent_breathing_end_ms:
                    recent_breathing_end_ms = end_m
    if phone_screen_off_ms is not None and lo_ms <= int(phone_screen_off_ms) <= raw_start_ms:
        earliest_allowed_ms = max(earliest_allowed_ms, int(phone_screen_off_ms) + 60_000)

    def _minute_flags(min_idx: int) -> tuple[bool, bool, bool]:
        """Return `(present, is_asleep_like, is_still_zero_motion)` for `min_idx`."""
        r = by_min.get(min_idx)
        if r is None:
            return (False, False, False)
        steps = int(r.get("steps") or 0)
        intensity = int(r.get("raw_intensity") or 0)
        hr = int(r["heart_rate"]) if r.get("heart_rate") else None
        worn = r.get("is_worn")
        m1 = mot1hz.get(min_idx)
        high_1hz_motion = bool(
            m1
            and (
                float(m1.get("activePct") or 0.0) >= 0.25
                or float(m1.get("maxBoutSec") or 0.0) >= 15.0
            )
        )
        is_still = steps == 0 and (worn is None or int(worn) == 1) and intensity <= 1 and not high_1hz_motion
        is_asleep_like = is_still and (hr is None or hr <= hr_cap)
        return (True, is_asleep_like, is_still)

    # Walk backward from raw_start_ms while minutes look unequivocally asleep/still
    best_start_min = raw_start_ms // 60_000
    min_allowed_min = earliest_allowed_ms // 60_000
    m = best_start_min - 1
    bad_streak = 0
    while m >= min_allowed_min:
        r = by_min.get(m)
        if r is None:
            bad_streak += 1
            if bad_streak >= 3:
                break
            m -= 1
            continue
        steps = int(r.get("steps") or 0)
        intensity = int(r.get("raw_intensity") or 0)
        hr = int(r["heart_rate"]) if r.get("heart_rate") else None
        m1 = mot1hz.get(m)
        high_1hz_motion = bool(
            m1
            and (
                float(m1.get("activePct") or 0.0) >= 0.25
                or float(m1.get("maxBoutSec") or 0.0) >= 15.0
            )
        )
        _present, is_asleep_like, _is_still = _minute_flags(m)
        if is_asleep_like:
            best_start_min = m
            bad_streak = 0
        else:
            bad_streak += 1
            if steps > 0 or intensity >= 3 or high_1hz_motion or (hr is not None and hr >= hr_cap + 5) or bad_streak >= 3:
                break
        m -= 1

    # Post-breathing brief micro-arousal bridge: when the user finished a breathing session within
    # <=25 min of firmware start and turned off the phone screen, a brief 1–3 min motionless HR bump
    # (e.g., turning over or coughing while sick) right at firmware onset should not wall off >=4 min
    # of clear sleep-level stillness immediately preceding it.
    if recent_breathing_end_ms is not None and best_start_min > min_allowed_min:
        for bridge_len in (1, 2, 3):
            if best_start_min - bridge_len < min_allowed_min:
                break
            # Every bridged minute must be completely motionless (0 steps, intensity<=1, no 1Hz burst)
            bridge_ok = True
            for b_off in range(1, bridge_len + 1):
                present_b, _asleep_b, still_b = _minute_flags(best_start_min - b_off)
                if not present_b or not still_b:
                    bridge_ok = False
                    break
            if not bridge_ok:
                break
            # Probe contiguous quiet sleep-level minutes immediately before the bridged micro-bump
            probe_m = best_start_min - bridge_len - 1
            quiet_run = 0
            cand_start = best_start_min
            while probe_m >= min_allowed_min:
                present_p, asleep_p, _still_p = _minute_flags(probe_m)
                if present_p and asleep_p:
                    quiet_run += 1
                    cand_start = probe_m
                    probe_m -= 1
                else:
                    break
            if quiet_run >= 4:
                best_start_min = cand_start
                break

    # Walk forward from raw_wake_ms while user stays completely motionless at low HR
    best_wake_min = raw_wake_ms // 60_000
    max_allowed_min = hi_ms // 60_000
    m = best_wake_min + 1
    bad_streak = 0
    while m <= max_allowed_min:
        r = by_min.get(m)
        if r is None:
            break
        steps = int(r.get("steps") or 0)
        intensity = int(r.get("raw_intensity") or 0)
        hr = int(r["heart_rate"]) if r.get("heart_rate") else None
        kind = int(r["raw_kind"]) if r.get("raw_kind") is not None else None
        is_still_asleep = (
            steps == 0
            and intensity == 0
            and (
                (kind in (0, 7, None) and (hr is None or hr <= sleep_hr_med + 9.0))
                or (kind == 1 and (hr is None or hr <= sleep_hr_med + 6.0))
            )
        )
        if is_still_asleep:
            best_wake_min = m
            bad_streak = 0
        else:
            bad_streak += 1
            if steps > 0 or intensity >= 2 or (hr is not None and hr >= sleep_hr_med + 12.0) or bad_streak >= 2:
                break
        m += 1

    return {
        "startTsMs": best_start_min * 60_000,
        "wakeupTsMs": best_wake_min * 60_000,
        "onsetShiftMin": (raw_start_ms // 60_000) - best_start_min,
        "wakeShiftMin": best_wake_min - (raw_wake_ms // 60_000),
        "sleepHrMedian": round(sleep_hr_med, 1),
    }


def _collapse_minute_labels_to_stages(
    device_id: str,
    start_min: int,
    labels: list[int],
    *,
    source: str = "algo_calibrated",
) -> tuple[list[SleepStageRow], dict[str, int]]:
    """Collapse per-minute stage codes into transition rows + minute totals."""
    stages: list[SleepStageRow] = []
    totals = {"deep": 0, "light": 0, "rem": 0, "awake": 0}
    prev_code: int | None = None
    for idx, code in enumerate(labels):
        if code == STAGE_CODE_DEEP:
            totals["deep"] += 1
        elif code == STAGE_CODE_LIGHT:
            totals["light"] += 1
        elif code == STAGE_CODE_REM:
            totals["rem"] += 1
        else:
            totals["awake"] += 1
        if code != prev_code:
            stages.append(
                SleepStageRow(
                    device_id=device_id,
                    ts_ms=(start_min + idx) * 60_000,
                    stage_code=code,
                    stage_name=STAGE_NAMES.get(code, "LIGHT"),
                    source=source,
                )
            )
            prev_code = code
    return stages, totals


def _smooth_stage_labels(labels: list[int], min_run_min: int = 3) -> list[int]:
    """Eliminate isolated 1–2 min physiological jitter spikes while keeping real AWAKE spikes."""
    if len(labels) < min_run_min * 2:
        return list(labels)
    out = list(labels)
    i = 0
    while i < len(out):
        j = i + 1
        while j < len(out) and out[j] == out[i]:
            j += 1
        run_len = j - i
        if run_len < min_run_min and out[i] != STAGE_CODE_AWAKE:
            replacement = out[i - 1] if i > 0 else (out[j] if j < len(out) else STAGE_CODE_LIGHT)
            for k in range(i, j):
                out[k] = replacement
        i = j
    return out


def dehysteresis_firmware_stages(
    device_id: str,
    *,
    start_ts_ms: int,
    wakeup_ts_ms: int,
    firmware_stages: list[dict[str, Any]],
    activity_rows: list[dict[str, Any]],
    rhr: int | None = None,
    source: str = "algo_calibrated",
    v6_highfreq: dict[str, Any] | None = None,
) -> tuple[list[SleepStageRow], dict[str, int]]:
    """Remove Mi Band 11 firmware micro-arousal hysteresis tails from staged sleep.

    When firmware marks a >=6 min `AWAKE` block after a brief buzz/turn, inspects both 1-minute
    HR/steps/intensity AND (when available) 60x higher-res v6 1 Hz wrist motion (`maxBoutSec` &
    `activeSec`): genuine sustained wakefulness (`steps > 0`, `intensity >= 2`, `HR >= med+10`,
    or 1 Hz contiguous motion bout `>= 15s` / `activeSec >= 20s`) stays `AWAKE`, while 3–4s sleep
    twitches and subsequent motionless low-HR hysteresis minutes are restored to `LIGHT`.
    """
    start_min = start_ts_ms // 60_000
    end_min = wakeup_ts_ms // 60_000
    total_mins = max(1, end_min - start_min)
    by_min = {int(r["ts_ms"]) // 60_000: r for r in activity_rows}
    mot1hz_by_min: dict[int, dict[str, float]] = (v6_highfreq or {}).get("motion1hzByMin") or {}
    sleep_hr_med = _compute_sleep_hr_baseline(activity_rows, rhr)

    # Expand existing firmware transitions to per-minute labels
    sorted_fw = sorted(
        (s for s in firmware_stages if start_ts_ms <= int(s["ts_ms"]) < wakeup_ts_ms),
        key=lambda s: int(s["ts_ms"]),
    )
    labels = [STAGE_CODE_LIGHT] * total_mins
    for idx, st in enumerate(sorted_fw):
        seg_s = max(start_min, int(st["ts_ms"]) // 60_000)
        seg_e = (
            min(end_min, int(sorted_fw[idx + 1]["ts_ms"]) // 60_000)
            if idx + 1 < len(sorted_fw)
            else end_min
        )
        code = int(st.get("stage_code") or STAGE_CODE_LIGHT)
        if code not in STAGE_NAMES:
            code = STAGE_CODE_LIGHT
        for m in range(seg_s, seg_e):
            labels[m - start_min] = code

    # Inspect each AWAKE span >= 6 min and prune zero-step low-HR hysteresis tail
    i = 0
    while i < total_mins:
        if labels[i] != STAGE_CODE_AWAKE:
            i += 1
            continue
        j = i + 1
        while j < total_mins and labels[j] == STAGE_CODE_AWAKE:
            j += 1
        span_len = j - i
        if span_len >= 6:
            # Classify every minute in this AWAKE span for genuine wakefulness
            for k in range(i, j):
                r = by_min.get(start_min + k)
                if r is None:
                    labels[k] = STAGE_CODE_LIGHT
                    continue
                steps = int(r.get("steps") or 0)
                intensity = int(r.get("raw_intensity") or 0)
                hr = int(r["heart_rate"]) if r.get("heart_rate") else None
                m1 = mot1hz_by_min.get(start_min + k)
                sustained_1hz_wake = bool(
                    m1
                    and (
                        float(m1.get("maxBoutSec") or 0.0) >= 15.0
                        or float(m1.get("activeSec") or 0.0) >= 20.0
                    )
                )
                # When 1Hz motion is available and shows <=6s brief twitch, don't keep onset as AWAKE
                brief_1hz_twitch_only = bool(
                    m1
                    and float(m1.get("maxBoutSec") or 0.0) <= 6.0
                    and float(m1.get("activeSec") or 0.0) <= 8.0
                )
                is_first_arousal = (
                    (k - i) < 2
                    and not brief_1hz_twitch_only
                    and (intensity >= 1 or (hr is not None and hr >= sleep_hr_med + 5.0))
                )
                is_truly_awake = (
                    steps > 0
                    or intensity >= 2
                    or sustained_1hz_wake
                    or (hr is not None and hr >= sleep_hr_med + 10.0)
                    or is_first_arousal
                )
                if not is_truly_awake:
                    labels[k] = STAGE_CODE_LIGHT
        i = j

    labels = _smooth_stage_labels(labels, min_run_min=3)
    return _collapse_minute_labels_to_stages(device_id, start_min, labels, source=source)


_HMM_STATES = (STAGE_CODE_AWAKE, STAGE_CODE_LIGHT, STAGE_CODE_DEEP, STAGE_CODE_REM)

# Empirically calibrated 1-minute sleep stage transition probabilities derived from
# 220.4 hours (13,226 scored 60s epochs) of PhysioNet Walch (2019) N=31 clinical PSG:
# Row/Col order: [AWAKE, LIGHT, DEEP, REM]
# Preserves strict physiological constraints (DEEP <-> REM ~= 0.0005) while fixing the
# 2-6x over-suppression of * -> AWAKE transitions that previously ate brief awakenings.
_HMM_TRANS_PROB: tuple[tuple[float, float, float, float], ...] = (
    (0.713, 0.256, 0.001, 0.030),    # from AWAKE (PSG: 0.7125, 0.2557, 0.0007, 0.0311)
    (0.037, 0.916, 0.021, 0.026),    # from LIGHT (PSG: 0.0373, 0.9161, 0.0206, 0.0260)
    (0.026, 0.058, 0.9155, 0.0005),  # from DEEP  (PSG: 0.0266, 0.0580, 0.9154, 0.0000)
    (0.028, 0.048, 0.0005, 0.9235),  # from REM   (PSG: 0.0281, 0.0479, 0.0000, 0.9241)
)
_HMM_LOG_TRANS: tuple[tuple[float, float, float, float], ...] = tuple(
    tuple(math.log(p) for p in row) for row in _HMM_TRANS_PROB
)


def viterbi_decode_sleep_stages(
    emissions: list[tuple[float, float, float, float]],
    *,
    elapsed_mins: list[int] | None = None,
    trans_weight: float = 0.50,
) -> list[int]:
    """Global HMM + Viterbi decoder with Borbély Process-S & ultradian (~95m) cycle priors.

    `trans_weight` (default 0.50, calibrated via Walch 2019 31-subject PSG ablation) controls
    transition inertia so single-minute noise is smoothed while brief 2-4m awakenings are not
    over-smoothed away (`tw=1.0` reduced brief-wake recall to 7% in clinical PSG ablation).
    Returns per-minute `STAGE_CODE_*` list (`DEEP=2, LIGHT=3, REM=4, AWAKE=5`).
    """
    n = len(emissions)
    if n == 0:
        return []

    def _time_prior(t_min: int) -> tuple[float, float, float, float]:
        # First 10 min: sleep onset latency favors LIGHT/AWAKE, suppresses DEEP/REM
        if t_min < 10:
            return (0.25, 0.60, -1.20, -2.60)
        # Process S (homeostatic slow-wave sleep decay across night)
        deep_p = 0.55 * math.exp(-float(t_min) / 160.0) - 0.15
        # Ultradian REM suppression during first ~45m, growing smoothly across later ~95m cycles
        if t_min < 45:
            rem_p = -2.20
        elif t_min < 55:
            rem_p = -1.00
        else:
            growth = 0.25 * min(1.0, float(t_min - 50) / 120.0)
            wave = 0.12 * math.sin(2.0 * math.pi * float(t_min - 70) / 95.0)
            rem_p = growth + wave
        return (0.0, 0.10, deep_p, rem_p)

    # Initial state prior: sleep starts in LIGHT or brief AWAKE, not DEEP/REM
    init_log = (math.log(0.15), math.log(0.83), math.log(0.015), math.log(0.005))
    t0 = elapsed_mins[0] if elapsed_mins else 0
    tp0 = _time_prior(t0)
    dp = [init_log[s] + emissions[0][s] + tp0[s] for s in range(4)]
    backptr: list[list[int]] = []

    tw = max(0.0, float(trans_weight))
    for i in range(1, n):
        ti = elapsed_mins[i] if elapsed_mins else i
        tpi = _time_prior(ti)
        em = emissions[i]
        new_dp = [0.0, 0.0, 0.0, 0.0]
        bp_row = [0, 0, 0, 0]
        for cur in range(4):
            best_prev = 0
            best_val = dp[0] + _HMM_LOG_TRANS[0][cur] * tw
            for prev in range(1, 4):
                cand = dp[prev] + _HMM_LOG_TRANS[prev][cur] * tw
                if cand > best_val:
                    best_val = cand
                    best_prev = prev
            new_dp[cur] = best_val + em[cur] + tpi[cur]
            bp_row[cur] = best_prev
        dp = new_dp
        backptr.append(bp_row)

    best_last = max(range(4), key=lambda s: dp[s])
    path = [0] * n
    path[-1] = best_last
    for i in range(n - 2, -1, -1):
        path[i] = backptr[i][path[i + 1]]

    return [_HMM_STATES[s] for s in path]


def compute_cohen_kappa(
    pred: list[int],
    truth: list[int],
    *,
    labels: tuple[int, ...] = (STAGE_CODE_AWAKE, STAGE_CODE_LIGHT, STAGE_CODE_DEEP, STAGE_CODE_REM),
) -> dict[str, Any]:
    """Compute epoch accuracy, Cohen's kappa, per-class F1 & confusion matrix for sleep staging validation."""
    n = min(len(pred), len(truth))
    if n == 0:
        return {"n": 0, "accuracy": 0.0, "kappa": 0.0, "macroF1": 0.0, "perClass": {}, "confusion": {}}
    idx_map = {lab: i for i, lab in enumerate(labels)}
    k = len(labels)
    mat = [[0] * k for _ in range(k)]
    valid = 0
    for p, t in zip(pred[:n], truth[:n]):
        if p in idx_map and t in idx_map:
            mat[idx_map[t]][idx_map[p]] += 1
            valid += 1
    if valid == 0:
        return {"n": 0, "accuracy": 0.0, "kappa": 0.0, "macroF1": 0.0, "perClass": {}, "confusion": {}}

    correct = sum(mat[i][i] for i in range(k))
    po = correct / float(valid)
    row_sums = [sum(mat[i]) for i in range(k)]
    col_sums = [sum(mat[i][j] for i in range(k)) for j in range(k)]
    pe = sum(row_sums[i] * col_sums[i] for i in range(k)) / float(valid * valid)
    kappa = ((po - pe) / (1.0 - pe)) if (1.0 - pe) > 1e-9 else 0.0

    per_class: dict[str, dict[str, float]] = {}
    f1_vals: list[float] = []
    for i, lab in enumerate(labels):
        name = STAGE_NAMES.get(lab, str(lab))
        tp = mat[i][i]
        prec = (tp / float(col_sums[i])) if col_sums[i] > 0 else 0.0
        rec = (tp / float(row_sums[i])) if row_sums[i] > 0 else 0.0
        f1 = (2.0 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0
        per_class[name] = {
            "support": float(row_sums[i]),
            "predicted": float(col_sums[i]),
            "precision": round(prec, 3),
            "recall": round(rec, 3),
            "f1": round(f1, 3),
        }
        if row_sums[i] > 0:
            f1_vals.append(f1)

    confusion = {
        STAGE_NAMES.get(labels[i], str(labels[i])): {
            STAGE_NAMES.get(labels[j], str(labels[j])): mat[i][j] for j in range(k)
        }
        for i in range(k)
    }
    return {
        "n": valid,
        "accuracy": round(po, 4),
        "kappa": round(kappa, 4),
        "macroF1": round(sum(f1_vals) / len(f1_vals), 4) if f1_vals else 0.0,
        "perClass": per_class,
        "confusion": confusion,
    }


def reconstruct_physiological_stages(
    device_id: str,
    *,
    start_ts_ms: int,
    wakeup_ts_ms: int,
    activity_rows: list[dict[str, Any]],
    hrv_rows: list[dict[str, Any]],
    rhr: int | None = None,
    source: str = "algo_calibrated",
    v6_highfreq: dict[str, Any] | None = None,
) -> tuple[list[SleepStageRow], dict[str, int]]:
    """Infer 4-stage sleep architecture (`DEEP / LIGHT / REM / AWAKE`) via HMM + Viterbi decoding.

    Fuses Mi Band 11 v6 beat-to-beat IBI spectral/RSA features (`hfNorm`, `lfHfRatio`,
    `respRegularity`, `ibiHrSd`, `rmssdMs`) + 1 Hz 2-bit wrist motion (`motionPct`) when archived
    `00_08_01_v6.bin` blocks cover the sleep window, gracefully falling back to minute-level
    HR/motion/`raw_kind`/`stress` + 10-min `hrv_samples` otherwise.
    """
    start_min = start_ts_ms // 60_000
    end_min = wakeup_ts_ms // 60_000
    total_mins = max(1, end_min - start_min)
    by_min = {int(r["ts_ms"]) // 60_000: r for r in activity_rows}
    ibi_by_min: dict[int, dict[str, float]] = (v6_highfreq or {}).get("ibiByMin") or {}
    mot1hz_by_min: dict[int, dict[str, float]] = (v6_highfreq or {}).get("motion1hzByMin") or {}

    hrv_pts = [(int(h["ts_ms"]) // 60_000, int(h["hrv_ms"])) for h in hrv_rows if h.get("hrv_ms")]
    hrv_med = float(statistics.median([v for _, v in hrv_pts])) if hrv_pts else 45.0

    # Personal nightly distributions for scale-invariant z-scoring
    valid_hrs: list[float] = []
    for off in range(total_mins):
        m = start_min + off
        ib = ibi_by_min.get(m)
        if ib and 35.0 <= float(ib.get("ibiHr") or 0.0) <= 130.0:
            valid_hrs.append(float(ib["ibiHr"]))
        else:
            r = by_min.get(m)
            if r and r.get("heart_rate") and 35 <= int(r["heart_rate"]) <= 130:
                valid_hrs.append(float(r["heart_rate"]))
    valid_hrs.sort()
    if len(valid_hrs) >= 6:
        hr_med = float(statistics.median(valid_hrs))
        q25 = valid_hrs[int(len(valid_hrs) * 0.25)]
        q75 = valid_hrs[int(len(valid_hrs) * 0.75)]
        hr_scale = max(3.0, (q75 - q25) / 1.35)
    elif valid_hrs:
        hr_med = float(statistics.median(valid_hrs))
        hr_scale = 4.0
    else:
        hr_med = float((rhr or 58) + 4)
        hr_scale = 4.0

    # Nightly baselines for beat-to-beat IBI spectral features when present
    in_ibi = [ibi_by_min[start_min + off] for off in range(total_mins) if (start_min + off) in ibi_by_min]
    hf_med = float(statistics.median(x["hfNorm"] for x in in_ibi)) if in_ibi else 0.50
    lfhf_med = float(statistics.median(x["lfHfRatio"] for x in in_ibi)) if in_ibi else 1.00
    ihr_sd_med = float(statistics.median(x["ibiHrSd"] for x in in_ibi)) if in_ibi else 3.20
    ibi_rmssd_med = float(statistics.median(x["rmssdMs"] for x in in_ibi)) if in_ibi else hrv_med

    def _nearest_hrv(minute_idx: int) -> int | None:
        best_val = None
        best_dist = 15
        for hm, hv in hrv_pts:
            d = abs(hm - minute_idx)
            if d <= best_dist:
                best_dist = d
                best_val = hv
        return best_val

    def _local_hr_sd(minute_idx: int) -> float:
        vals = []
        for dm in range(-2, 3):
            rr = by_min.get(minute_idx + dm)
            if rr and rr.get("heart_rate") and 35 <= int(rr["heart_rate"]) <= 140:
                vals.append(float(rr["heart_rate"]))
        if len(vals) < 2:
            return 0.0
        mu = sum(vals) / float(len(vals))
        return math.sqrt(sum((v - mu) ** 2 for v in vals) / float(len(vals)))

    emissions: list[tuple[float, float, float, float]] = []
    elapsed_list = list(range(total_mins))

    for off in range(total_mins):
        m = start_min + off
        r = by_min.get(m) or {}
        ib = ibi_by_min.get(m)
        m1 = mot1hz_by_min.get(m)

        # Log-likelihood accumulators: [AWAKE, LIGHT, DEEP, REM]
        # LIGHT (N1/N2) is the physiological ~50-60% sleep baseline; DEEP & REM require positive
        # cardiac/autonomic/respiratory evidence to pull the Viterbi path out of LIGHT.
        e_awake = -0.50
        e_light = 0.65
        e_deep = 0.0
        e_rem = 0.0

        steps = int(r.get("steps") or 0)
        inten = int(r.get("raw_intensity") or 0)
        kind = r.get("raw_kind")
        stress = int(r["stress"]) if (r.get("stress") and int(r["stress"]) > 0) else None

        # 1. Motion evidence (prefer 60x higher-res 1Hz v6 motion when available)
        # Stillness separates SLEEP (LIGHT/DEEP/REM) from AWAKE rather than favoring DEEP/REM over LIGHT.
        if m1 is not None:
            mot_pct = float(m1.get("motionPct") or 0.0)
            act_pct = float(m1.get("activePct") or 0.0)
            max_bout = float(m1.get("maxBoutSec") or 0.0)
            if steps > 0 or inten >= 2 or max_bout >= 12.0 or act_pct >= 0.14 or mot_pct >= 0.22:
                e_awake += 3.40
                e_deep -= 2.80
                e_rem -= 2.80
                e_light -= 0.70
            elif mot_pct <= 0.03 and steps == 0 and inten == 0:
                e_awake -= 1.80
                e_light += 0.25
                e_deep += 0.30
                e_rem += 0.25
            else:
                e_awake -= 0.30
                e_light += 0.60
                e_deep -= 0.85
                e_rem -= 0.75
        else:
            if steps > 0 or inten >= 2:
                e_awake += 3.40
                e_deep -= 2.80
                e_rem -= 2.80
                e_light -= 0.70
            elif inten == 1:
                e_awake -= 0.20
                e_light += 0.55
                e_deep -= 0.90
                e_rem -= 0.85
            else:
                e_awake -= 1.60
                e_light += 0.20
                e_deep += 0.20
                e_rem += 0.15

        if kind == 7:
            e_light += 0.15
            e_deep += 0.15
            e_rem += 0.15
            e_awake -= 0.35

        # 2. Cardiac / Autonomic evidence (prefer v6 beat-to-beat IBI spectral + RSA)
        if ib is not None:
            hr = float(ib["ibiHr"])
            hr_z = (hr - hr_med) / hr_scale
            hf_n = float(ib["hfNorm"])
            lf_hf = float(ib["lfHfRatio"])
            resp_reg = float(ib["respRegularity"])
            ihr_sd = float(ib["ibiHrSd"])
            rmssd_b = float(ib["rmssdMs"])

            # Heart rate level relative to night baseline
            if hr_z <= -0.45:
                e_deep += 0.95
                e_rem -= 0.65
            elif hr_z >= 0.45:
                e_rem += 0.95
                e_deep -= 0.85
            else:
                e_light += 0.40
            if hr_z >= 2.20:
                e_awake += 1.20

            # Frequency-domain vagal vs sympathetic balance (LF/HF & HF_norm)
            if hf_n >= max(0.55, hf_med + 0.06):
                e_deep += 0.75
                e_rem -= 0.45
            elif hf_n <= min(0.40, hf_med - 0.06) or lf_hf >= max(1.50, lfhf_med + 0.40):
                e_rem += 0.75
                e_deep -= 0.65

            # RSA-derived respiratory spectral regularity (regular in N3 Deep, irregular in REM)
            if resp_reg >= 0.48:
                e_deep += 0.55
                e_rem -= 0.35
            elif resp_reg <= 0.30:
                e_rem += 0.45
                e_deep -= 0.35

            # Beat-to-beat IHR stability & RMSSD
            if ihr_sd <= ihr_sd_med * 0.82:
                e_deep += 0.40
            elif ihr_sd >= ihr_sd_med * 1.18:
                e_rem += 0.45
                e_deep -= 0.35

            if rmssd_b >= ibi_rmssd_med * 1.10:
                e_deep += 0.30
            elif rmssd_b <= ibi_rmssd_med * 0.82:
                e_rem += 0.30
        else:
            # Graceful fallback: minute HR + local 5-min HR SD + 10-min HRV + stress
            hr_val = float(r["heart_rate"]) if (r.get("heart_rate") and 35 <= int(r["heart_rate"]) <= 140) else None
            loc_sd = _local_hr_sd(m)
            if hr_val is not None:
                hr_z = (hr_val - hr_med) / hr_scale
                if hr_z <= -0.45 and loc_sd <= 3.8:
                    e_deep += 1.25
                    e_rem -= 0.75
                elif hr_z >= 0.45 or (hr_z >= 0.15 and loc_sd >= 2.8):
                    e_rem += 1.25
                    e_deep -= 0.90
                else:
                    e_light += 0.50
                if hr_z >= 2.20:
                    e_awake += 1.20

            near_hrv = _nearest_hrv(m)
            if near_hrv is not None:
                if near_hrv >= hrv_med * 1.05:
                    e_deep += 0.45
                    e_rem -= 0.30
                elif near_hrv <= hrv_med * 0.80:
                    e_rem += 0.45
                    e_deep -= 0.35

        if stress is not None:
            if stress <= 18:
                e_deep += 0.25
            elif stress >= 35:
                e_deep -= 0.25

        emissions.append((e_awake, e_light, e_deep, e_rem))

    labels = viterbi_decode_sleep_stages(emissions, elapsed_mins=elapsed_list)
    return _collapse_minute_labels_to_stages(device_id, start_min, labels, source=source)


def find_sleep_start_for_date(
    store: HealthRawStore,
    device_id: str,
    wake_date: str,
) -> int:
    """Return the longest sleep session's `start_ts_ms` on `wake_date` (YYYY-MM-DD)."""
    sessions = store.query_sleep_sessions(since=wake_date, limit=30, device_id=device_id)
    day_rows = [s for s in sessions if str(s.get("wake_date") or "") == wake_date]
    if not day_rows:
        raise ValueError(f"No sleep session found for wake_date={wake_date}")
    best = max(
        day_rows,
        key=lambda s: int(s.get("total_min") or 0)
        or max(0, int((s.get("wakeup_ts_ms") or 0) - int(s["start_ts_ms"])) // 60_000),
    )
    return int(best["start_ts_ms"])


def apply_sleep_calibration(
    store: HealthRawStore,
    device_id: str,
    *,
    tz: ZoneInfo,
    raw_start_ts_ms: int,
    new_start_ts_ms: int | None = None,
    new_wakeup_ts_ms: int | None = None,
    mode: str = "auto",
    raw_bin_dir: Path | str | None = None,
    source_label: str = "manual_calibrated",
    prefer_self_algorithm: bool = False,
) -> dict[str, Any]:
    """Calibrate an existing sleep session's boundaries and/or stages using persisted raw telemetry.

    `mode`:
    - `"auto"`: if firmware stages exist and awake > 15% of span -> `dehysteresis`; if no stages -> `reconstruct`.
    - `"dehysteresis"`: remove false micro-arousal AWAKE tails from firmware stages.
    - `"reconstruct"`: infer full 4-stage architecture from HR/motion/HRV.
    - `"boundaries_only"`: only adjust start/wakeup without touching stages.
    """
    with store._connect() as conn:
        row = conn.execute(
            "SELECT * FROM sleep_sessions WHERE device_id = ? AND start_ts_ms = ?",
            (device_id, int(raw_start_ts_ms)),
        ).fetchone()
        if row is None:
            raise ValueError(f"Sleep session not found for start_ts_ms={raw_start_ts_ms}")
        orig = dict(row)
        orig_start = int(orig["start_ts_ms"])
        orig_wake = int(orig["wakeup_ts_ms"] or (orig_start + int(orig.get("total_min") or 60) * 60_000))
        fw_stages = [
            dict(r)
            for r in conn.execute(
                """
                SELECT ts_ms, stage_code, stage_name, source
                FROM sleep_stages
                WHERE device_id = ? AND ts_ms >= ? AND ts_ms <= ?
                ORDER BY ts_ms ASC
                """,
                (device_id, orig_start, orig_wake),
            ).fetchall()
        ]

    eff_raw_bin_dir = Path(raw_bin_dir) if raw_bin_dir else (store.db_path.parent / "raw_bin")
    v6_hf = load_v6_highfreq_for_window(eff_raw_bin_dir, orig_start - 5400_000, orig_wake + 3600_000)

    if new_start_ts_ms is None or new_wakeup_ts_ms is None:
        screen_off_ms = _last_phone_screen_off_before(
            eff_raw_bin_dir.parent, orig_start - 90 * 60_000, orig_start
        )
        det = detect_calibrated_boundaries(
            store,
            device_id,
            raw_start_ms=orig_start,
            raw_wake_ms=orig_wake,
            v6_highfreq=v6_hf,
            phone_screen_off_ms=screen_off_ms,
        )
        eff_start = int(new_start_ts_ms) if new_start_ts_ms is not None else int(det["startTsMs"])
        eff_wake = int(new_wakeup_ts_ms) if new_wakeup_ts_ms is not None else int(det["wakeupTsMs"])
    else:
        eff_start = int(new_start_ts_ms)
        eff_wake = int(new_wakeup_ts_ms)

    if eff_wake <= eff_start:
        raise ValueError("Calibrated wakeup must be after start")

    act_rows, rhr = store.get_activity_window(device_id, eff_start, eff_wake)
    hrv_rows = store.list_hrv_samples(device_id, since_ms=eff_start - 1, limit=500)
    in_sleep_hrv = [h for h in hrv_rows if eff_start <= int(h["ts_ms"]) <= eff_wake]
    hrv_vals = [int(h["hrv_ms"]) for h in in_sleep_hrv if h.get("hrv_ms") and 1 <= int(h["hrv_ms"]) <= 250]
    boundaries_expanded = eff_start < orig_start or eff_wake > orig_wake
    orig_has_full_hrv = (
        orig.get("hrv_avg") is not None
        and orig.get("hrv_min") is not None
        and orig.get("hrv_max") is not None
        and int(orig["hrv_max"]) > int(orig["hrv_min"])
    )
    if not boundaries_expanded and orig_has_full_hrv:
        hrv_avg = int(orig["hrv_avg"])
        hrv_min = int(orig["hrv_min"])
        hrv_max = int(orig["hrv_max"])
    elif hrv_vals:
        hrv_avg = int(round(sum(hrv_vals) / len(hrv_vals)))
        hrv_min = min(hrv_vals)
        hrv_max = max(hrv_vals)
    else:
        hrv_avg = orig.get("hrv_avg")
        hrv_min = orig.get("hrv_min")
        hrv_max = orig.get("hrv_max")

    span_min = max(1, int(round((eff_wake - eff_start) / 60_000.0)))
    eff_start_min = eff_start // 60_000
    eff_end_min = eff_wake // 60_000
    ibi_cov = sum(1 for m in (v6_hf.get("ibiByMin") or {}) if eff_start_min <= m < eff_end_min)
    mot_cov = sum(1 for m in (v6_hf.get("motion1hzByMin") or {}) if eff_start_min <= m < eff_end_min)

    eff_mode = mode.strip().lower()
    if eff_mode == "auto":
        has_long_fw_awake = False
        for i_fw, fws in enumerate(fw_stages):
            if int(fws.get("stage_code") or 0) == STAGE_CODE_AWAKE:
                t_a = int(fws["ts_ms"])
                t_b = int(fw_stages[i_fw + 1]["ts_ms"]) if (i_fw + 1 < len(fw_stages)) else orig_wake
                if (t_b - t_a) >= 10 * 60_000:
                    has_long_fw_awake = True
                    break
        sig_boundary_shift = (orig_start - eff_start) >= 5 * 60_000 or (eff_wake - orig_wake) >= 5 * 60_000
        if not fw_stages or sig_boundary_shift:
            eff_mode = "reconstruct"
        elif prefer_self_algorithm and (ibi_cov >= 25 or mot_cov >= 25 or len(act_rows) >= 30):
            eff_mode = "reconstruct"
        else:
            fw_awake = int(orig.get("awake_min") or 0)
            eff_mode = "dehysteresis" if ((fw_awake / float(span_min)) > 0.10 or has_long_fw_awake) else "boundaries_only"

    new_stages: list[SleepStageRow] | None = None
    deep_min = orig.get("deep_min")
    light_min = orig.get("light_min")
    rem_min = orig.get("rem_min")
    awake_min = orig.get("awake_min")
    net_sleep_min = span_min

    if eff_mode == "dehysteresis" and fw_stages:
        new_stages, totals = dehysteresis_firmware_stages(
            device_id,
            start_ts_ms=eff_start,
            wakeup_ts_ms=eff_wake,
            firmware_stages=fw_stages,
            activity_rows=act_rows,
            rhr=rhr,
            v6_highfreq=v6_hf,
        )
        deep_min, light_min, rem_min, awake_min = totals["deep"], totals["light"], totals["rem"], totals["awake"]
        net_sleep_min = max(1, deep_min + light_min + rem_min)
    elif eff_mode == "reconstruct":
        new_stages, totals = reconstruct_physiological_stages(
            device_id,
            start_ts_ms=eff_start,
            wakeup_ts_ms=eff_wake,
            activity_rows=act_rows,
            hrv_rows=in_sleep_hrv,
            rhr=rhr,
            v6_highfreq=v6_hf,
        )
        deep_min, light_min, rem_min, awake_min = totals["deep"], totals["light"], totals["rem"], totals["awake"]
        net_sleep_min = max(1, deep_min + light_min + rem_min)

    wake_date = datetime.fromtimestamp(eff_wake / 1000.0, tz=timezone.utc).astimezone(tz).strftime("%Y-%m-%d")
    preserved_record_id = str(orig.get("client_record_id") or f"miband11:sleep:{orig_start}")
    updated = store.calibrate_sleep_session(
        device_id,
        start_ts_ms=eff_start,
        wakeup_ts_ms=eff_wake,
        wake_date=wake_date,
        total_min=net_sleep_min,
        deep_min=deep_min,
        light_min=light_min,
        rem_min=rem_min,
        awake_min=awake_min,
        hrv_avg=hrv_avg,
        hrv_min=hrv_min,
        hrv_max=hrv_max,
        stages=new_stages,
        client_record_id=preserved_record_id,
        source_label=source_label,
    )
    return {
        "ok": True,
        "mode": eff_mode,
        "decoder": "hmm_viterbi_v2" if eff_mode == "reconstruct" else eff_mode,
        "calibrationId": updated.get("calibration_id"),
        "telemetryFusion": {
            "v6IbiMinutes": ibi_cov,
            "v6Motion1hzMinutes": mot_cov,
            "v6FilesScanned": int(v6_hf.get("filesScanned") or 0),
        },
        "recordId": updated.get("client_record_id") or preserved_record_id,
        "before": {
            "startTsMs": orig_start,
            "wakeupTsMs": orig_wake,
            "totalMin": orig.get("total_min"),
            "deepMin": orig.get("deep_min"),
            "lightMin": orig.get("light_min"),
            "remMin": orig.get("rem_min"),
            "awakeMin": orig.get("awake_min"),
            "hrvAvg": orig.get("hrv_avg"),
            "stagesCount": len(fw_stages),
        },
        "after": {
            "startTsMs": eff_start,
            "wakeupTsMs": eff_wake,
            "wakeDate": wake_date,
            "spanMin": span_min,
            "totalMin": updated.get("total_min"),
            "deepMin": updated.get("deep_min"),
            "lightMin": updated.get("light_min"),
            "remMin": updated.get("rem_min"),
            "awakeMin": updated.get("awake_min"),
            "hrvAvg": updated.get("hrv_avg"),
            "hrvMin": updated.get("hrv_min"),
            "hrvMax": updated.get("hrv_max"),
            "stagesCount": len(new_stages) if new_stages is not None else len(fw_stages),
            "source": source_label,
        },
    }


def auto_calibrate_recent_sleep_sessions(
    store: HealthRawStore,
    device_id: str,
    *,
    tz: ZoneInfo,
    raw_bin_dir: Path | str | None = None,
    lookback_hours: float = 36.0,
    settle_min: int = 5,
    now_ms: int | None = None,
) -> list[dict[str, Any]]:
    """Automatically run our PSG-calibrated HMM + 1 Hz + 10 ms IBI sleep engine on newly ingested raw sessions.

    - Never overwrites existing `manual_calibrated` or `algo_calibrated` sessions.
    - Waits until `wakeup_ts_ms` is at least `settle_min` in the past and sufficient minute activity
      or `SleepDetails v6` high-frequency evidence is present in the store.
    - Always snapshots pre-calibration state into `sleep_calibration_history` (lossless rollback) and
      preserves original `client_record_id` so Android Health Connect updates in-place with zero duplicates.
    """
    cur_ms = int(datetime.now(timezone.utc).timestamp() * 1000) if now_ms is None else int(now_ms)
    since_ms = cur_ms - int(float(lookback_hours) * 3600_000)
    settle_cutoff_ms = cur_ms - max(0, int(settle_min)) * 60_000

    with store._connect() as conn:
        candidates = [
            dict(r)
            for r in conn.execute(
                """
                SELECT start_ts_ms, wakeup_ts_ms, total_min, source
                FROM sleep_sessions
                WHERE device_id = ?
                  AND COALESCE(wakeup_ts_ms, start_ts_ms) >= ?
                  AND COALESCE(wakeup_ts_ms, start_ts_ms) <= ?
                  AND source NOT IN ('manual_calibrated', 'algo_calibrated')
                ORDER BY start_ts_ms ASC
                """,
                (device_id, since_ms, settle_cutoff_ms),
            ).fetchall()
        ]

    eff_raw_bin_dir = Path(raw_bin_dir) if raw_bin_dir else (store.db_path.parent / "raw_bin")
    results: list[dict[str, Any]] = []
    for cand in candidates:
        st_ms = int(cand["start_ts_ms"])
        wk_ms = int(cand["wakeup_ts_ms"] or (st_ms + int(cand.get("total_min") or 0) * 60_000))
        span_min = max(0, int(round((wk_ms - st_ms) / 60_000.0)))
        if span_min < 25:
            continue
        act_rows, _ = store.get_activity_window(device_id, st_ms, wk_ms)
        v6_hf = load_v6_highfreq_for_window(eff_raw_bin_dir, st_ms, wk_ms)
        st_m = st_ms // 60_000
        wk_m = wk_ms // 60_000
        v6_cov = max(
            sum(1 for m in (v6_hf.get("ibiByMin") or {}) if st_m <= m < wk_m),
            sum(1 for m in (v6_hf.get("motion1hzByMin") or {}) if st_m <= m < wk_m),
        )
        if len(act_rows) < max(15, int(span_min * 0.45)) and v6_cov < max(15, int(span_min * 0.30)):
            continue
        try:
            res = apply_sleep_calibration(
                store,
                device_id,
                tz=tz,
                raw_start_ts_ms=st_ms,
                mode="auto",
                raw_bin_dir=eff_raw_bin_dir,
                source_label="algo_calibrated",
                prefer_self_algorithm=True,
            )
            results.append(res)
        except Exception:
            continue
    return results
