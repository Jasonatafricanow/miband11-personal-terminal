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
import logging
import math
import sqlite3
import statistics
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .raw_store import HealthRawStore, SleepStageRow
from .v6_highfreq import load_v6_highfreq_for_window

logger = logging.getLogger("miband_sync.sleep_calibrator")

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
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()[-4000:]
    except OSError:
        return None
    for line in lines:
        if "phone_screen_off" not in line:
            continue
        try:
            obj = json.loads(line)
            if not isinstance(obj, dict) or str(obj.get("kind") or "") != "phone_screen_off":
                continue
            ts = int(obj.get("tsMs") or 0)
        except (json.JSONDecodeError, ValueError, TypeError):
            continue
        if lo_ms <= ts <= hi_ms and (best is None or ts > best):
            best = ts
    return best


def _first_phone_screen_on_after(data_dir: Path, lo_ms: int, hi_ms: int) -> int | None:
    """Return earliest active `phone_screen_on` guarding wakeup extension.

    Uses `_merge_phone_screen_spans` so an orphaned pre-wake `ON` followed by a missed `OFF`
    cannot fabricate a multi-hour active span blocking wakeup extension:
    - A pre-wake span covering `lo_ms` guards extension when paired (`seg_end >= lo_ms`) or
      when still fresh (`lo_ms - seg_start <= 30 min`).
    - Otherwise returns the earliest `phone_screen_on` start inside `[lo_ms, hi_ms]`.
    """
    pre_lo_ms = lo_ms - 90 * 60_000
    events = _load_phone_screen_events(data_dir, pre_lo_ms, hi_ms + 30 * 60_000)
    if not events:
        return None
    earliest_post: int | None = None
    for seg_start, seg_end, _active_closed, _open_since in _merge_phone_screen_spans(events, max_blink_gap_ms=0):
        if pre_lo_ms <= seg_start < lo_ms:
            if (seg_end is not None and seg_end >= lo_ms) or (seg_end is None and (lo_ms - seg_start) <= 30 * 60_000):
                return seg_start
        elif lo_ms <= seg_start <= hi_ms and (earliest_post is None or seg_start < earliest_post):
            earliest_post = seg_start
    return earliest_post


def _load_phone_screen_events(data_dir: Path, lo_ms: int, hi_ms: int) -> list[tuple[int, str]]:
    """Load sorted, deduplicated `(ts_ms, kind)` phone screen transitions inside `[lo_ms, hi_ms]`."""
    path = Path(data_dir) / "mobile_timeline.jsonl"
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()[-4000:]
    except OSError:
        return []
    seen: set[tuple[int, str]] = set()
    for line in lines:
        if "phone_screen_" not in line:
            continue
        try:
            obj = json.loads(line)
            if not isinstance(obj, dict):
                continue
            kind = str(obj.get("kind") or "")
            if kind not in ("phone_screen_on", "phone_screen_off"):
                continue
            ts = int(obj.get("tsMs") or 0)
        except (json.JSONDecodeError, ValueError, TypeError):
            continue
        if lo_ms <= ts <= hi_ms:
            seen.add((ts, kind))
    return sorted(seen)


def _merge_phone_screen_spans(
    events: list[tuple[int, str]],
    *,
    max_blink_gap_ms: int = 3 * 60_000,
    orphan_on_gap_ms: int = 2 * 60_000,
    orphan_grace_ms: int = 3 * 60_000,
) -> list[tuple[int, int | None, int, int | None]]:
    """Build `(start_ms, end_ms_or_none, closed_active_ms, open_since_ms)` spans, smoothing short blinks.

    When a fresh `phone_screen_on` arrives > `orphan_on_gap_ms` after an unclosed `ON` (missed
    `SCREEN_OFF`), caps the orphaned span conservatively and restarts from the fresh `ON` so it
    cannot merge with a later post-wake `OFF` into a forged multi-hour paired span.
    """
    raw_spans: list[tuple[int, int | None]] = []
    cur_on: int | None = None
    for ts, kind in events:
        if kind == "phone_screen_on":
            if cur_on is None:
                cur_on = ts
            elif ts - cur_on > orphan_on_gap_ms:
                raw_spans.append((cur_on, min(ts, cur_on + orphan_grace_ms)))
                cur_on = ts
        elif kind == "phone_screen_off" and cur_on is not None and ts >= cur_on:
            raw_spans.append((cur_on, ts))
            cur_on = None
    if cur_on is not None:
        raw_spans.append((cur_on, None))

    merged: list[tuple[int, int | None, int, int | None]] = []
    for a, b in raw_spans:
        dur = (b - a) if b is not None else 0
        if merged and merged[-1][1] is not None and (a - merged[-1][1]) <= max_blink_gap_ms:
            p_start, _p_end, p_act, _p_open = merged[-1]
            merged[-1] = (p_start, b, p_act + dur, a if b is None else None)
        else:
            merged.append((a, b, dur, a if b is None else None))
    return merged


def _sustained_pre_wake_screen_on(
    data_dir: Path,
    raw_start_ms: int,
    raw_wake_ms: int,
    *,
    lookback_min: int = 150,
    min_active_min: int = 10,
    max_blink_gap_min: int = 3,
) -> tuple[int, bool] | None:
    """Detect sustained active phone usage starting before `raw_wake_ms` (lying in bed scrolling phone).

    Returns `(screen_on_ms, is_paired)` when an active phone-use episode (>= `min_active_min` total
    screen-on time, smoothing `<= max_blink_gap_min` blinks) starts >= 5 min before `raw_wake_ms`
    and remains active up to or past `raw_wake_ms`. Brief midnight clock checks (< 10 min) are ignored.
    """
    min_trim_ms = max(raw_start_ms + 25 * 60_000, raw_wake_ms - lookback_min * 60_000)
    max_trim_ms = raw_wake_ms - 5 * 60_000
    if min_trim_ms > max_trim_ms:
        return None
    blink_ms = max_blink_gap_min * 60_000
    min_act_ms = min_active_min * 60_000
    events = _load_phone_screen_events(data_dir, min_trim_ms, raw_wake_ms + 180 * 60_000)
    for seg_start, seg_end, active_closed, open_since in _merge_phone_screen_spans(events, max_blink_gap_ms=blink_ms):
        if not (min_trim_ms <= seg_start <= max_trim_ms):
            continue
        if seg_end is not None:
            if seg_end >= raw_wake_ms - blink_ms and active_closed >= min_act_ms:
                # Suspiciously long unbroken span (> 3h) may reflect double-dropped OFF+ON -> require stillness guard
                return (seg_start, (seg_end - seg_start) <= 180 * 60_000)
        else:
            open_ms = active_closed + max(0, raw_wake_ms - (open_since if open_since is not None else seg_start))
            if open_ms >= min_act_ms:
                return (seg_start, False)
    return None


