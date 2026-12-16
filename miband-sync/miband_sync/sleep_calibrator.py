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

import math
import statistics
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from .raw_store import HealthRawStore, SleepStageRow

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


def detect_calibrated_boundaries(
    store: HealthRawStore,
    device_id: str,
    *,
    raw_start_ms: int,
    raw_wake_ms: int,
    max_onset_extend_min: int = 90,
    max_wake_extend_min: int = 60,
) -> dict[str, Any]:
    """Scan persisted minute telemetry before `raw_start_ms` and after `raw_wake_ms` for missed sleep."""
    lo_ms = raw_start_ms - max_onset_extend_min * 60_000
    hi_ms = raw_wake_ms + max_wake_extend_min * 60_000
    rows, rhr = store.get_activity_window(device_id, lo_ms, hi_ms)
    by_min = {int(r["ts_ms"]) // 60_000: r for r in rows}

    core_rows = [r for r in rows if raw_start_ms <= int(r["ts_ms"]) <= raw_wake_ms]
    sleep_hr_med = _compute_sleep_hr_baseline(core_rows, rhr)
    hr_cap = min(sleep_hr_med + 5.0, float((rhr or 60) + 9))

    # Also check latest mindfulness/breathing end before raw_start_ms (never pull sleep inside breathing)
    mind_rows = store.list_mindfulness_sessions(device_id, since_ms=lo_ms - 3600_000, limit=20)
    earliest_allowed_ms = lo_ms
    for ms in mind_rows:
        end_m = int(ms.get("end_ts_ms") or 0)
        if lo_ms <= end_m <= raw_start_ms:
            earliest_allowed_ms = max(earliest_allowed_ms, end_m + 60_000)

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
        worn = r.get("is_worn")
        is_asleep_like = (
            steps == 0
            and (worn is None or int(worn) == 1)
            and intensity <= 1
            and (hr is None or hr <= hr_cap)
        )
        if is_asleep_like:
            best_start_min = m
            bad_streak = 0
        else:
            bad_streak += 1
            if steps > 0 or intensity >= 3 or (hr is not None and hr >= hr_cap + 8) or bad_streak >= 3:
                break
        m -= 1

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
) -> tuple[list[SleepStageRow], dict[str, int]]:
    """Remove Mi Band 11 firmware micro-arousal hysteresis tails from staged sleep.

    When firmware marks a >=8 min `AWAKE` block after a brief buzz/turn, inspects minute-level
    HR/steps/intensity: minutes with actual walking, motion (`int >= 2`), or HR spike
    (`>= sleep_median_hr + 10`) stay `AWAKE`, while subsequent motionless low-HR hysteresis
    minutes (`steps == 0, int <= 1, HR <= sleep_median_hr + 6`) are restored to `LIGHT`
    (preserving at most 2 min of initial arousal onset if the trigger minute itself had a spike).
    """
    start_min = start_ts_ms // 60_000
    end_min = wakeup_ts_ms // 60_000
    total_mins = max(1, end_min - start_min)
    by_min = {int(r["ts_ms"]) // 60_000: r for r in activity_rows}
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
                is_first_arousal = (k - i) < 2 and (
                    intensity >= 1 or (hr is not None and hr >= sleep_hr_med + 5.0)
                )
                is_truly_awake = (
                    steps > 0
                    or intensity >= 2
                    or (hr is not None and hr >= sleep_hr_med + 10.0)
                    or is_first_arousal
                )
                if not is_truly_awake:
                    labels[k] = STAGE_CODE_LIGHT
        i = j

    labels = _smooth_stage_labels(labels, min_run_min=3)
    return _collapse_minute_labels_to_stages(device_id, start_min, labels, source=source)


def reconstruct_physiological_stages(
    device_id: str,
    *,
    start_ts_ms: int,
    wakeup_ts_ms: int,
    activity_rows: list[dict[str, Any]],
    hrv_rows: list[dict[str, Any]],
    rhr: int | None = None,
    source: str = "algo_calibrated",
) -> tuple[list[SleepStageRow], dict[str, int]]:
    """Infer 4-stage sleep architecture (`DEEP / LIGHT / REM / AWAKE`) from minute HR/motion + 10-min HRV.

    Used when Mi Band 11 firmware omitted `TYPE17` staging (e.g. truncated onset pushed firmware
    duration below 180 min). Classifies 5-minute rolling windows using physiological markers:
    - **AWAKE**: walking (`steps > 0`), sustained movement (`int >= 2`), or HR spike + movement.
    - **DEEP (SWS)**: motionless (`steps=0, int=0`), depressed stable HR (`<= p35` & low SD),
      and elevated parasympathetic tone (low stress <= 22 or high HRV >= median).
    - **REM**: after first 50 min of sleep, muscle atonia (`steps=0, int=0, high raw_kind=7`)
      paired with elevated/variable HR (`>= p60` or `SD >= 3.0`) and lower HRV.
    - **LIGHT**: intermediate restful sleep and cycle transitions.
    """
    start_min = start_ts_ms // 60_000
    end_min = wakeup_ts_ms // 60_000
    total_mins = max(1, end_min - start_min)
    by_min = {int(r["ts_ms"]) // 60_000: r for r in activity_rows}
    hrv_pts = [(int(h["ts_ms"]) // 60_000, int(h["hrv_ms"])) for h in hrv_rows if h.get("hrv_ms")]
    hrv_med = float(statistics.median([v for _, v in hrv_pts])) if hrv_pts else 45.0

    valid_hrs = sorted(
        int(r["heart_rate"])
        for r in activity_rows
        if start_min <= (int(r["ts_ms"]) // 60_000) < end_min
        and r.get("heart_rate")
        and 35 <= int(r["heart_rate"]) <= 130
    )
    if valid_hrs:
        p35 = float(valid_hrs[int(len(valid_hrs) * 0.35)])
        p60 = float(valid_hrs[int(len(valid_hrs) * 0.60)])
        hr_med = float(statistics.median(valid_hrs))
    else:
        hr_med = float((rhr or 58) + 4)
        p35 = hr_med - 3.0
        p60 = hr_med + 2.0

    def _nearest_hrv(minute_idx: int) -> int | None:
        best_val = None
        best_dist = 15  # within +/-15 min
        for hm, hv in hrv_pts:
            d = abs(hm - minute_idx)
            if d <= best_dist:
                best_dist = d
                best_val = hv
        return best_val

    labels = [STAGE_CODE_LIGHT] * total_mins
    win = 5
    for off in range(0, total_mins, win):
        w_end = min(total_mins, off + win)
        w_mins = [start_min + k for k in range(off, w_end)]
        sub = [by_min[m] for m in w_mins if m in by_min]
        if not sub:
            continue
        steps = sum(int(r.get("steps") or 0) for r in sub)
        max_int = max(int(r.get("raw_intensity") or 0) for r in sub)
        nz_int = sum(1 for r in sub if int(r.get("raw_intensity") or 0) > 0)
        k7_ratio = sum(1 for r in sub if r.get("raw_kind") == 7) / float(len(sub))
        hrs = [int(r["heart_rate"]) for r in sub if r.get("heart_rate")]
        avg_hr = (sum(hrs) / len(hrs)) if hrs else hr_med
        hr_sd = (
            math.sqrt(sum((x - avg_hr) ** 2 for x in hrs) / len(hrs))
            if len(hrs) >= 2
            else 0.0
        )
        stresses = [int(r["stress"]) for r in sub if r.get("stress") and int(r["stress"]) > 0]
        avg_stress = (sum(stresses) / len(stresses)) if stresses else None
        mid_min = start_min + (off + w_end) // 2
        near_hrv = _nearest_hrv(mid_min)

        elapsed_min = off
        # 1. Genuine AWAKE check
        if steps > 0 or max_int >= 2 or (nz_int >= 2 and avg_hr >= hr_med + 9.0):
            stage = STAGE_CODE_AWAKE
        # 2. First 10 min sleep onset latency -> LIGHT
        elif elapsed_min < 10:
            stage = STAGE_CODE_LIGHT
        # 3. DEEP (SWS): motionless, low stable HR, parasympathetic dominance
        elif (
            max_int == 0
            and avg_hr <= p35 + 0.5
            and hr_sd <= 4.5
            and (
                k7_ratio >= 0.4
                or (near_hrv is not None and near_hrv >= hrv_med)
                or (avg_stress is not None and avg_stress <= 22.0)
            )
        ):
            stage = STAGE_CODE_DEEP
        # 4. REM: post-50m muscle atonia (motionless, high k7) + elevated/variable HR + lower HRV
        elif (
            elapsed_min >= 50
            and max_int == 0
            and k7_ratio >= 0.6
            and (avg_hr >= p60 + 1.0 or (avg_hr >= hr_med + 1.5 and hr_sd >= 3.0))
            and (near_hrv is None or near_hrv <= hrv_med + 5.0)
        ):
            stage = STAGE_CODE_REM
        else:
            stage = STAGE_CODE_LIGHT

        for k in range(off, w_end):
            labels[k] = stage

    labels = _smooth_stage_labels(labels, min_run_min=5)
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

    if new_start_ts_ms is None or new_wakeup_ts_ms is None:
        det = detect_calibrated_boundaries(store, device_id, raw_start_ms=orig_start, raw_wake_ms=orig_wake)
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
    eff_mode = mode.strip().lower()
    if eff_mode == "auto":
        if not fw_stages:
            eff_mode = "reconstruct"
        else:
            fw_awake = int(orig.get("awake_min") or 0)
            eff_mode = "dehysteresis" if (fw_awake / float(span_min)) > 0.15 else "boundaries_only"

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
    )
    return {
        "ok": True,
        "mode": eff_mode,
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
        },
    }