def _has_long_still_sleep_run(
    by_min: dict[int, dict[str, Any]],
    mot1hz: dict[int, dict[str, Any]],
    start_min: int,
    end_min: int,
    sleep_hr_med: float,
    *,
    min_run: int = 25,
) -> bool:
    """Guard unpaired open screen_on against a missed SCREEN_OFF broadcast followed by genuine deep sleep."""
    run = 0
    for m in range(start_min, end_min):
        r = by_min.get(m)
        if r is None:
            run = 0
            continue
        m1 = mot1hz.get(m)
        moved_1hz = bool(
            m1 and (float(m1.get("activePct") or 0.0) >= 0.15 or float(m1.get("maxBoutSec") or 0.0) >= 8.0)
        )
        hr = int(r["heart_rate"]) if r.get("heart_rate") else None
        is_deep_still = (
            int(r.get("steps") or 0) == 0
            and int(r.get("raw_intensity") or 0) == 0
            and int(r.get("raw_kind") or 0) == 7
            and not moved_1hz
            and (hr is None or hr <= sleep_hr_med + 1.0)
        )
        run = run + 1 if is_deep_still else 0
        if run >= min_run:
            return True
    return False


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
    phone_screen_on_ms: int | None = None,
    phone_screen_wake_trim_ms: int | None = None,
    phone_screen_wake_trim_paired: bool = True,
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

    # Walk forward from raw_wake_ms while user stays worn & completely motionless at low HR
    # First trim backward if sustained phone screen usage started before raw_wake_ms (bed phone scrolling).
    # Otherwise never extend past verified phone screen-on, unworn band (`is_worn == 0`), or v6 1Hz movement.
    best_wake_min = raw_wake_ms // 60_000
    max_allowed_min = hi_ms // 60_000
    trimmed_by_screen = False
    if phone_screen_wake_trim_ms is not None:
        trim_min = int(phone_screen_wake_trim_ms) // 60_000
        if best_start_min + 25 <= trim_min < best_wake_min:
            if phone_screen_wake_trim_paired or not _has_long_still_sleep_run(
                by_min, mot1hz, trim_min + 5, best_wake_min, sleep_hr_med
            ):
                best_wake_min = trim_min
                max_allowed_min = best_wake_min
                trimmed_by_screen = True
    if not trimmed_by_screen and phone_screen_on_ms is not None:
        sc_on = int(phone_screen_on_ms)
        if (raw_wake_ms - 90 * 60_000) <= sc_on < raw_wake_ms:
            max_allowed_min = best_wake_min
        elif raw_wake_ms <= sc_on <= hi_ms:
            max_allowed_min = max(best_wake_min, min(max_allowed_min, (sc_on // 60_000) - 1))
    m = best_wake_min + 1
    bad_streak = 0
    while m <= max_allowed_min:
        r = by_min.get(m)
        if r is None:
            break
        worn = r.get("is_worn")
        if worn is not None and int(worn) == 0:
            break
        steps = int(r.get("steps") or 0)
        intensity = int(r.get("raw_intensity") or 0)
        hr = int(r["heart_rate"]) if r.get("heart_rate") else None
        kind = int(r["raw_kind"]) if r.get("raw_kind") is not None else None
        m1 = mot1hz.get(m)
        wake_1hz_motion = bool(
            m1
            and (
                float(m1.get("activePct") or 0.0) >= 0.20
                or float(m1.get("maxBoutSec") or 0.0) >= 12.0
                or float(m1.get("motionPct") or 0.0) >= 0.25
            )
        )
        is_still_asleep = (
            steps == 0
            and intensity == 0
            and (worn is None or int(worn) == 1)
            and not wake_1hz_motion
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
            if (
                steps > 0
                or intensity >= 2
                or wake_1hz_motion
                or (hr is not None and hr >= sleep_hr_med + 12.0)
                or bad_streak >= 2
            ):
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


def _ramp(val: float, lo: float, hi: float) -> float:
    """Smooth piecewise-linear ramp mapping `val <= lo -> 0.0`, `val >= hi -> 1.0`."""
    if hi <= lo:
        return 1.0 if val >= hi else 0.0
    if val <= lo:
        return 0.0
    if val >= hi:
        return 1.0
    return (val - lo) / (hi - lo)


def _quantile(sorted_vals: list[float], q: float) -> float:
    """Linear-interpolated quantile on a non-empty pre-sorted list."""
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = max(0.0, min(1.0, q)) * float(len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = pos - float(lo)
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def _theil_sen_fit(
    pts: list[tuple[int, float]],
    *,
    max_slope_bpm_per_min: float = 2.5 / 60.0,
) -> tuple[float, float]:
    """Robust Theil-Sen linear regression `(slope_bpm_per_min, intercept)` with strict slope clamping."""
    if not pts:
        return (0.0, 62.0)
    if len(pts) < 6:
        return (0.0, float(statistics.median(y for _, y in pts)))

    ordered = sorted(pts, key=lambda xy: xy[0])
    # Evenly subsample to <= 96 points so pairwise slope count stays <= 4,560 (<1 ms in pure Python)
    if len(ordered) > 96:
        step = float(len(ordered) - 1) / 95.0
        sample = [ordered[int(round(k * step))] for k in range(96)]
    else:
        sample = ordered

    slopes: list[float] = []
    m = len(sample)
    for i in range(m):
        xi, yi = sample[i]
        for j in range(i + 1, m):
            dx = sample[j][0] - xi
            if dx >= 10:
                slopes.append((sample[j][1] - yi) / float(dx))

    raw_slope = float(statistics.median(slopes)) if slopes else 0.0
    slope = max(-max_slope_bpm_per_min, min(max_slope_bpm_per_min, raw_slope))
    intercept = float(statistics.median(y - slope * float(x) for x, y in ordered))
    return (slope, intercept)


def _trim_iqr_pts(pts: list[tuple[int, float]], k_iqr: float = 2.2, min_keep: int = 10) -> list[tuple[int, float]]:
    if len(pts) < min_keep:
        return pts
    ys = sorted(y for _, y in pts)
    med = _quantile(ys, 0.50)
    iqr = max(2.0, _quantile(ys, 0.75) - _quantile(ys, 0.25))
    lo = med - k_iqr * iqr
    hi = med + k_iqr * iqr
    kept = [(x, y) for x, y in pts if lo <= y <= hi]
    return kept if len(kept) >= min_keep else pts


def _compute_detrended_hr_baseline(
    total_mins: int,
    clean_pts: list[tuple[int, float]],
    fallback_hr: float,
    *,
    max_slope_bpm_per_hour: float | None = None,
    already_stage_filtered: bool = False,
) -> tuple[list[float], float]:
    """Compute circadian-detrended HR baseline & residual scale (`hr_scale`) for a sleep session.

    - Slope bound ramps smoothly with session duration: `0.75 bpm/h` for `<= 240 min` (<= 4 h, where
      1–2 sleep cycles with early DEEP and late LIGHT/REM can otherwise masquerade as circadian drift),
      rising smoothly to `2.50 bpm/h` at `>= 420 min` (or caller override).
    - Sessions `<= 300 min` (<= 5 h): global clamped Theil-Sen linear trend (trimming `[Q15, Q85]`
      when inputs are not already N2-anchored, or light `±2.2 IQR` when N2-anchored).
    - Sessions `> 300 min` (> 5 h): extra-wide `±120 min` (4 h) local clamped Theil-Sen with per-window
      local IQR outlier rejection (no global amplitude amputation that could slice off early descents
      or flat nocturnal nadirs) and truly symmetric bidirectional rate-limiting `0.5 * (fwd + bwd)`.
    """
    if total_mins <= 0:
        return ([], 3.5)
    if len(clean_pts) < 6:
        med = float(statistics.median(y for _, y in clean_pts)) if clean_pts else fallback_hr
        return ([med] * total_mins, 3.5)

    eff_max_slope_h = (
        float(max_slope_bpm_per_hour)
        if max_slope_bpm_per_hour is not None
        else (0.75 + 1.75 * _ramp(float(total_mins), 240.0, 420.0))
    )
    max_slope_pm = eff_max_slope_h / 60.0

    if total_mins <= 300:
        if already_stage_filtered:
            pts = _trim_iqr_pts(clean_pts, k_iqr=2.2, min_keep=10)
        else:
            ys_sorted = sorted(y for _, y in clean_pts)
            g_med = _quantile(ys_sorted, 0.50)
            iqr = max(2.0, _quantile(ys_sorted, 0.75) - _quantile(ys_sorted, 0.25))
            lo_trim = max(_quantile(ys_sorted, 0.15), g_med - 2.0 * iqr)
            hi_trim = min(_quantile(ys_sorted, 0.85), g_med + 2.0 * iqr)
            trimmed = [(x, y) for x, y in clean_pts if lo_trim <= y <= hi_trim]
            pts = trimmed if len(trimmed) >= 12 else clean_pts
        slope, intercept = _theil_sen_fit(pts, max_slope_bpm_per_min=max_slope_pm)
        baseline = [intercept + slope * float(off) for off in range(total_mins)]
    else:
        # Symmetric anchor grid (~30 min spacing) & exact symmetric 240-min (±120m) local windows
        # so time-reversal symmetry holds to floating-point precision for every duration > 300 min.
        span = float(total_mins - 1)
        n_seg = max(1, int(round(span / 30.0)))
        anchors = [float(k) * span / float(n_seg) for k in range(n_seg + 1)]
        raw_anchor_vals: list[float] = []
        for a in anchors:
            lo = max(0.0, min(a - 120.0, span - 240.0))
            hi = min(span, lo + 240.0)
            w_pts = [(x, y) for x, y in clean_pts if (lo - 1e-9) <= float(x) <= (hi + 1e-9)]
            if len(w_pts) < 8:
                w_pts = clean_pts
            w_trim = _trim_iqr_pts(w_pts, k_iqr=2.2, min_keep=8)
            sl, ic = _theil_sen_fit(w_trim, max_slope_bpm_per_min=max_slope_pm)
            x_lo = float(min(x for x, _ in w_trim))
            x_hi = float(max(x for x, _ in w_trim))
            a_eval = max(x_lo, min(x_hi, a))
            raw_anchor_vals.append(ic + sl * a_eval)

        # Independent forward and backward rate-limit passes averaged symmetrically:
        # strictly preserves the Lipschitz bound `<= max_slope_pm` AND guarantees time-reversal symmetry.
        fwd = list(raw_anchor_vals)
        for k in range(1, len(fwd)):
            max_step = max_slope_pm * (anchors[k] - anchors[k - 1])
            diff = fwd[k] - fwd[k - 1]
            if diff > max_step:
                fwd[k] = fwd[k - 1] + max_step
            elif diff < -max_step:
                fwd[k] = fwd[k - 1] - max_step

        bwd = list(raw_anchor_vals)
        for k in range(len(bwd) - 2, -1, -1):
            max_step = max_slope_pm * (anchors[k + 1] - anchors[k])
            diff = bwd[k] - bwd[k + 1]
            if diff > max_step:
                bwd[k] = bwd[k + 1] + max_step
            elif diff < -max_step:
                bwd[k] = bwd[k + 1] - max_step

        anchor_vals = [0.5 * (f + b) for f, b in zip(fwd, bwd, strict=True)]

        # Linearly interpolate anchors across every minute
        baseline = [0.0] * total_mins
        seg = 0
        for off in range(total_mins):
            off_f = float(off)
            while seg + 1 < len(anchors) and off_f > anchors[seg + 1] + 1e-9:
                seg += 1
            a0 = anchors[seg]
            a1 = anchors[min(len(anchors) - 1, seg + 1)]
            if a1 <= a0 + 1e-12:
                baseline[off] = anchor_vals[seg]
            else:
                frac = max(0.0, min(1.0, (off_f - a0) / (a1 - a0)))
                baseline[off] = anchor_vals[seg] * (1.0 - frac) + anchor_vals[seg + 1] * frac

    # Residual scale from ALL clean motionless points (not trimmed!) so real stage spread is preserved
    residuals = sorted(y - baseline[x] for x, y in clean_pts if 0 <= x < total_mins)
    if len(residuals) >= 8:
        res_iqr = _quantile(residuals, 0.75) - _quantile(residuals, 0.25)
        hr_scale = max(2.8, res_iqr / 1.35)
    else:
        hr_scale = 3.5

    return (baseline, hr_scale)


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
    """Global HMM + Viterbi decoder with onset lock, softened 10–45m REM taper & mild late Process-S decay.

    `trans_weight` (default 0.50, calibrated via Walch 2019 31-subject PSG ablation) controls
    transition inertia so single-minute noise is smoothed while brief 2-4m awakenings are not
    over-smoothed away (`tw=1.0` reduced brief-wake recall to 7% in clinical PSG ablation).
    Returns per-minute `STAGE_CODE_*` list (`DEEP=2, LIGHT=3, REM=4, AWAKE=5`).
    """
    n = len(emissions)
    if n == 0:
        return []

    def _time_prior(t_min: int) -> tuple[float, float, float, float]:
        # First 10 min strictly aligned to calibrated true sleep onset: suppress premature DEEP/REM
        if t_min < 10:
            return (0.20, 0.60, -1.50, -2.60)
        # Process-S homeostatic depletion in the second half of long nights (>3.5h), with ZERO free
        # positive early-night DEEP gifting (short <=3.5h sleeps remain completely unbiased).
        deep_p = -0.80 * _ramp(float(t_min), 210.0, 420.0)
        # Softened 10..45m REM taper so afternoon naps & rebound REM can still emerge with strong physiology
        if t_min < 45:
            rem_p = -1.20 * float(45 - t_min) / 35.0
        else:
            rem_p = 0.15 * min(1.0, float(t_min - 45) / 180.0)
        return (0.0, 0.05, deep_p, rem_p)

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
    for p, t in zip(pred[:n], truth[:n], strict=True):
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

    Fuses Mi Band 11 v6 beat-to-beat IBI spectral/RSA/Poincaré features (`hfNorm`, `lfHfRatio`,
    `respRegularity`, `sd1Sd2`, `ibiHrSd`, Signal-A `sqi`) + 1 Hz 2-bit wrist motion (`motionPct`)
    with robust circadian HR detrending (clamped Theil-Sen / ±120m wide-window for >5h nights),
    smooth bounded scoring, and joint stillness + vagal hard gates for DEEP sleep.
    """
    start_min = start_ts_ms // 60_000
    end_min = wakeup_ts_ms // 60_000
    total_mins = max(1, end_min - start_min)
    by_min = {int(r["ts_ms"]) // 60_000: r for r in activity_rows}
    ibi_by_min: dict[int, dict[str, float]] = (v6_highfreq or {}).get("ibiByMin") or {}
    mot1hz_by_min: dict[int, dict[str, float]] = (v6_highfreq or {}).get("motion1hzByMin") or {}

    hrv_pts = [(int(h["ts_ms"]) // 60_000, int(h["hrv_ms"])) for h in hrv_rows if h.get("hrv_ms")]
    hrv_med = float(statistics.median([v for _, v in hrv_pts])) if hrv_pts else 45.0

    def _is_motionless_minute(m_idx: int) -> bool:
        r_m = by_min.get(m_idx) or {}
        if int(r_m.get("steps") or 0) > 0 or int(r_m.get("raw_intensity") or 0) > 0:
            return False
        m1_m = mot1hz_by_min.get(m_idx)
        if m1_m is not None:
            return (
                float(m1_m.get("motionPct") or 0.0) <= 0.04
                and float(m1_m.get("maxBoutSec") or 0.0) < 6.0
            )
        return True

    def _nearest_hrv(minute_idx: int) -> int | None:
        best_val = None
        best_dist = 15
        for hm, hv in hrv_pts:
            d = abs(hm - minute_idx)
            if d <= best_dist:
                best_dist = d
                best_val = hv
        return best_val

    # Model D: collect clean motionless high-SQI HR points for robust circadian detrending.
    # Preferentially anchor trend on verified mid-autonomic v6 spectral N2 minutes (`0.42 <= hfNorm <= 0.62`)
    # ONLY when usable v6 covers >=75% of clean motionless minutes across both ends of the session
    # (never discarding the uncovered half of a partial-v6 night).
    n2_anchor_hr_pts: list[tuple[int, float]] = []
    clean_hr_pts: list[tuple[int, float]] = []
    all_hr_pts: list[tuple[int, float]] = []
    usable_v6_clean_count = 0
    for off in range(total_mins):
        m = start_min + off
        ib = ibi_by_min.get(m)
        is_still = _is_motionless_minute(m)
        hr_val: float | None = None
        hr_clean = False
        is_n2_like = False
        ib_usable = (
            ib is not None
            and float(ib.get("sqi", 1.0)) >= 0.25
            and 35.0 <= float(ib.get("ibiHr") or 0.0) <= 130.0
        )
        if ib_usable:
            assert ib is not None
            hr_val = float(ib["ibiHr"])
            hr_clean = is_still and float(ib.get("sqi", 1.0)) >= 0.45
            if hr_clean:
                usable_v6_clean_count += 1
            hf_m = float(ib.get("hfNorm", 0.5))
            is_n2_like = hr_clean and (0.42 <= hf_m <= 0.62)
        else:
            r_m = by_min.get(m)
            if r_m and r_m.get("heart_rate") and 35 <= int(r_m["heart_rate"]) <= 130:
                hr_val = float(r_m["heart_rate"])
                hr_clean = is_still
        if hr_val is not None:
            all_hr_pts.append((off, hr_val))
            if hr_clean:
                clean_hr_pts.append((off, hr_val))
            if is_n2_like:
                n2_anchor_hr_pts.append((off, hr_val))

    max_n2_gap = (
        max(
            (n2_anchor_hr_pts[k + 1][0] - n2_anchor_hr_pts[k][0] for k in range(len(n2_anchor_hr_pts) - 1)),
            default=total_mins,
        )
        if len(n2_anchor_hr_pts) >= 2
        else total_mins
    )
    use_n2_anchors = (
        len(clean_hr_pts) >= 16
        and usable_v6_clean_count >= int(len(clean_hr_pts) * 0.75)
        and len(n2_anchor_hr_pts) >= max(16, int(len(clean_hr_pts) * 0.25))
        and n2_anchor_hr_pts[0][0] <= int(total_mins * 0.20)
        and n2_anchor_hr_pts[-1][0] >= int(total_mins * 0.80)
        and max_n2_gap <= 150
    )
    if use_n2_anchors:
        detrend_pts = n2_anchor_hr_pts
    elif len(clean_hr_pts) >= 12:
        detrend_pts = clean_hr_pts
    else:
        detrend_pts = all_hr_pts

    fallback_hr = float((rhr or 58) + 4)
    hr_baseline, hr_scale = _compute_detrended_hr_baseline(
        total_mins,
        detrend_pts,
        fallback_hr,
        already_stage_filtered=use_n2_anchors,
    )
    # Recompute residual spread across ALL clean motionless points so stage amplitude isn't shrunk
    if len(clean_hr_pts) >= 8:
        all_res = sorted(y - hr_baseline[x] for x, y in clean_hr_pts if 0 <= x < total_mins)
        res_iqr = _quantile(all_res, 0.75) - _quantile(all_res, 0.25)
        hr_scale = max(2.8, res_iqr / 1.35)

    # Nightly reference quantiles computed ONLY on clean, motionless, high-SQI IBI minutes
    # Never fall back to sqi < 0.25 stubs (whose zeroed metrics would poison ihr_sd_med / sd12_med).
    in_ibi_clean: list[dict[str, float]] = []
    in_ibi_mid: list[dict[str, float]] = []
    for off in range(total_mins):
        m = start_min + off
        ib = ibi_by_min.get(m)
        if ib is None:
            continue
        sqi_m = float(ib.get("sqi", 1.0))
        if sqi_m >= 0.50 and _is_motionless_minute(m):
            in_ibi_clean.append(ib)
        if sqi_m >= 0.25:
            in_ibi_mid.append(ib)

    ref_ibi = in_ibi_clean if len(in_ibi_clean) >= 15 else (in_ibi_mid if len(in_ibi_mid) >= 10 else [])
    if ref_ibi:
        hf_med = float(statistics.median(x["hfNorm"] for x in ref_ibi))
        lfhf_med = float(statistics.median(x["lfHfRatio"] for x in ref_ibi))
        ihr_sd_med = max(1.2, float(statistics.median(x["ibiHrSd"] for x in ref_ibi)))
        sd12_med = max(0.18, float(statistics.median(float(x.get("sd1Sd2", 0.45)) for x in ref_ibi)))
        resp_sorted = sorted(float(x["respRegularity"]) for x in ref_ibi)
        resp_p75 = _quantile(resp_sorted, 0.75)
        resp_p25 = _quantile(resp_sorted, 0.25)
    else:
        hf_med = 0.50
        lfhf_med = 1.00
        ihr_sd_med = 3.20
        sd12_med = 0.45
        resp_p75 = 0.78
        resp_p25 = 0.45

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
        hr_base = hr_baseline[off]

        # Log-likelihood accumulators: [AWAKE, LIGHT, DEEP, REM]
        # LIGHT (N1/N2) is the physiological ~50–60% resting baseline; DEEP & REM must earn it.
        e_awake = -0.50
        e_light = 0.65
        e_deep = 0.0
        e_rem = 0.0

        steps = int(r.get("steps") or 0)
        inten = int(r.get("raw_intensity") or 0)
        kind = r.get("raw_kind")

        # Crisp 1-minute HR (used both to separate postural roll-over from true AWAKE and to bypass 3m blur)
        hr_1m: float | None = None
        if ib is not None and float(ib.get("sqi", 1.0)) >= 0.35 and ib.get("ibiHr60s"):
            hr_1m = float(ib["ibiHr60s"])
        elif r.get("heart_rate") and 35 <= int(r["heart_rate"]) <= 140:
            hr_1m = float(r["heart_rate"])
        hr_z_1m = ((hr_1m - hr_base) / hr_scale) if hr_1m is not None else 0.0

        # 1. Motion evidence (1-minute crisp resolution, never blurred by 3-min IBI DFT window)
        deep_still_ok = False
        rem_still_ok = False
        if m1 is not None:
            mot_pct = float(m1.get("motionPct") or 0.0)
            act_pct = float(m1.get("activePct") or 0.0)
            max_bout = float(m1.get("maxBoutSec") or 0.0)
            heavy_wake_motion = steps > 0 or inten >= 2 or max_bout >= 20.0 or act_pct >= 0.40 or mot_pct >= 0.45
            mod_motion_with_arousal = (
                (max_bout >= 12.0 or act_pct >= 0.14 or mot_pct >= 0.22)
                and hr_1m is not None
                and (hr_z_1m >= 0.50 or (hr_1m - hr_base) >= 3.5)
            )
            if heavy_wake_motion or mod_motion_with_arousal:
                e_awake += 3.40
                e_deep -= 2.80
                e_rem -= 2.80
                e_light -= 0.70
            elif mot_pct <= 0.04 and max_bout < 6.0 and steps == 0 and inten == 0:
                # Equal credit across all sleep states: stillness separates SLEEP from AWAKE, not DEEP from LIGHT
                e_awake -= 1.80
                e_light += 0.25
                e_deep += 0.25
                e_rem += 0.25
                deep_still_ok = True
                rem_still_ok = True
            else:
                # Restless / brief posture roll-over without HR arousal: stay LIGHT, hard-gate DEEP & REM
                e_awake -= 0.20
                e_light += 0.70
                e_deep -= 1.80
                e_rem -= 1.10
        else:
            if steps > 0 or inten >= 2:
                e_awake += 3.40
                e_deep -= 2.80
                e_rem -= 2.80
                e_light -= 0.70
            elif inten == 1:
                e_awake -= 0.20
                e_light += 0.65
                e_deep -= 1.60
                e_rem -= 1.00
            else:
                e_awake -= 1.60
                e_light += 0.20
                e_deep += 0.20
                e_rem += 0.15
                deep_still_ok = True
                rem_still_ok = True

        if kind == 7:
            e_light += 0.15
            e_deep += 0.15
            e_rem += 0.15
            e_awake -= 0.35

        # Sharp 1-minute HR surge bypass (continuous ramp, capable of electing AWAKE on sustained restless tachycardia)
        if hr_1m is not None:
            surge = max(_ramp(hr_z_1m, 1.8, 2.8), _ramp(hr_1m - hr_base, 10.0, 16.0))
            if surge > 0.0:
                if not deep_still_ok:
                    e_awake += 2.60 * surge
                    e_light -= 1.10 * surge
                    e_deep -= 1.20 * surge
                    e_rem -= 1.00 * surge
                else:
                    e_awake += 1.25 * surge

        # 2. Cardiac / Autonomic evidence (v6 beat-to-beat IBI spectral/RSA/Poincaré, scaled by Signal-A SQI)
        if ib is not None:
            sqi = max(0.0, min(1.0, float(ib.get("sqi", 1.0))))
            hr = float(ib["ibiHr"])
            hr_z = (hr - hr_base) / hr_scale
            hf_n = float(ib["hfNorm"])
            lf_hf = float(ib["lfHfRatio"])
            resp_reg = float(ib["respRegularity"])
            ihr_sd = float(ib["ibiHrSd"])
            sd12 = float(ib.get("sd1Sd2", sd12_med))

            c_light = 0.0
            c_deep = 0.0
            c_rem = 0.0

            # Resting LIGHT bonus only when BOTH HR and autonomic balance are mid-range
            # Use person-relative sympathetic ceiling so elevated-LF/HF sleepers keep LIGHT protection.
            symp_neut_lo = max(1.25, lfhf_med * 1.15)
            autonomic_neutral = (1.0 - _ramp(hf_n, 0.60, 0.74)) * (
                1.0 - _ramp(lf_hf, symp_neut_lo, symp_neut_lo + 0.60)
            )
            c_light += 0.35 * (1.0 - _ramp(abs(hr_z), 0.25, 0.80)) * autonomic_neutral

            # Model E: absolute vagal dominance + stillness + non-elevated HR hard gates for DEEP
            vagal_abs_ok = hf_n >= 0.54 and lf_hf <= 0.88
            hr_not_elevated = hr_z <= 0.45
            deep_gate_ok = deep_still_ok and vagal_abs_ok and hr_not_elevated

            if deep_gate_ok:
                d_hr = 0.90 * _ramp(-hr_z, 0.15, 0.95)
                # Cap hf_ref at 0.62 so deeply restorative sleeps with high median HF don't self-penalize to 0m DEEP
                hf_ref = min(0.62, max(0.54, hf_med + 0.02))
                d_vagal = 0.90 * _ramp(hf_n, hf_ref - 0.02, hf_ref + 0.14)
                # Model C: nightly top-quartile respRegularity, strictly bound to stillness + vagal hard gate
                resp_hi = max(0.62, min(0.84, resp_p75))
                d_resp = 0.45 * _ramp(resp_reg, resp_hi - 0.05, min(0.95, resp_hi + 0.09))
                # Poincaré SD1/SD2 (modest weight, nightly-relative, SQI-scaled to absorb 40ms quantization)
                d_sd12 = 0.25 * _ramp(sd12, sd12_med * 1.04, sd12_med * 1.38)

                # Smooth primary coherence: secondary signals ramp in smoothly as HR/vagal support strengthens
                coh = _ramp(d_hr + d_vagal, 0.30, 0.60)
                deep_pos = min(1.95, d_hr + d_vagal + (0.35 + 0.65 * coh) * (d_resp + d_sd12))
                c_deep += deep_pos
                c_rem -= 0.75 * _ramp(d_hr + d_vagal, 0.65, 1.35)
            else:
                # Sympathetic dominance explicitly suppresses DEEP (blocks N2/micro-arousal LF/HF>=1.10)
                if lf_hf >= 1.05:
                    c_deep -= 0.95 * _ramp(lf_hf, 1.05, 1.65)
                elif hf_n < 0.48:
                    c_deep -= 0.55 * _ramp(0.48 - hf_n, 0.0, 0.14)

            # Elevated detrended HR suppresses DEEP
            if hr_z >= 0.35:
                c_deep -= 0.90 * _ramp(hr_z, 0.35, 1.15)

            # REM evidence (smooth bounded ramps, gated by muscle-atonia stillness, non-low HR & SQI)
            # Never cap lf_ref below the sleeper's own nightly median lfhf_med (prevents high-LF/HF
            # sleepers or fragmented/apnea nights from misclassifying calm LIGHT as REM).
            rem_hr_vagal_ok = hr_z > -0.45 and hf_n < max(0.55, hf_med + 0.08)
            if rem_still_ok and rem_hr_vagal_ok:
                r_hr = 0.85 * _ramp(hr_z, 0.25, 1.10)
                lf_ref = max(1.25, lfhf_med * 1.25)
                r_symp = 0.75 * max(
                    _ramp(lf_hf, lf_ref - 0.15, lf_ref + max(0.65, 0.45 * lf_ref)),
                    _ramp(min(0.45, hf_med - 0.05) - hf_n, 0.0, 0.15),
                )
                r_var = (
                    0.40 * _ramp(ihr_sd, ihr_sd_med * 1.10, ihr_sd_med * 1.50)
                    + 0.20 * _ramp(sd12_med * 0.90 - sd12, 0.0, max(0.08, sd12_med * 0.35))
                )
                resp_lo = min(0.50, resp_p25)
                r_resp = 0.30 * _ramp(resp_lo - resp_reg, -0.04, 0.16)
                rem_coh = _ramp(r_hr + r_symp, 0.30, 0.60)
                c_rem += min(1.85, r_hr + r_symp + (0.35 + 0.65 * rem_coh) * (r_var + r_resp))

            # Scale all cardiac/spectral emissions by Signal-A optical SQI (bad contact -> neutral LIGHT fallback)
            e_light += c_light * sqi
            e_deep += c_deep * sqi
            e_rem += c_rem * sqi
        else:
            # Graceful fallback when v6 0x01 IBI is absent: detrended minute HR + local 5m HR SD + 10m HRV
            hr_val = float(r["heart_rate"]) if (r.get("heart_rate") and 35 <= int(r["heart_rate"]) <= 140) else None
            loc_sd = _local_hr_sd(m)
            near_hrv = _nearest_hrv(m)

            if hr_val is not None:
                hr_z = (hr_val - hr_base) / hr_scale
                hrv_ratio = (float(near_hrv) / max(1.0, hrv_med)) if near_hrv is not None else 1.0
                hrv_neutral = (1.0 - _ramp(hrv_ratio, 1.08, 1.25)) * (1.0 - _ramp(0.90 - hrv_ratio, 0.0, 0.18))
                e_light += 0.35 * (1.0 - _ramp(abs(hr_z), 0.15, 0.55)) * hrv_neutral

                # Fallback DEEP gate: stillness + low HR + steady HR + non-suppressed HRV (mirroring v6 vagal gate)
                # Both HR & HRV terms ramp smoothly from 0 at hr_z = -0.15 so e_deep is strictly C0-continuous.
                fb_vagal_ok = near_hrv is None or hrv_ratio >= 0.85
                if deep_still_ok and fb_vagal_ok and hr_z <= -0.15 and loc_sd <= 3.8:
                    fb_d_hr = 1.30 * _ramp(-hr_z, 0.15, 0.75)
                    fb_d_hrv = (
                        0.55 * _ramp(hrv_ratio, 1.04, 1.26) * _ramp(-hr_z, 0.15, 0.45)
                        if near_hrv is not None
                        else 0.0
                    )
                    e_deep += min(1.75, fb_d_hr + fb_d_hrv)
                    e_rem -= 0.70 * _ramp(-hr_z, 0.25, 0.95)

                # Continuous elevated-HR & suppressed-HRV suppression + REM scoring (no cliff at hr_z = -0.15)
                if hr_z >= 0.20:
                    e_deep -= 0.85 * _ramp(hr_z, 0.20, 1.10)
                if near_hrv is not None and hrv_ratio < 0.85:
                    e_deep -= 0.55 * _ramp(0.85 - hrv_ratio, 0.0, 0.25)
                if rem_still_ok:
                    fb_r_hr = 1.05 * max(
                        _ramp(hr_z, 0.25, 1.05),
                        0.85 * _ramp(hr_z, 0.10, 0.65) * _ramp(loc_sd, 2.2, 3.8),
                    )
                    fb_r_hrv = (
                        0.45 * _ramp(0.88 - hrv_ratio, 0.0, 0.25)
                        if near_hrv is not None
                        else 0.0
                    )
                    e_rem += min(1.65, fb_r_hr + fb_r_hrv)
            elif near_hrv is not None:
                if deep_still_ok and near_hrv >= hrv_med * 1.10:
                    e_deep += 0.35 * _ramp(float(near_hrv) / max(1.0, hrv_med), 1.08, 1.30)
                elif rem_still_ok and near_hrv <= hrv_med * 0.78:
                    e_rem += 0.35 * _ramp(0.82 - float(near_hrv) / max(1.0, hrv_med), 0.0, 0.22)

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
    - `"auto"`: reconstructs when firmware stages are absent, boundaries shifted `>= 5m`, or
      `prefer_self_algorithm=True` with sufficient cardiac telemetry (`v6 IBI sqi>=0.35` or minute HR);
      otherwise if firmware awake > 10% (or any `>= 10m` awake span) -> `dehysteresis`, else `boundaries_only`.
    - `"dehysteresis"`: remove false micro-arousal AWAKE tails from firmware stages.
    - `"reconstruct"`: infer full 4-stage architecture from HR/motion/HRV.
    - `"boundaries_only"`: only adjust start/wakeup without touching stages.
    """
    with store.connect() as conn:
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
        timeline_dir = store.db_path.parent
        screen_off_ms = _last_phone_screen_off_before(
            timeline_dir, orig_start - 90 * 60_000, orig_start
        )
        screen_on_ms = _first_phone_screen_on_after(
            timeline_dir, orig_wake, orig_wake + 60 * 60_000
        )
        wake_trim = _sustained_pre_wake_screen_on(timeline_dir, orig_start, orig_wake)
        det = detect_calibrated_boundaries(
            store,
            device_id,
            raw_start_ms=orig_start,
            raw_wake_ms=orig_wake,
            v6_highfreq=v6_hf,
            phone_screen_off_ms=screen_off_ms,
            phone_screen_on_ms=screen_on_ms,
            phone_screen_wake_trim_ms=wake_trim[0] if wake_trim else None,
            phone_screen_wake_trim_paired=wake_trim[1] if wake_trim else True,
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
    boundaries_changed = eff_start != orig_start or eff_wake != orig_wake
    orig_has_full_hrv = (
        orig.get("hrv_avg") is not None
        and orig.get("hrv_min") is not None
        and orig.get("hrv_max") is not None
        and int(orig["hrv_max"]) > int(orig["hrv_min"])
    )
    if not boundaries_changed and orig_has_full_hrv:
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
    ibi_cov = sum(
        1
        for m, v in (v6_hf.get("ibiByMin") or {}).items()
        if eff_start_min <= m < eff_end_min and float(v.get("sqi", 1.0)) >= 0.35
    )
    mot_cov = sum(1 for m in (v6_hf.get("motion1hzByMin") or {}) if eff_start_min <= m < eff_end_min)
    hr_act_cov = sum(
        1 for r in act_rows if r.get("heart_rate") and 35 <= int(r["heart_rate"]) <= 140
    )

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
        sig_boundary_shift = abs(orig_start - eff_start) >= 5 * 60_000 or abs(eff_wake - orig_wake) >= 5 * 60_000
        if not fw_stages or sig_boundary_shift:
            eff_mode = "reconstruct"
        elif prefer_self_algorithm and (ibi_cov >= 25 or hr_act_cov >= 30):
            eff_mode = "reconstruct"
        else:
            fw_awake = int(orig.get("awake_min") or 0)
            eff_mode = "dehysteresis" if ((fw_awake / float(span_min)) > 0.10 or has_long_fw_awake) else "boundaries_only"

    new_stages: list[SleepStageRow] | None = None
    deep_min = orig.get("deep_min")
    light_min = orig.get("light_min")
    rem_min = orig.get("rem_min")
    awake_min = orig.get("awake_min")
    net_sleep_min = max(1, span_min - int(awake_min or 0)) if awake_min is not None else span_min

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


def _find_active_algo_calibration_baseline(
    store: HealthRawStore,
    device_id: str,
    cal_start_ms: int,
    cal_wake_ms: int,
) -> dict[str, Any] | None:
    """Return the active (non-reverted) raw firmware baseline behind an `algo_calibrated` session."""
    with store.connect() as conn:
        row = conn.execute(
            """
            SELECT id, created_at, prev_sessions_json
            FROM sleep_calibration_history
            WHERE device_id = ?
              AND calibrated_start_ms = ?
              AND calibrated_wake_ms = ?
              AND reverted_at IS NULL
            ORDER BY id DESC
            LIMIT 1
            """,
            (device_id, int(cal_start_ms), int(cal_wake_ms)),
        ).fetchone()
    if row is None:
        return None
    try:
        prev_sessions = json.loads(row["prev_sessions_json"] or "[]")
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(prev_sessions, list) or len(prev_sessions) != 1 or not isinstance(prev_sessions[0], dict):
        return None
    ps = prev_sessions[0]
    if str(ps.get("source") or "") in ("manual_calibrated", "algo_calibrated"):
        return None
    orig_st = int(ps.get("start_ts_ms") or 0)
    orig_wk = int(ps.get("wakeup_ts_ms") or (orig_st + int(ps.get("total_min") or 0) * 60_000))
    if orig_st <= 0 or orig_wk <= orig_st:
        return None
    try:
        created_ts = datetime.fromisoformat(str(row["created_at"]).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        created_ts = 0.0
    return {"cal_id": int(row["id"]), "created_ts": created_ts, "orig_start": orig_st, "orig_wake": orig_wk}


def _has_sufficient_cardiac_coverage(
    store: HealthRawStore,
    device_id: str,
    st_ms: int,
    wk_ms: int,
    v6_hf: dict[str, Any],
) -> bool:
    """Return True when minute HR or high-SQI v6 IBI coverage suffices for physiological stage decoding."""
    span_min = max(0, int(round((wk_ms - st_ms) / 60_000.0)))
    if span_min < 25:
        return False
    act_rows, _ = store.get_activity_window(device_id, st_ms, wk_ms)
    st_m, wk_m = st_ms // 60_000, wk_ms // 60_000
    hr_act_cov = sum(1 for r in act_rows if r.get("heart_rate") and 35 <= int(r["heart_rate"]) <= 140)
    ibi_sqi_cov = sum(
        1
        for m, v in (v6_hf.get("ibiByMin") or {}).items()
        if st_m <= m < wk_m and float(v.get("sqi", 1.0)) >= 0.35
    )
    return hr_act_cov >= max(15, int(span_min * 0.45)) or ibi_sqi_cov >= max(15, int(span_min * 0.30))


def _v6_arrived_after_calibration(
    v6_hf: dict[str, Any],
    created_ts: float,
    start_ms: int,
    wake_ms: int,
) -> bool:
    """Return True when an overlapping v6 high-frequency file arrived after the session was calibrated."""
    latest_mtime = v6_hf.get("latestFileMtime")
    if latest_mtime is None or created_ts <= 0.0:
        return False
    if not (created_ts + 2.0 < float(latest_mtime) <= time.time() + 5.0):
        return False
    st_m, wk_m = start_ms // 60_000, wake_ms // 60_000
    ibi_cov = sum(
        1 for m, v in (v6_hf.get("ibiByMin") or {}).items() if st_m <= m < wk_m and float(v.get("sqi", 1.0)) >= 0.35
    )
    mot_cov = sum(1 for m in (v6_hf.get("motion1hzByMin") or {}) if st_m <= m < wk_m)
    return ibi_cov >= 15 or mot_cov >= 30


def _maybe_recalibrate_algo_session(
    store: HealthRawStore,
    device_id: str,
    *,
    tz: ZoneInfo,
    eff_raw_bin_dir: Path,
    cur_st: int,
    cur_wk: int,
) -> dict[str, Any] | None:
    """Re-evaluate an `algo_calibrated` session from its raw baseline when late screen or v6 evidence arrives."""
    base = _find_active_algo_calibration_baseline(store, device_id, cur_st, cur_wk)
    if base is None:
        return None
    orig_st, orig_wk = int(base["orig_start"]), int(base["orig_wake"])
    v6_hf = load_v6_highfreq_for_window(eff_raw_bin_dir, orig_st - 5400_000, orig_wk + 3600_000)
    if not _has_sufficient_cardiac_coverage(store, device_id, orig_st, orig_wk, v6_hf):
        return None
    timeline_dir = store.db_path.parent
    screen_off_ms = _last_phone_screen_off_before(timeline_dir, orig_st - 90 * 60_000, orig_st)
    screen_on_ms = _first_phone_screen_on_after(timeline_dir, orig_wk, orig_wk + 60 * 60_000)
    wake_trim = _sustained_pre_wake_screen_on(timeline_dir, orig_st, orig_wk)
    det = detect_calibrated_boundaries(
        store,
        device_id,
        raw_start_ms=orig_st,
        raw_wake_ms=orig_wk,
        v6_highfreq=v6_hf,
        phone_screen_off_ms=screen_off_ms,
        phone_screen_on_ms=screen_on_ms,
        phone_screen_wake_trim_ms=wake_trim[0] if wake_trim else None,
        phone_screen_wake_trim_paired=wake_trim[1] if wake_trim else True,
    )
    new_st, new_wk = int(det["startTsMs"]), int(det["wakeupTsMs"])
    bounds_changed = abs(new_st - cur_st) >= 3 * 60_000 or abs(new_wk - cur_wk) >= 3 * 60_000
    v6_fresh = _v6_arrived_after_calibration(v6_hf, float(base["created_ts"]), new_st, new_wk)
    if not bounds_changed and not v6_fresh:
        return None
    store.revert_sleep_calibration(device_id, int(base["cal_id"]))
    return apply_sleep_calibration(
        store,
        device_id,
        tz=tz,
        raw_start_ts_ms=orig_st,
        mode="auto",
        raw_bin_dir=eff_raw_bin_dir,
        source_label="algo_calibrated",
        prefer_self_algorithm=True,
    )


def auto_calibrate_recent_sleep_sessions(
    store: HealthRawStore,
    device_id: str,
    *,
    tz: ZoneInfo,
    raw_bin_dir: Path | str | None = None,
    lookback_hours: float = 36.0,
    settle_min: int = 5,
    now_ms: int | None = None,
    allow_recalibrate_algo: bool = True,
) -> list[dict[str, Any]]:
    """Automatically run our PSG-calibrated HMM + 1 Hz + 10 ms IBI sleep engine on newly ingested raw sessions.

    - Never overwrites existing `manual_calibrated` sessions.
    - When `allow_recalibrate_algo=True`, re-evaluates recent `algo_calibrated` sessions from their
      lossless pre-calibration firmware baseline if late-arriving phone screen events change boundaries
      by >= 3 min or a newer `SleepDetails v6` high-frequency archive arrives.
    - Waits until `wakeup_ts_ms` is at least `settle_min` in the past and sufficient minute activity
      or `SleepDetails v6` high-frequency evidence is present in the store.
    - Always snapshots pre-calibration state into `sleep_calibration_history` (lossless rollback) and
      preserves original `client_record_id` so Android Health Connect updates in-place with zero duplicates.
    """
    cur_ms = int(datetime.now(timezone.utc).timestamp() * 1000) if now_ms is None else int(now_ms)
    since_ms = cur_ms - int(float(lookback_hours) * 3600_000)
    settle_cutoff_ms = cur_ms - max(0, int(settle_min)) * 60_000
    excluded_sources = ("manual_calibrated",) if allow_recalibrate_algo else ("manual_calibrated", "algo_calibrated")
    placeholders = ",".join("?" for _ in excluded_sources)

    with store.connect() as conn:
        candidates = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT start_ts_ms, wakeup_ts_ms, total_min, source
                FROM sleep_sessions
                WHERE device_id = ?
                  AND COALESCE(wakeup_ts_ms, start_ts_ms) >= ?
                  AND COALESCE(wakeup_ts_ms, start_ts_ms) <= ?
                  AND source NOT IN ({placeholders})
                ORDER BY start_ts_ms ASC
                """,
                (device_id, since_ms, settle_cutoff_ms, *excluded_sources),
            ).fetchall()
        ]

    eff_raw_bin_dir = Path(raw_bin_dir) if raw_bin_dir else (store.db_path.parent / "raw_bin")
    results: list[dict[str, Any]] = []
    for cand in candidates:
        st_ms = int(cand["start_ts_ms"])
        wk_ms = int(cand["wakeup_ts_ms"] or (st_ms + int(cand.get("total_min") or 0) * 60_000))
        try:
            if str(cand.get("source") or "") == "algo_calibrated":
                recal = _maybe_recalibrate_algo_session(
                    store, device_id, tz=tz, eff_raw_bin_dir=eff_raw_bin_dir, cur_st=st_ms, cur_wk=wk_ms
                )
                if recal is not None:
                    results.append(recal)
                continue
            v6_hf = load_v6_highfreq_for_window(eff_raw_bin_dir, st_ms, wk_ms)
            if not _has_sufficient_cardiac_coverage(store, device_id, st_ms, wk_ms, v6_hf):
                continue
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
        except (sqlite3.Error, OSError, ValueError, KeyError, TypeError) as exc:
            logger.debug("Skipping sleep calibration session: %s", exc)
            continue
    return results
