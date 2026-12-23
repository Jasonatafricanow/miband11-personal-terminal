"""Mobile Bridge (Stage 2A/2B) for Native Android App (HomeHub-Android / vivo X Fold5).

Provides NAS-side APIs backing the dual-copy architecture (NAS sovereign archive +
Android Health Connect) and the minimal Kotlin BT Classic SPP transparent bridge:
1. Incremental Health Connect delta export (`export_health_connect_delta`)
2. Raw MiWear `.bin` uplink ingestion (`ingest_mobile_raw_bins`)
3. RPK command proxy reusing 100% of `daemon.handle_rpk_command` (`proxy_mobile_rpk_command`)
4. Mobile BT host heartbeat & pending command outbox (`record_mobile_heartbeat_and_poll_outbox`)
5. Low-power phone context events + 7-source fused daily timeline (`build_day_activity_timeline`)
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import http.client
import json
import logging
import shutil
import sqlite3
import struct
import threading
import time
import urllib.error
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .band_bridge import (
    build_band_summary,
    fetch_health_connect_nutrition_bundle,
    load_water_daily_summary,
    load_water_events,
    load_water_state,
    resolve_sleep_cycle,
    sync_water_state_cycle,
)
from .config import Config
from .config import read_json_dict as _read_json
from .config import write_json_atomic as _atomic_write_json
from .daemon import (
    HEALTH_PKG,
    WORKBENCH_PKG,
    AutoPushCoordinator,
    AutoPushStateStore,
    content_hash,
    handle_rpk_command,
)
from .desk_coach import DeskCoach, FocusSessionStore, load_pc_presence
from .football_store import FootballStore
from .mobile_timeline import (
    MOBILE_TIMELINE_FILE as MOBILE_TIMELINE_FILE,
)
from .mobile_timeline import (
    _cluster_meals_for_day as _cluster_meals_for_day,
)
from .mobile_timeline import (
    _load_hr_alerts_window as _load_hr_alerts_window,
)
from .mobile_timeline import (
    _load_mobile_events_window as _load_mobile_events_window,
)
from .mobile_timeline import (
    _subtract_intervals as _subtract_intervals,
)
from .mobile_timeline import (
    append_mobile_timeline_events as append_mobile_timeline_events,
)
from .mobile_timeline import (
    build_day_activity_timeline as build_day_activity_timeline,
)
from .raw_store import HealthRawStore
from .sleep_calibrator import auto_calibrate_recent_sleep_sessions
from .webhook_pusher import push_days_to_nutrition
from .workbench_bridge import build_workbench_summary
from .xiaomi_health import (
    ActivityFileId,
    commit_parsed_files,
    parse_activity_file,
    save_raw_activity_bin,
)
from .xiaomi_proto import RpkAppRef

logger = logging.getLogger("miband_sync.mobile_bridge")

MOBILE_HOST_FILE = "mobile_host_state.json"
MOBILE_OUTBOX_FILE = "mobile_outbox.json"
MOBILE_CMD_RESULTS_FILE = "mobile_cmd_results.json"
BATTERY_HISTORY_FILE = "battery_history.jsonl"

_OTA_CMD_TYPES = {"install_rpk", "install_watchface", "raw_command"}
_LAST_WB_WARN_BY_URL: dict[str, float] = {}
_WB_WARN_LOCK = threading.Lock()


def _sanitize_url_for_log(raw_url: str) -> str:
    try:
        u = urlsplit(str(raw_url or "").strip())
        if u.scheme and u.hostname:
            host = f"[{u.hostname}]" if ":" in u.hostname else u.hostname
            port_s = f":{u.port}" if u.port else ""
            clean_path = (u.path or "").split(";", 1)[0]
            return f"{u.scheme}://{host}{port_s}{clean_path}"
    except (ValueError, TypeError):
        pass
    return "<configured>"


def _parse_semver_tuple(ver: str) -> tuple[int, ...]:
    parts: list[int] = []
    for seg in str(ver or "").strip().split("."):
        digits = "".join(ch for ch in seg if ch.isdigit())
        if digits:
            parts.append(int(digits))
    return tuple(parts)


def _supports_ota_commands(app_version: str) -> bool:
    vt = _parse_semver_tuple(app_version)
    return len(vt) >= 3 and vt >= (1, 4, 4)


def enqueue_mobile_outbox_command(data_dir: Path, command: dict[str, Any]) -> dict[str, Any]:
    """Atomically append a NAS-originated command into `mobile_outbox.json` for phone SPPv2 delivery."""
    path = Path(data_dir) / MOBILE_OUTBOX_FILE
    existing = _read_json(path)
    items = existing.get("commands") if isinstance(existing.get("commands"), list) else []
    cmd = dict(command)
    cmd.setdefault("queuedAt", round(time.time(), 1))
    items.append(cmd)
    items = items[-25:]
    _atomic_write_json(path, {"commands": items})
    return {"ok": True, "queued": cmd, "pendingCount": len(items)}


def pop_mobile_outbox_commands(data_dir: Path, *, app_version: str = "") -> list[dict[str, Any]]:
    """Atomically pop queued commands from `mobile_outbox.json` supported by `app_version`."""
    path = Path(data_dir) / MOBILE_OUTBOX_FILE
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return []
    items = raw if isinstance(raw, list) else (raw.get("commands") if isinstance(raw, dict) else None)
    if not isinstance(items, list) or not items:
        return []

    can_ota = _supports_ota_commands(app_version)
    dispatch: list[dict[str, Any]] = []
    keep: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        ctype = str(item.get("type") or "").strip().lower()
        if ctype in _OTA_CMD_TYPES and not can_ota:
            keep.append(item)
        else:
            dispatch.append(item)

    if dispatch:
        if keep:
            _atomic_write_json(path, {"commands": keep})
        else:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                _atomic_write_json(path, {"commands": []})
    return dispatch


def read_mobile_artifact_json(config: Config, filename: str) -> dict[str, Any]:
    """Read an `.rpk` or `.face` artifact from `data_dir/rpk/` as base64 JSON for phone OTA."""
    clean = Path(str(filename or "").strip()).name
    if not clean or clean != str(filename or "").strip() or Path(clean).suffix.lower() not in (".rpk", ".face", ".bin"):
        return {"ok": False, "error": "invalid artifact filename"}
    path = config.data_dir / "rpk" / clean
    if not path.is_file():
        return {"ok": False, "error": f"artifact not found: {clean}"}
    raw = path.read_bytes()
    if len(raw) > 4 * 1024 * 1024:
        return {"ok": False, "error": "artifact exceeds 4MB safety limit"}
    return {
        "ok": True,
        "filename": clean,
        "size": len(raw),
        "md5Hex": hashlib.md5(raw).hexdigest(),
        "dataB64": base64.b64encode(raw).decode("ascii"),
    }


def record_mobile_command_result(config: Config, payload: dict[str, Any]) -> dict[str, Any]:
    """Persist execution results from phone-bridge OTA / raw protobuf RPC commands."""
    path = config.data_dir / MOBILE_CMD_RESULTS_FILE
    existing = _read_json(path)
    results = existing.get("results") if isinstance(existing.get("results"), list) else []
    rec = {
        "ts": round(time.time(), 1),
        "id": str(payload.get("id") or "")[:64],
        "type": str(payload.get("type") or "")[:32],
        "ok": bool(payload.get("ok", False)),
        "replyB64": str(payload.get("replyB64") or "")[:32768],
        "detail": str(payload.get("detail") or "")[:512],
        "error": str(payload.get("error") or "")[:512],
    }
    results.append(rec)
    results = results[-50:]
    _atomic_write_json(path, {"results": results})
    return {"ok": True, "recorded": rec["id"], "count": len(results)}


def load_mobile_host_state(data_dir: Path, *, max_age_sec: int = 300) -> dict[str, Any] | None:
    raw = _read_json(Path(data_dir) / MOBILE_HOST_FILE)
    if not raw:
        return None
    ts = float(raw.get("ts") or 0.0)
    age = time.time() - ts
    out = dict(raw)
    out["ageSec"] = round(max(0.0, age), 1)
    out["fresh"] = bool(-60 <= age <= max_age_sec)
    return out


def compute_personal_hrr(hr_bpm: float, rhr_bpm: float, hr_max_bpm: float = 190.0) -> float:
    """Karvonen Heart Rate Reserve fraction: (HR - RHR) / (HR_max - RHR)."""
    rhr = max(35.0, min(105.0, float(rhr_bpm)))
    hmax = max(rhr + 50.0, min(220.0, float(hr_max_bpm)))
    return (float(hr_bpm) - rhr) / (hmax - rhr)


def resolve_personal_hrr_baseline(
    store: HealthRawStore | None,
    device_id: str = "",
    *,
    fallback_rhr: int | None = None,
    default_hr_max: int = 190,
) -> tuple[float, float]:
    """Return `(rhr_bpm, hr_max_bpm)` from recent 14-day RHR median and observed peak sport HR."""
    rhr_vals: list[float] = []
    obs_max_hr = 0
    if store is not None and device_id:
        try:
            with store.connect() as conn:
                rows = conn.execute(
                    """
                    SELECT hr_resting FROM daily_summaries
                    WHERE device_id = ? AND hr_resting BETWEEN 35 AND 105
                      AND source NOT LIKE 'archive_%'
                    ORDER BY day_date DESC LIMIT 14
                    """,
                    (device_id,),
                ).fetchall()
                if not rows:
                    rows = conn.execute(
                        """
                        SELECT hr_resting FROM daily_summaries
                        WHERE device_id = ? AND hr_resting BETWEEN 35 AND 105
                        ORDER BY day_date DESC LIMIT 14
                        """,
                        (device_id,),
                    ).fetchall()
                rhr_vals = [float(r[0]) for r in rows if r and r[0]]
                row_max = conn.execute(
                    """
                    SELECT MAX(hr_max) FROM sport_workouts
                    WHERE device_id = ? AND hr_max BETWEEN 150 AND 215
                    """,
                    (device_id,),
                ).fetchone()
                if row_max and row_max[0]:
                    obs_max_hr = int(row_max[0])
        except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
            logger.warning("resolve_personal_hrr_baseline query failed: %s", exc)
    if rhr_vals:
        rhr_vals.sort()
        mid = len(rhr_vals) // 2
        rhr_bpm = rhr_vals[mid] if len(rhr_vals) % 2 == 1 else (rhr_vals[mid - 1] + rhr_vals[mid]) / 2.0
    elif fallback_rhr and 35 <= int(fallback_rhr) <= 105:
        rhr_bpm = float(fallback_rhr)
    else:
        rhr_bpm = 62.0
    hr_max_bpm = float(max(int(default_hr_max or 190), obs_max_hr, int(rhr_bpm) + 60))
    hr_max_bpm = min(215.0, hr_max_bpm)
    return round(rhr_bpm, 1), round(hr_max_bpm, 1)


def extract_phone_activity_intervals(
    mob_events: list[dict[str, Any]],
    *,
    end_cap_ms: int,
    max_open_ms: int = 90 * 60_000,
) -> list[dict[str, Any]]:
    """Pair hardware ActivityRecognition enter/exit events into clean `[startTsMs, endTsMs]` intervals."""
    motion_set = {"ON_BICYCLE", "WALKING", "RUNNING", "IN_VEHICLE"}
    ordered = sorted(mob_events or [], key=lambda e: int(e.get("tsMs") or 0))
    intervals: list[dict[str, Any]] = []
    open_act: str = ""
    open_ts: int = 0

    def _close(ts_end: int) -> None:
        nonlocal open_act, open_ts
        if open_act and open_ts > 0 and ts_end > open_ts + 60_000:
            intervals.append(
                {
                    "startTsMs": open_ts,
                    "endTsMs": min(ts_end, open_ts + max_open_ms),
                    "activity": open_act,
                }
            )
        open_act = ""
        open_ts = 0

    for ev in ordered:
        k = str(ev.get("kind") or "")
        ts = int(ev.get("tsMs") or 0)
        act = str(ev.get("activity") or "").strip().upper()
        if ts <= 0:
            continue
        if k == "activity":
            if act == "STILL":
                _close(ts)
            elif act in motion_set:
                if open_act == act:
                    continue
                _close(ts)
                open_act = act
                open_ts = ts
        elif k == "activity_exit":
            if not act or act == open_act:
                _close(ts)

    if open_act and open_ts > 0 and end_cap_ms > open_ts + 60_000:
        _close(end_cap_ms)
    return intervals


def detect_auto_workouts(
    act_rows: list[dict[str, Any]],
    *,
    blocked_ranges: list[tuple[int, int]] | None = None,
    post_workout_ends_ms: list[int] | None = None,
    phone_activity_intervals: list[dict[str, Any]] | None = None,
    rhr_bpm: float = 62.0,
    hr_max_bpm: float = 190.0,
    now_ms: int | None = None,
    settled_only: bool = False,
    settle_margin_ms: int = 10 * 60_000,
) -> list[dict[str, Any]]:
    """Zero-band-battery backend auto-workout detector fusing personal %HRR + band motion + phone ActivityRecognition.

    Distinguishes:
    - `biking`: phone `ON_BICYCLE` + sustained personal cardiovascular effort (`%HRR >= 0.28`), even with 0 band steps.
    - `running`: high step cadence (`>= 130` or `>= 110` with `%HRR >= 0.48` / phone `RUNNING`).
    - `walking`: sustained brisk walking (`>= 12 min`, `>= 900` steps, cadence `>= 75`, `%HRR >= 0.30` or phone `WALKING`).
    - `strength_training`: low-cadence (`< 45 spm`) elevated `%HRR` sets with real wrist motion
      (`raw_intensity >= 1` or `steps >= 8`, `active >= 4 min`, `dur >= 5 min`, `peak %HRR >= 0.46`,
      `active avg %HRR >= 0.42`, allowing up to 3-min inter-set rest gaps) strictly outside
      `IN_VEHICLE` and `ON_BICYCLE` intervals, with a 15-min post-workout EPOC recovery guard.
    """
    blocks = list(blocked_ranges or [])
    workout_ends = [int(t) for t in (post_workout_ends_ms or []) if int(t) > 0]
    pa_intervals = list(phone_activity_intervals or [])
    rows_sorted = sorted(act_rows or [], key=lambda r: int(r.get("ts_ms") or 0))
    if not rows_sorted:
        return []

    def _overlaps(a: int, b: int, ranges: list[tuple[int, int]], pad_ms: int = 0) -> bool:
        return any(a <= (rb + pad_ms) and b >= (ra - pad_ms) for ra, rb in ranges)

    def _is_blocked_min(ts_ms: int) -> bool:
        return any(ra <= ts_ms < rb for ra, rb in blocks)

    def _phone_overlap_frac(a: int, b: int, target_act: str) -> float:
        span = max(1, b - a)
        ov = 0
        for iv in pa_intervals:
            if iv.get("activity") != target_act:
                continue
            ia = max(a, int(iv["startTsMs"]))
            ib = min(b, int(iv["endTsMs"]))
            if ib > ia:
                ov += ib - ia
        return ov / float(span)

    vehicle_ranges = [
        (int(iv["startTsMs"]), int(iv["endTsMs"]))
        for iv in pa_intervals
        if iv.get("activity") == "IN_VEHICLE"
    ]

    detected: list[dict[str, Any]] = []

    # Path A: Phone hardware ActivityRecognition `ON_BICYCLE` + Band %HRR verification
    for iv in pa_intervals:
        if iv.get("activity") != "ON_BICYCLE":
            continue
        ca = int(iv["startTsMs"])
        cb = int(iv["endTsMs"])
        dur_min = int(round((cb - ca) / 60_000.0))
        if dur_min < 6 or _overlaps(ca, cb, blocks, pad_ms=2 * 60_000):
            continue
        if settled_only and now_ms is not None and cb > (now_ms - settle_margin_ms):
            continue
        sub = [r for r in rows_sorted if ca <= int(r.get("ts_ms") or 0) < cb]
        hrs = [int(r["heart_rate"]) for r in sub if r.get("heart_rate") and int(r["heart_rate"]) > 0]
        if len(hrs) < 3:
            continue
        avg_hr = sum(hrs) / float(len(hrs))
        max_hr = max(hrs)
        avg_hrr = compute_personal_hrr(avg_hr, rhr_bpm, hr_max_bpm)
        peak_hrr = compute_personal_hrr(max_hr, rhr_bpm, hr_max_bpm)
        if avg_hrr < 0.28 and peak_hrr < 0.38:
            continue
        tot_steps = sum(int(r.get("steps") or 0) for r in sub)
        kcal = sum(int(r.get("active_calories") or 0) for r in sub)
        dist_m = sum(int(r.get("distance_cm") or 0) for r in sub) // 100
        detected.append(
            {
                "recordId": f"miband11:auto:biking:{ca}",
                "exerciseType": "biking",
                "title": f"自动识别 · 骑行 ({dur_min}分 · 均心率 {int(round(avg_hr))})",
                "notes": f"均心率 {int(round(avg_hr))} / 峰值 {max_hr} bpm · {int(round(avg_hrr * 100))}% HRR · 手机骑行融合",
                "startTsMs": ca,
                "endTsMs": cb,
                "durationMin": dur_min,
                "durationSec": max(60, (cb - ca) // 1000),
                "steps": tot_steps,
                "distanceM": dist_m if dist_m >= 100 else None,
                "calories": kcal if kcal > 0 else None,
                "avgHr": int(round(avg_hr)),
                "maxHr": max_hr,
                "avgHrrPct": round(avg_hrr * 100.0, 1),
                "peakHrrPct": round(peak_hrr * 100.0, 1),
                "maxSpeedKmh": None,
                "source": "auto_detected",
                "autoDetected": True,
            }
        )
        blocks.append((ca, cb))
        workout_ends.append(cb)

    # Path B: Band personal %HRR + step cadence + raw_intensity (with 3-min inter-set rest tolerance)
    def _is_exercise_min(r: dict[str, Any]) -> bool:
        ts_m = int(r.get("ts_ms") or 0)
        if _is_blocked_min(ts_m) or _overlaps(ts_m, ts_m + 60_000, vehicle_ranges):
            return False
        st_m = int(r.get("steps") or 0)
        hr_m = int(r.get("heart_rate") or 0)
        inten_m = int(r.get("raw_intensity") or 0)
        if st_m >= 65:
            return True
        if hr_m <= 0:
            return False
        hrr_m = compute_personal_hrr(hr_m, rhr_bpm, hr_max_bpm)
        # Require actual wrist motion or steps so motionless elevated HR (post-cardio recovery, hot shower, stress)
        # never masquerades as strength training.
        return hrr_m >= 0.42 and (inten_m >= 1 or st_m >= 8)

    ex_runs: list[list[dict[str, Any]]] = []
    cur_run: list[dict[str, Any]] = []
    for r in rows_sorted:
        if _is_exercise_min(r):
            ts_m = int(r.get("ts_ms") or 0)
            # Allow up to 3-minute inter-set rest gap (<= 4 min timestamp delta between active minutes)
            if not cur_run or (ts_m - int(cur_run[-1]["ts_ms"])) <= 4 * 60_000:
                cur_run.append(r)
            else:
                ex_runs.append(cur_run)
                cur_run = [r]
    if cur_run:
        ex_runs.append(cur_run)

    for run in ex_runs:
        active_min = len(run)
        if active_min < 4:
            continue
        r_start = int(run[0]["ts_ms"])
        r_end = int(run[-1]["ts_ms"]) + 60_000
        dur_min = max(1, int(round((r_end - r_start) / 60_000.0)))
        if dur_min < 5:
            continue
        if _overlaps(r_start, r_end, blocks, pad_ms=0):
            continue
        if settled_only and now_ms is not None and r_end > (now_ms - settle_margin_ms):
            continue

        span_rows = [r for r in rows_sorted if r_start <= int(r.get("ts_ms") or 0) < r_end]
        tot_steps = sum(int(x.get("steps") or 0) for x in span_rows)
        avg_cadence = tot_steps / float(dur_min)
        hrs_all = [int(x["heart_rate"]) for x in span_rows if x.get("heart_rate") and int(x["heart_rate"]) > 0]
        hrs_act = [int(x["heart_rate"]) for x in run if x.get("heart_rate") and int(x["heart_rate"]) > 0]
        if not hrs_all:
            continue
        avg_hr = sum(hrs_all) / float(len(hrs_all))
        active_avg_hr = (sum(hrs_act) / float(len(hrs_act))) if hrs_act else avg_hr
        max_hr = max(hrs_all)
        avg_hrr = compute_personal_hrr(avg_hr, rhr_bpm, hr_max_bpm)
        active_avg_hrr = compute_personal_hrr(active_avg_hr, rhr_bpm, hr_max_bpm)
        peak_hrr = compute_personal_hrr(max_hr, rhr_bpm, hr_max_bpm)
        dist_m = sum(int(x.get("distance_cm") or 0) for x in span_rows) // 100
        kcal = sum(int(x.get("active_calories") or 0) for x in span_rows)

        phone_veh = _phone_overlap_frac(r_start, r_end, "IN_VEHICLE") >= 0.4
        phone_bike = _phone_overlap_frac(r_start, r_end, "ON_BICYCLE") >= 0.35
        phone_run = _phone_overlap_frac(r_start, r_end, "RUNNING") >= 0.30
        phone_walk = _phone_overlap_frac(r_start, r_end, "WALKING") >= 0.30
        if phone_veh:
            continue

        auto_ex_type = ""
        auto_title = ""
        if phone_bike and (avg_hrr >= 0.28 or peak_hrr >= 0.38):
            auto_ex_type = "biking"
            auto_title = f"自动识别 · 骑行 ({dur_min}分 · 均心率 {int(round(avg_hr))})"
        elif dur_min >= 8 and tot_steps >= 900 and (
            avg_cadence >= 130 or (avg_cadence >= 110 and (avg_hrr >= 0.48 or phone_run))
        ):
            auto_ex_type = "running"
            auto_title = f"自动识别 · 跑步 ({dur_min}分 · {tot_steps}步)"
        elif dur_min >= 12 and tot_steps >= 900 and avg_cadence >= 75 and (avg_hrr >= 0.30 or phone_walk):
            auto_ex_type = "walking"
            auto_title = f"自动识别 · 快走有氧 ({dur_min}分 · {tot_steps}步)"
        elif (
            active_min >= 4
            and dur_min >= 5
            and avg_cadence < 45
            and active_avg_hrr >= 0.42
            and peak_hrr >= 0.46
        ):
            in_post_workout_recovery = any(-60_000 <= (r_start - w_end) <= 15 * 60_000 for w_end in workout_ends)
            avg_act_inten = sum(int(x.get("raw_intensity") or 0) for x in run) / float(len(run))
            if not in_post_workout_recovery or (active_min >= 5 and avg_act_inten >= 2.0 and kcal >= 10):
                auto_ex_type = "strength_training"
                auto_title = f"自动识别 · 力量/无氧 ({dur_min}分 · 均心率 {int(round(avg_hr))})"

        if auto_ex_type:
            note_parts = [f"均心率 {int(round(avg_hr))} / 峰值 {max_hr} bpm", f"{int(round(avg_hrr * 100))}% HRR"]
            if dist_m >= 100:
                note_parts.append(f"{dist_m / 1000.0:.2f}km")
            if tot_steps >= 100:
                note_parts.append(f"{tot_steps}步")
            note_parts.append("后台算法识别")
            detected.append(
                {
                    "recordId": f"miband11:auto:{auto_ex_type}:{r_start}",
                    "exerciseType": auto_ex_type,
                    "title": auto_title,
                    "notes": " · ".join(note_parts),
                    "startTsMs": r_start,
                    "endTsMs": r_end,
                    "durationMin": dur_min,
                    "durationSec": max(60, (r_end - r_start) // 1000),
                    "steps": tot_steps,
                    "distanceM": dist_m if dist_m >= 100 else None,
                    "calories": kcal if kcal > 0 else None,
                    "avgHr": int(round(avg_hr)),
                    "maxHr": max_hr,
                    "avgHrrPct": round(avg_hrr * 100.0, 1),
                    "peakHrrPct": round(peak_hrr * 100.0, 1),
                    "maxSpeedKmh": None,
                    "source": "auto_detected",
                    "autoDetected": True,
                }
            )
            blocks.append((r_start, r_end))
            if auto_ex_type in ("biking", "running", "walking"):
                workout_ends.append(r_end)

    detected.sort(key=lambda x: x["startTsMs"])
    return detected


def load_workouts_for_export(
    data_dir: Path,
    *,
    since_ms: int = 0,
    store: HealthRawStore | None = None,
    device_id: str = "",
    include_auto_detected: bool = False,
    hr_max_bpm: int = 190,
    now_ms: int | None = None,
) -> list[dict[str, Any]]:
    """Collect structured workouts: Mi Band 11 native `sport_workouts` + Kettlebell + Football."""
    out: list[dict[str, Any]] = []
    native_soccer_ranges: list[tuple[int, int]] = []
    recent_workout_ends_ms: list[int] = []
    recovery_lookback_ms = max(0, int(since_ms) - 15 * 60_000)

    # 0. Live `sport_workouts` (Mi Band 11 + live Garmin 935 FIT + merged multi-device workouts)
    if store is not None and device_id:
        try:
            for sw in store.list_sport_workouts(
                device_id, since_ms=recovery_lookback_ms, limit=100, exclude_archive=True
            ):
                st_ms = int(sw["start_ts_ms"])
                en_ms = int(sw["end_ts_ms"])
                if en_ms <= st_ms or en_ms < recovery_lookback_ms:
                    continue
                if str(sw.get("source") or "").startswith("archive_"):
                    continue
                recent_workout_ends_ms.append(en_ms)
                if en_ms <= since_ms:
                    continue
                ex_type = str(sw.get("exercise_type") or "exercise_other")
                if ex_type == "soccer":
                    native_soccer_ranges.append((st_ms, en_ms))
                note_parts: list[str] = []
                if sw.get("distance_m"):
                    note_parts.append(f"{int(sw['distance_m']) / 1000.0:.2f}km")
                if sw.get("calories"):
                    note_parts.append(f"{int(sw['calories'])}kcal")
                if sw.get("hr_avg"):
                    hr_s = f"心率 {int(sw['hr_avg'])}"
                    if sw.get("hr_max"):
                        hr_s += f"/{int(sw['hr_max'])}"
                    note_parts.append(hr_s)
                if sw.get("training_effect_aerobic"):
                    note_parts.append(f"有氧TE {sw['training_effect_aerobic']}")
                if sw.get("has_gps"):
                    note_parts.append("GPS")
                out.append(
                    {
                        "recordId": f"miband11:sport:{st_ms}",
                        "exerciseType": ex_type,
                        "title": str(sw.get("title") or "运动训练"),
                        "notes": " · ".join(note_parts),
                        "startTsMs": st_ms,
                        "endTsMs": en_ms,
                        "durationSec": max(1, int(sw.get("duration_sec") or ((en_ms - st_ms) // 1000))),
                        "distanceM": int(sw["distance_m"]) if sw.get("distance_m") else None,
                        "calories": int(sw["calories"]) if sw.get("calories") else None,
                        "avgHr": int(sw["hr_avg"]) if sw.get("hr_avg") else None,
                        "maxHr": int(sw["hr_max"]) if sw.get("hr_max") else None,
                        "maxSpeedKmh": round(float(sw["speed_max_kmh"]), 1) if sw.get("speed_max_kmh") else None,
                        "hasGps": bool(sw.get("has_gps")),
                        "gpxPath": sw.get("gpx_path"),
                        "source": str(sw.get("source") or "band_sport"),
                    }
                )
        except (sqlite3.Error, OSError, ValueError, TypeError, KeyError) as exc:
            logger.debug("Skipping native sport_workouts export: %s", exc)

    # 1. Kettlebell strength sessions from focus_state.json
    focus_raw = _read_json(Path(data_dir) / "focus_state.json")
    for item in focus_raw.get("kbHistory") or []:
        if not isinstance(item, dict):
            continue
        end_ts = float(item.get("ts") or 0.0)
        dur_sec = max(15, int(item.get("durationSec") or 120))
        if end_ts <= 1_700_000_000:
            continue
        end_ms = int(round(end_ts * 1000))
        start_ms = max(0, end_ms - dur_sec * 1000)
        if end_ms < recovery_lookback_ms:
            continue
        recent_workout_ends_ms.append(end_ms)
        if end_ms <= since_ms:
            continue
        reps = int(item.get("reps") or 0)
        w_kg = int(item.get("weightKg") or 16)
        vol = int(item.get("volumeKg") or (reps * w_kg))
        out.append(
            {
                "recordId": f"miband11:kb:{start_ms}",
                "exerciseType": "strength_training",
                "title": f"壶铃力量训练 ({w_kg}kg)",
                "notes": f"{reps}次 · {w_kg}kg · 总容量 {vol}kg",
                "startTsMs": start_ms,
                "endTsMs": end_ms,
                "durationSec": dur_sec,
                "distanceM": None,
                "avgHr": None,
                "maxSpeedKmh": None,
                "source": "band_focus_kb",
            }
        )

    # 2. Football matches from football.db (if present)
    fb_db = Path(data_dir) / "football.db"
    if fb_db.is_file():
        try:
            fb = FootballStore(fb_db)
            for m in fb.list_matches(limit=30):
                st_ms = int(m.get("start_ts_ms") or 0)
                en_ms = int(m.get("end_ts_ms") or 0)
                if st_ms <= 0 or en_ms <= st_ms or en_ms < recovery_lookback_ms:
                    continue
                recent_workout_ends_ms.append(en_ms)
                if en_ms <= since_ms:
                    continue
                # Deduplicate if already covered by an overlapping native band soccer workout (±10 min)
                if any(st_ms <= b + 600_000 and en_ms >= a - 600_000 for a, b in native_soccer_ranges):
                    continue
                sid = str(m.get("session_id") or st_ms)
                dist_km = m.get("dist_km")
                dist_m = int(round(float(dist_km) * 1000)) if dist_km is not None and float(dist_km) > 0 else None
                out.append(
                    {
                        "recordId": f"miband11:football:{sid}",
                        "exerciseType": "soccer",
                        "title": str(m.get("title") or "足球比赛"),
                        "notes": str(m.get("summary") or "")[:160],
                        "startTsMs": st_ms,
                        "endTsMs": en_ms,
                        "durationSec": max(60, (en_ms - st_ms) // 1000),
                        "distanceM": dist_m,
                        "avgHr": int(m["avg_hr"]) if m.get("avg_hr") else None,
                        "maxSpeedKmh": round(float(m["max_spd_kmh"]), 1) if m.get("max_spd_kmh") else None,
                        "source": str(m.get("source") or "football_store"),
                    }
                )
        except (sqlite3.Error, OSError, ValueError, TypeError, KeyError) as exc:
            logger.debug("Skipping football workouts export: %s", exc)

    # 3. Settled backend %HRR auto-detected workouts (strictly deduplicated against native/manual workouts,
    # sleep, breathing, HR alerts, and car driving) -> synced directly to Health Connect ExerciseSessionRecord.
    if include_auto_detected and store is not None and device_id:
        try:
            cur_now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
            auto_since_ms = max(int(since_ms), cur_now_ms - 7 * 86400 * 1000)
            # Include a 2-hour pre-cutoff activity lookback so unrecorded auto-detected cardio workouts
            # ending right before `since_ms` still feed the 15-min post-workout recovery guard.
            auto_lookback_ms = max(0, auto_since_ms - 2 * 3600_000)
            act_rows, day_rhr = store.get_activity_window(device_id, auto_lookback_ms, cur_now_ms)
            if act_rows:
                rhr_bpm, eff_hr_max = resolve_personal_hrr_baseline(
                    store, device_id, fallback_rhr=day_rhr, default_hr_max=hr_max_bpm
                )
                # Keep exact recorded workout spans (detect_auto_workouts already enforces 2-min overlap
                # padding + 15-min post_workout_ends_ms recovery guard), matching build_day_activity_timeline.
                blockers: list[tuple[int, int]] = [(int(w["startTsMs"]), int(w["endTsMs"])) for w in out]
                for ep in store.list_merged_sleep_episodes(device_id, limit_rows=80):
                    st_s = int(ep.get("start_ts_ms") or 0)
                    en_s = int(ep.get("wakeup_ts_ms") or ep.get("end_ts_ms") or 0)
                    if en_s > st_s and en_s >= auto_since_ms - 12 * 3600_000:
                        blockers.append((st_s, en_s))
                for mr in store.list_mindfulness_sessions(device_id, since_ms=auto_since_ms - 3600_000, limit=100):
                    st_m = int(mr.get("start_ts_ms") or 0)
                    en_m = int(mr.get("end_ts_ms") or 0)
                    if en_m > st_m:
                        blockers.append((st_m, en_m))
                for al in _load_hr_alerts_window(Path(data_dir), auto_since_ms, cur_now_ms):
                    blockers.append((int(al["startTsMs"]), int(al["endTsMs"])))
                mob_ev = _load_mobile_events_window(Path(data_dir), auto_since_ms - 12 * 3600_000, cur_now_ms)
                drive_st: int | None = None
                for ev in mob_ev:
                    ek = str(ev.get("kind") or "")
                    ets = int(ev.get("tsMs") or 0)
                    if ek == "car_bt_connect" and drive_st is None:
                        drive_st = ets
                    elif ek == "car_bt_disconnect" and drive_st is not None:
                        if ets > drive_st + 60_000:
                            blockers.append((drive_st, ets))
                        drive_st = None
                pa_ivs = extract_phone_activity_intervals(mob_ev, end_cap_ms=cur_now_ms)
                workout_ends_ms = sorted(set(recent_workout_ends_ms + [int(w["endTsMs"]) for w in out]))
                for aw in detect_auto_workouts(
                    act_rows,
                    blocked_ranges=blockers,
                    post_workout_ends_ms=workout_ends_ms,
                    phone_activity_intervals=pa_ivs,
                    rhr_bpm=rhr_bpm,
                    hr_max_bpm=eff_hr_max,
                    now_ms=cur_now_ms,
                    settled_only=True,
                ):
                    if int(aw["endTsMs"]) > auto_since_ms:
                        out.append(aw)
        except (sqlite3.Error, OSError, ValueError, TypeError, KeyError) as exc:
            logger.warning("Skipping auto-detected workouts export: %s", exc)

    out.sort(key=lambda x: x["startTsMs"])
    return out


_load_workouts_for_export = load_workouts_for_export


def export_health_connect_delta(
    store: HealthRawStore,
    config: Config,
    *,
    since_ms: int = 0,
    sleep_since_ms: int | None = None,
    hrv_since_ms: int | None = None,
    limit: int = 1440,
    include_diet: bool = True,
) -> dict[str, Any]:
    """Export cursor-paginated, Health-Connect-ready records from NAS `health_raw.db`.

    Schema v2 (100% backward-compatible superset of v1):
    - Complete 15-min `heartRateBuckets` (prevents mid-bucket truncation across incremental pages)
    - Deduplicated `sleepSessions` via `list_merged_sleep_episodes()` + Sleep HRV summary
    - Native Mi Band 11 10-min Sleep HRV RMSSD (`hrvSamples`)
    - Band-authoritative step reconciliation (`bandSteps`, `minuteStepsSum`, `stepsReconcileDelta`)
    - 7-day `nutritionMeals` with stable `mealId` + P/C/F macros + exact `createdAtMs`
    - `bodyProfile` (height, BMR, weight, optional BP/Temp/Glucose)
    - Natural-day clamped `hydrationDaily` + timestamped `hydrationEvents`
    - `manualSamples` (manual SpO2/HR/Stress), `workouts` (Kettlebell/Soccer), `mindfulnessSessions`
    """
    lim = max(1, min(2880, int(limit)))
    min_ts = max(0, int(since_ms))
    sl_since = max(0, int(sleep_since_ms)) if sleep_since_ms is not None else max(0, min_ts - 24 * 3600 * 1000)
    h_since = max(0, int(hrv_since_ms)) if hrv_since_ms is not None else max(0, min_ts - 48 * 3600 * 1000)
    hr_bucket_ms = 15 * 60_000

    with store.connect() as conn:
        act_rows = conn.execute(
            """
            SELECT ts_ms, local_date, steps, heart_rate, spo2, stress,
                   distance_cm, active_calories, raw_intensity, raw_kind, is_worn
            FROM activity_minutes
            WHERE device_id = ? AND ts_ms > ?
            ORDER BY ts_ms ASC
            LIMIT ?
            """,
            (config.device_id, min_ts, lim + 1),
        ).fetchall()

        has_more = len(act_rows) > lim
        act_rows = act_rows[:lim]
        activity_out: list[dict[str, Any]] = []
        next_since_ms = min_ts
        touched_hr_buckets: set[int] = set()
        for r in act_rows:
            ts = int(r["ts_ms"])
            if ts > next_since_ms:
                next_since_ms = ts
            hr_v = int(r["heart_rate"]) if r["heart_rate"] is not None else None
            if hr_v is not None and 1 <= hr_v <= 300:
                touched_hr_buckets.add((ts // hr_bucket_ms) * hr_bucket_ms)
            activity_out.append(
                {
                    "recordId": f"miband11:min:{ts}",
                    "tsMs": ts,
                    "endTsMs": ts + 60_000,
                    "localDate": r["local_date"],
                    "steps": int(r["steps"] or 0),
                    "hr": hr_v,
                    "spo2": int(r["spo2"]) if r["spo2"] is not None else None,
                    "stress": int(r["stress"]) if r["stress"] is not None else None,
                    "distanceCm": int(r["distance_cm"] or 0),
                    "activeKcal": int(r["active_calories"] or 0),
                    "rawIntensity": int(r["raw_intensity"]) if r["raw_intensity"] is not None else None,
                    "rawKind": int(r["raw_kind"]) if r["raw_kind"] is not None else None,
                    "isWorn": int(r["is_worn"]) if r["is_worn"] is not None else None,
                }
            )

        # Build complete 15-min heart rate buckets covering every bucket touched by this page
        hr_buckets_out: list[dict[str, Any]] = []
        if touched_hr_buckets:
            b_lo = min(touched_hr_buckets)
            b_hi = max(touched_hr_buckets) + hr_bucket_ms
            hr_rows = conn.execute(
                """
                SELECT ts_ms, heart_rate
                FROM activity_minutes
                WHERE device_id = ? AND ts_ms >= ? AND ts_ms < ?
                  AND heart_rate IS NOT NULL AND heart_rate BETWEEN 1 AND 300
                ORDER BY ts_ms ASC
                """,
                (config.device_id, b_lo, b_hi),
            ).fetchall()
            grouped_hr: dict[int, list[dict[str, int]]] = {}
            for hr_r in hr_rows:
                t_ms = int(hr_r["ts_ms"])
                b_start = (t_ms // hr_bucket_ms) * hr_bucket_ms
                if b_start in touched_hr_buckets:
                    grouped_hr.setdefault(b_start, []).append({"tsMs": t_ms, "bpm": int(hr_r["heart_rate"])})
            for b_start in sorted(grouped_hr.keys()):
                samps = grouped_hr[b_start]
                if not samps:
                    continue
                first_t = samps[0]["tsMs"]
                last_t = samps[-1]["tsMs"]
                end_t = (last_t + 1000) if last_t > first_t else (first_t + 60_000)
                hr_buckets_out.append(
                    {
                        "recordId": f"miband11:hr:{b_start}",
                        "bucketStartMs": b_start,
                        "startTsMs": first_t,
                        "endTsMs": end_t,
                        "version": last_t,
                        "samples": samps,
                    }
                )

        # Deduplicated sleep episodes (using shared merge/dedupe logic) + sleep stages + Sleep HRV summary
        merged_eps = store.list_merged_sleep_episodes(
            device_id=config.device_id, limit_rows=80, merge_gap_min=15
        )
        sleeps_out: list[dict[str, Any]] = []
        next_sleep_since_ms = sl_since
        for ep in merged_eps:
            if str(ep.get("source") or "").startswith("archive_"):
                continue
            st = int(ep["start_ts_ms"])
            wk = int(ep["wakeup_ts_ms"])
            if wk <= sl_since:
                continue
            if wk > next_sleep_since_ms:
                next_sleep_since_ms = wk
            st_rows = conn.execute(
                """
                SELECT ts_ms, stage_code, stage_name
                FROM sleep_stages
                WHERE device_id = ? AND ts_ms >= ? AND ts_ms <= ?
                ORDER BY ts_ms ASC
                """,
                (config.device_id, st, wk),
            ).fetchall()
            hrv_avg = int(ep["hrv_avg"]) if ep.get("hrv_avg") is not None else None
            hrv_min = int(ep["hrv_min"]) if ep.get("hrv_min") is not None else None
            hrv_max = int(ep["hrv_max"]) if ep.get("hrv_max") is not None else None
            # Enrich collapsed single-sample or missing HRV summary from persisted in-sleep hrv_samples
            if hrv_avg is None or hrv_min is None or hrv_max is None or hrv_min == hrv_max:
                in_sleep_hrvs = [
                    int(h["hrv_ms"])
                    for h in conn.execute(
                        """
                        SELECT hrv_ms FROM hrv_samples
                        WHERE device_id = ? AND ts_ms >= ? AND ts_ms <= ?
                          AND hrv_ms BETWEEN 1 AND 250
                        ORDER BY ts_ms ASC
                        """,
                        (config.device_id, st, wk),
                    ).fetchall()
                ]
                if len(in_sleep_hrvs) >= 2:
                    hrv_avg = int(round(sum(in_sleep_hrvs) / len(in_sleep_hrvs)))
                    hrv_min = min(in_sleep_hrvs)
                    hrv_max = max(in_sleep_hrvs)
                elif len(in_sleep_hrvs) == 1 and hrv_avg is None:
                    hrv_avg = hrv_min = hrv_max = in_sleep_hrvs[0]
            has_breakdown = (
                int(ep.get("deep_min") or 0)
                + int(ep.get("light_min") or 0)
                + int(ep.get("rem_min") or 0)
            ) > 0
            sleeps_out.append(
                {
                    "recordId": str(ep.get("client_record_id") or f"miband11:sleep:{st}"),
                    "startTsMs": st,
                    "wakeupTsMs": wk,
                    "intoBedTsMs": int(ep.get("into_bed_ts_ms") or st),
                    "wakeDate": str(ep.get("wake_date") or ""),
                    "totalMin": int(ep.get("total_min") or 0),
                    "deepMin": int(ep["deep_min"]) if (has_breakdown or ep.get("deep_min")) else None,
                    "lightMin": int(ep["light_min"]) if (has_breakdown or ep.get("light_min")) else None,
                    "remMin": int(ep["rem_min"]) if (has_breakdown or ep.get("rem_min")) else None,
                    "awakeMin": int(ep["awake_min"]) if (has_breakdown or ep.get("awake_min")) else None,
                    "hrvAvg": hrv_avg,
                    "hrvMin": hrv_min,
                    "hrvMax": hrv_max,
                    "source": str(ep.get("source") or ""),
                    "stages": [
                        {"tsMs": int(x["ts_ms"]), "stageCode": int(x["stage_code"]), "stageName": str(x["stage_name"])}
                        for x in st_rows
                    ],
                }
            )
        if len(sleeps_out) > 40:
            sleeps_out = sleeps_out[-40:]

        # Daily summaries + minute-sum step reconciliation (Band-authoritative steps!)
        daily_rows = conn.execute(
            """
            SELECT day_date, ts_ms, steps, hr_resting, hr_avg, hr_min, hr_max,
                   spo2_avg, stress_avg, calories, active_calories, standing
            FROM daily_summaries
            WHERE device_id = ? AND source NOT LIKE 'archive_%'
            ORDER BY day_date DESC
            LIMIT 7
            """,
            (config.device_id,),
        ).fetchall()

        day_dates = [str(r["day_date"]) for r in daily_rows]
        min_sums_by_day: dict[str, tuple[int, int, int]] = {}
        if day_dates:
            placeholders = ",".join("?" for _ in day_dates)
            agg_rows = conn.execute(
                f"""
                SELECT local_date,
                       SUM(COALESCE(steps, 0)) AS steps_sum,
                       SUM(COALESCE(active_calories, 0)) AS active_kcal_sum,
                       MAX(ts_ms) AS max_ts_ms
                FROM activity_minutes
                WHERE device_id = ? AND local_date IN ({placeholders})
                GROUP BY local_date
                """,
                (config.device_id, *day_dates),
            ).fetchall()
            for ar in agg_rows:
                min_sums_by_day[str(ar["local_date"])] = (
                    int(ar["steps_sum"] or 0),
                    int(ar["active_kcal_sum"] or 0),
                    int(ar["max_ts_ms"] or 0),
                )

        daily_out = []
        for r in daily_rows:
            dd = str(r["day_date"])
            sum_steps = int(r["steps"] or 0)
            min_steps, min_kcal, max_min_ts = min_sums_by_day.get(dd, (0, 0, 0))
            band_steps = max(sum_steps, min_steps)
            reconcile_delta = max(0, band_steps - min_steps)
            daily_out.append(
                {
                    "recordId": f"miband11:daily:{dd}",
                    "dayDate": dd,
                    "tsMs": max(int(r["ts_ms"]), max_min_ts),
                    "steps": sum_steps,
                    "minuteStepsSum": min_steps,
                    "bandSteps": band_steps,
                    "stepsReconcileDelta": reconcile_delta,
                    "stepsReconcileId": f"miband11:steps-reconcile:{dd}",
                    "hrResting": int(r["hr_resting"]) if r["hr_resting"] is not None else None,
                    "hrAvg": int(r["hr_avg"]) if r["hr_avg"] is not None else None,
                    "hrMin": int(r["hr_min"]) if r["hr_min"] is not None else None,
                    "hrMax": int(r["hr_max"]) if r["hr_max"] is not None else None,
                    "spo2Avg": int(r["spo2_avg"]) if r["spo2_avg"] is not None else None,
                    "stressAvg": int(r["stress_avg"]) if r["stress_avg"] is not None else None,
                    "calories": int(r["calories"]) if r["calories"] is not None else None,
                    "activeCalories": int(r["active_calories"]) if r["active_calories"] is not None else None,
                    "minuteActiveKcalSum": min_kcal,
                    "standing": int(r["standing"]) if r["standing"] is not None else None,
                }
            )

    # Native Sleep HRV RMSSD samples (10-min intervals from SleepDetails v6)
    raw_hrv = store.list_hrv_samples(config.device_id, since_ms=h_since, limit=500)
    next_hrv_since_ms = h_since
    hrv_out: list[dict[str, Any]] = []
    for hr_s in raw_hrv:
        t_ms = int(hr_s["ts_ms"])
        if t_ms > next_hrv_since_ms:
            next_hrv_since_ms = t_ms
        hrv_out.append(
            {
                "recordId": f"miband11:hrv:{t_ms}",
                "tsMs": t_ms,
                "localDate": str(hr_s["local_date"]),
                "hrvMs": int(hr_s["hrv_ms"]),
                "metric": str(hr_s.get("metric") or "rmssd"),
            }
        )

    # Manual spot checks (SpO2=18, HR=17, Stress=19)
    sample_kind_map = {17: "hr", 18: "spo2", 19: "stress"}
    manual_rows = store.list_manual_samples(
        config.device_id, since_ms=max(0, min_ts - 48 * 3600 * 1000), limit=200
    )
    manual_out = [
        {
            "recordId": f"miband11:manual:{int(m['sample_type'])}:{int(m['ts_ms'])}",
            "tsMs": int(m["ts_ms"]),
            "sampleType": int(m["sample_type"]),
            "kind": sample_kind_map.get(int(m["sample_type"]), f"type_{int(m['sample_type'])}"),
            "value": int(m["value"]) if m["value"] is not None else None,
        }
        for m in manual_rows
    ]

    # Official Band Mindfulness / Breathing sessions
    mind_rows = store.list_mindfulness_sessions(
        config.device_id, since_ms=max(0, min_ts - 7 * 86400 * 1000), limit=100
    )
    mindfulness_out = [
        {
            "recordId": f"miband11:mindfulness:{int(m['start_ts_ms'])}",
            "startTsMs": int(m["start_ts_ms"]),
            "endTsMs": int(m["end_ts_ms"]),
            "durationSec": int(m["duration_sec"]),
            "sessionType": str(m.get("session_type") or "breathing"),
            "hrBefore": int(m["hr_before"]) if m.get("hr_before") is not None else None,
            "hrAfter": int(m["hr_after"]) if m.get("hr_after") is not None else None,
            "source": str(m.get("source") or "band_breathing"),
        }
        for m in mind_rows
    ]

    summary = build_band_summary(store, config) if include_diet else None
    nut_bundle = fetch_health_connect_nutrition_bundle(config, days=7) if include_diet else {"meals": [], "bodyProfile": None}

    wat = (summary.get("water") if summary else None) or load_water_state(config.data_dir, "")
    cyc_key = str(((summary or {}).get("cycle") or {}).get("key") or wat.get("cycleKey") or "")
    hydration_out = {
        "recordId": f"miband11:water:{cyc_key or datetime.now(config.tzinfo).strftime('%Y-%m-%d')}",
        "cycleKey": cyc_key,
        "count": int(wat.get("count") or 0),
        "target": int(wat.get("target") or 8),
        "remaining": int(wat.get("remaining") if wat.get("remaining") is not None else 8),
        "volumeMl": max(0, int(wat.get("count") or 0) * 250),
        "updatedAtMs": int(wat.get("updatedAtMs") or 0),
    }
    hydration_daily = load_water_daily_summary(config.data_dir, tz=config.tzinfo, water_state=wat, days=7)
    hydration_events = load_water_events(config.data_dir, since_ms=max(0, min_ts - 7 * 86400 * 1000), limit=200)
    workouts_out = _load_workouts_for_export(
        config.data_dir,
        since_ms=max(0, min_ts - 7 * 86400 * 1000),
        store=store,
        device_id=config.device_id,
        include_auto_detected=True,
        hr_max_bpm=getattr(config, "user_hr_max", 190),
    )

    bstate = store.classify_band_activity_state(config.device_id)
    coach = DeskCoach(config.data_dir)
    out: dict[str, Any] = {
        "ok": True,
        "schemaVersion": 2,
        "deviceId": config.device_id,
        "serverTimeMs": int(time.time() * 1000),
        "nextSinceMs": next_since_ms,
        "nextSleepSinceMs": next_sleep_since_ms,
        "nextHrvSinceMs": next_hrv_since_ms,
        "hasMore": has_more,
        "activityMinutes": activity_out,
        "heartRateBuckets": hr_buckets_out,
        "sleepSessions": sleeps_out,
        "hrvSamples": hrv_out,
        "dailySummaries": daily_out,
        "manualSamples": manual_out,
        "hydration": hydration_out,
        "hydrationDaily": hydration_daily,
        "hydrationEvents": hydration_events,
        "nutritionMeals": nut_bundle.get("meals") or [],
        "bodyProfile": nut_bundle.get("bodyProfile"),
        "workouts": workouts_out,
        "mindfulnessSessions": mindfulness_out,
        "bandState": bstate,
        "seatedMin": coach.current_seated_minutes(band_state=bstate),
        "mobileHost": load_mobile_host_state(config.data_dir),
    }
    if summary is not None:
        out["summary"] = {
            "updatedAt": summary.get("updatedAt"),
            "cycle": summary.get("cycle"),
            "diet": summary.get("diet"),
            "sleep": summary.get("sleep"),
            "supplements": summary.get("supplements"),
        }
    return out


def ingest_mobile_raw_bins(
    store: HealthRawStore,
    config: Config,
    files_payload: list[dict[str, Any]],
) -> dict[str, Any]:
    """Ingest base64 MiWear `.bin` activity files uploaded by the phone BT SPP bridge."""
    raw_dir = config.data_dir / "raw_bin"
    raw_dir.mkdir(parents=True, exist_ok=True)
    gpx_dir = config.data_dir / "workouts_gpx"

    decoded_batch: list[tuple[ActivityFileId, bytes]] = []
    saved_names: list[str] = []
    skipped = 0
    for item in files_payload:
        if not isinstance(item, dict):
            skipped += 1
            continue
        fid_b64 = str(item.get("fileIdB64") or item.get("file_id_b64") or "").strip()
        data_b64 = str(item.get("dataB64") or item.get("data_b64") or "").strip()
        if not fid_b64 or not data_b64:
            skipped += 1
            continue
        fid_bytes = base64.b64decode(fid_b64)
        data_bytes = base64.b64decode(data_b64)
        fid = ActivityFileId.from_bytes(fid_bytes)
        if not fid.is_valid or not data_bytes:
            skipped += 1
            continue
        save_raw_activity_bin(raw_dir, fid, data_bytes)
        saved_names.append(fid.filename)
        decoded_batch.append((fid, data_bytes))

    # Process non-GPS files (Summary detail_type=1 -> Details detail_type=0 -> other) BEFORE GPS (detail_type=2)
    # so same-batch 01_v9 sport type (e.g. 0x16 soccer) and 00_v9 1 Hz telemetry are always ready before GPS denoising,
    # AND re-denoise any previously archived 02_v2 GPS when 00_v9 or non-walking 01_v9 arrives in a later batch!
    from .xiaomi_sports import _find_companion_bin_files

    def _batch_sort_key(item: tuple[Any, bytes]) -> tuple[int, int]:
        f = item[0]
        if f.file_type == 1:
            prio = 0 if f.detail_type == 1 else (1 if f.detail_type == 0 else 2)
        else:
            prio = 1
        return (prio, int(f.ts_sec))

    ordered_batch = sorted(decoded_batch, key=_batch_sort_key)
    parsed_files = []
    batch_gps_keys: set[tuple[int, int]] = {
        (int(f.subtype), int(f.ts_sec)) for f, _ in ordered_batch if f.file_type == 1 and f.detail_type == 2
    }
    batch_summary_ex: list[tuple[int, int, str]] = []  # (subtype, ts_sec, exercise_type)
    batch_details_list: list[tuple[int, int, dict[str, Any]]] = []  # (subtype, ts_sec, workout_details)
    redenoise_triggers: list[Any] = []

    def _lookup_batch_ex(sub: int, ts_s: int) -> str | None:
        best: tuple[int, str] | None = None
        for b_sub, b_ts, b_ex in batch_summary_ex:
            if b_sub == sub:
                diff = abs(b_ts - ts_s)
                if diff <= 10 and (best is None or diff < best[0]):
                    best = (diff, b_ex)
        return best[1] if best is not None else None

    def _lookup_batch_det(sub: int, ts_s: int) -> dict[str, Any]:
        best: tuple[int, dict[str, Any]] | None = None
        for b_sub, b_ts, b_det in batch_details_list:
            if b_sub == sub:
                diff = abs(b_ts - ts_s)
                if diff <= 10 and (best is None or diff < best[0]):
                    best = (diff, b_det)
        return best[1] if best is not None else {}

    for fid, data_bytes in ordered_batch:
        is_gps = fid.file_type == 1 and fid.detail_type == 2
        b_det = _lookup_batch_det(int(fid.subtype), int(fid.ts_sec)) if is_gps else {}
        db_steps = b_det.get("stepsBySec") or (store.get_workout_steps_by_sec(config.device_id, fid.ts_sec * 1000) if is_gps else None)
        db_cadence = b_det.get("cadenceBySec") or (store.get_workout_cadence_by_sec(config.device_id, fid.ts_sec * 1000) if is_gps else None)
        db_hr = b_det.get("hrBySec") or (store.get_workout_hr_by_sec(config.device_id, fid.ts_sec * 1000) if is_gps else None)
        db_stride = b_det.get("strideBySec") or (store.get_workout_stride_by_sec(config.device_id, fid.ts_sec * 1000) if is_gps else None)
        db_ex_type = (
            _lookup_batch_ex(int(fid.subtype), int(fid.ts_sec))
            or store.get_workout_exercise_type(config.device_id, fid.ts_sec * 1000)
        ) if is_gps else None
        pf = parse_activity_file(
            fid,
            data_bytes,
            device_id=config.device_id,
            tz=config.tzinfo,
            source="mobile_spp",
            gpx_dir=gpx_dir,
            raw_dir=raw_dir,
            workout_steps_by_sec=db_steps or None,
            workout_cadence_by_sec=db_cadence or None,
            workout_hr_by_sec=db_hr or None,
            workout_stride_by_sec=db_stride or None,
            workout_exercise_type=db_ex_type,
        )
        parsed_files.append(pf)
        if fid.file_type == 1 and fid.detail_type == 1:
            # For multi-sport subtype 0x16, only treat exercise_type as authoritative when xiaomi_type is parsed
            # (prevents an unknown future 0x16 layout defaulting to "walking" from masking DB's real soccer type!).
            ex_s = next(
                (
                    sw.exercise_type
                    for sw in pf.sport_workouts
                    if sw.exercise_type
                    and (
                        sw.xiaomi_type is not None
                        or (int(fid.subtype) != 0x16 and sw.exercise_type != "exercise_other")
                    )
                ),
                None,
            )
            if ex_s:
                batch_summary_ex.append((int(fid.subtype), int(fid.ts_sec), str(ex_s)))
                if ex_s not in ("walking", "hiking"):
                    redenoise_triggers.append(fid)
        elif fid.file_type == 1 and fid.detail_type == 0 and bool(pf.workout_details):
            batch_details_list.append((int(fid.subtype), int(fid.ts_sec), dict(pf.workout_details)))
            redenoise_triggers.append(fid)

    # Cross-batch re-denoise AFTER all same-batch Summary + Details are parsed (never blocked by partial order!)
    for trig_fid in redenoise_triggers:
        for comp_gps in _find_companion_bin_files(raw_dir, trig_fid, detail_type=2, ts_tolerance_sec=10):
            try:
                gps_bytes = comp_gps.read_bytes()
                gps_fid = ActivityFileId.from_bytes(gps_bytes[:7])
                if not gps_fid.is_valid:
                    continue
                g_key = (int(gps_fid.subtype), int(gps_fid.ts_sec))
                if g_key in batch_gps_keys:
                    continue
                batch_gps_keys.add(g_key)
                det = _lookup_batch_det(int(gps_fid.subtype), int(gps_fid.ts_sec))
                ov_ex = _lookup_batch_ex(int(gps_fid.subtype), int(gps_fid.ts_sec))
                parsed_files.append(
                    parse_activity_file(
                        gps_fid,
                        gps_bytes,
                        device_id=config.device_id,
                        tz=config.tzinfo,
                        source="mobile_spp",
                        gpx_dir=gpx_dir,
                        raw_dir=raw_dir,
                        workout_steps_by_sec=det.get("stepsBySec") or store.get_workout_steps_by_sec(config.device_id, gps_fid.ts_sec * 1000) or None,
                        workout_cadence_by_sec=det.get("cadenceBySec") or store.get_workout_cadence_by_sec(config.device_id, gps_fid.ts_sec * 1000) or None,
                        workout_hr_by_sec=det.get("hrBySec") or store.get_workout_hr_by_sec(config.device_id, gps_fid.ts_sec * 1000) or None,
                        workout_stride_by_sec=det.get("strideBySec") or store.get_workout_stride_by_sec(config.device_id, gps_fid.ts_sec * 1000) or None,
                        workout_exercise_type=ov_ex or store.get_workout_exercise_type(config.device_id, gps_fid.ts_sec * 1000),
                    )
                )
            except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, IndexError, struct.error, zlib.error) as exc:
                logger.warning("Companion GPS re-denoise skipped for %s: %s", comp_gps.name, exc)

    counts = commit_parsed_files(store, parsed_files, source="mobile_spp") if parsed_files else {
        "files": 0,
        "sleep_sessions": 0,
        "sleep_stages": 0,
        "daily_summaries": 0,
        "activity_minutes": 0,
        "sport_workouts": 0,
        "affected_dates": [],
    }
    # If a newly ingested band workout is soccer with GPS, drop/refresh its HR-enriched GPX into football_inbox/ too
    if counts.get("sport_workouts"):
        try:
            ingested_sw_ts = [
                int(sw.start_ts_ms)
                for pf in parsed_files
                for sw in getattr(pf, "sport_workouts", ()) or ()
                if getattr(sw, "start_ts_ms", None)
            ]
            since_sw_ms = (
                max(0, min(ingested_sw_ts) - 3600_000)
                if ingested_sw_ts
                else max(0, int(time.time() * 1000) - 48 * 3600 * 1000)
            )
            recent_sports = store.list_sport_workouts(
                config.device_id, since_ms=since_sw_ms, limit=50
            )
            fb_inbox = config.data_dir / "football_inbox"
            for sw in recent_sports:
                gp = sw.get("gpx_path")
                if sw.get("exercise_type") == "soccer" and gp and Path(gp).is_file():
                    fb_inbox.mkdir(parents=True, exist_ok=True)
                    dest = fb_inbox / Path(gp).name
                    src_bytes = Path(gp).read_bytes()
                    if not dest.exists() or dest.read_bytes() != src_bytes:
                        shutil.copy2(gp, dest)
        except OSError as exc:
            logger.debug("Soccer GPX auto-copy skipped: %s", exc)
    # Upgrade any pending HR-less or 1-min-fallback matches (e.g. FR935 `.fit` uploaded before Mi Band `00_v9` sync)
    if counts.get("sport_workouts") or counts.get("sport_workout_samples") or counts.get("activity_minutes"):
        try:
            from .football_bridge import get_football_store

            fb_path = config.data_dir / "football.db"
            if fb_path.is_file():
                ts_cands: list[int] = []
                for pf in parsed_files:
                    for sw in getattr(pf, "sport_workouts", ()) or ():
                        if getattr(sw, "start_ts_ms", None):
                            ts_cands.append(int(sw.start_ts_ms))
                        if getattr(sw, "end_ts_ms", None):
                            ts_cands.append(int(sw.end_ts_ms))
                    sws_list = getattr(pf, "sport_workout_samples", ()) or ()
                    if sws_list:
                        sws_ts = [int(s.ts_sec) * 1000 for s in sws_list if getattr(s, "ts_sec", None)]
                        if sws_ts:
                            ts_cands.append(min(sws_ts))
                            ts_cands.append(max(sws_ts))
                    for am in getattr(pf, "activity_minutes", ()) or ():
                        if getattr(am, "ts_ms", None):
                            ts_cands.append(int(am.ts_ms))
                now_ms = int(time.time() * 1000)
                min_bf_ms = min(min(ts_cands) - 3_600_000, now_ms - 48 * 3_600_000) if ts_cands else (now_ms - 48 * 3_600_000)
                max_bf_ms = max(max(ts_cands) + 3_600_000, now_ms + 3_600_000) if ts_cands else 0
                rhr_bf, hrmax_bf = resolve_personal_hrr_baseline(store, config.device_id)
                get_football_store(config).backfill_pending_match_hr(
                    store,
                    device_id=config.device_id,
                    tz=config.tzinfo,
                    min_ts_ms=max(0, min_bf_ms),
                    max_ts_ms=max_bf_ms,
                    hr_rest=rhr_bf,
                    hr_max=hrmax_bf,
                )
        except (sqlite3.Error, OSError, ValueError, KeyError, TypeError) as exc:
            logger.debug("Pending football match HR backfill skipped: %s", exc)
    affected = list(counts.get("affected_dates") or [])
    # Automatically optimize/calibrate any newly settled raw firmware sleep sessions using our
    # PSG-calibrated HMM + 1 Hz motion + 10 ms IBI engine BEFORE returning to the phone bridge so
    # Android immediately syncs calibrated 4-stage hypnograms in-place into Google Health Connect.
    calibrated_sleeps: list[dict[str, Any]] = []
    has_v6_bin = any("_00_08_01_v6" in name for name in saved_names)
    if counts.get("sleep_sessions") or counts.get("activity_minutes") or has_v6_bin:
        try:
            calibrated_sleeps = auto_calibrate_recent_sleep_sessions(
                store,
                config.device_id,
                tz=config.tzinfo,
                raw_bin_dir=raw_dir,
            )
            for cal in calibrated_sleeps:
                wd = str((cal.get("after") or {}).get("wakeDate") or "").strip()
                if wd and wd not in affected:
                    affected.append(wd)
            if calibrated_sleeps:
                resolve_sleep_cycle(store, config, today_str=datetime.now(config.tzinfo).strftime("%Y-%m-%d"))
                logger.info(
                    "Auto-calibrated %d sleep session(s) on raw-bin ingest: %s",
                    len(calibrated_sleeps),
                    [c.get("recordId") for c in calibrated_sleeps],
                )
        except (sqlite3.Error, OSError, ValueError, KeyError, TypeError) as exc:
            logger.warning("Auto sleep calibration after raw-bin ingest skipped: %s", exc)

    pushed_ok = 0
    if affected:
        try:
            ps = push_days_to_nutrition(store, config, dates=affected)
            pushed_ok = int(ps.pushed_ok)
        except (OSError, http.client.HTTPException, urllib.error.URLError, ValueError, TypeError, RuntimeError) as exc:
            logger.warning("Mobile raw-bin nutrition push skipped: %s", exc)

    return {
        "ok": True,
        "savedFiles": saved_names,
        "skipped": skipped,
        "counts": counts,
        "calibratedSleeps": len(calibrated_sleeps),
        "calibrations": [
            {
                "recordId": c.get("recordId"),
                "mode": c.get("mode"),
                "calibrationId": c.get("calibrationId"),
                "after": c.get("after"),
            }
            for c in calibrated_sleeps
        ],
        "nutritionPushedOk": pushed_ok,
        "bandState": store.classify_band_activity_state(config.device_id),
    }


def ingest_mobile_timeline_events(
    store: HealthRawStore,
    config: Config,
    events: list[dict[str, Any]],
    *,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Persist phone context events and re-check recent sleep calibration on late-arriving screen transitions."""
    res = append_mobile_timeline_events(config, events)
    has_screen_ev = any(
        isinstance(ev, dict) and str(ev.get("kind") or ev.get("type") or "").strip().startswith("phone_screen_")
        for ev in events
    )
    if int(res.get("accepted") or 0) <= 0 or not has_screen_ev:
        return res
    try:
        calibrated = auto_calibrate_recent_sleep_sessions(
            store,
            config.device_id,
            tz=config.tzinfo,
            raw_bin_dir=config.data_dir / "raw_bin",
            now_ms=now_ms,
        )
    except (sqlite3.Error, OSError, ValueError, KeyError, TypeError) as exc:
        logger.warning("Auto sleep recalibration after timeline screen events skipped: %s", exc)
        return res
    if not calibrated:
        return res
    affected = sorted(
        {str((cal.get("after") or {}).get("wakeDate") or "").strip() for cal in calibrated} - {""}
    )
    ref_utc = (
        datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc) if now_ms is not None else datetime.now(timezone.utc)
    )
    resolve_sleep_cycle(
        store,
        config,
        today_str=ref_utc.astimezone(config.tzinfo).strftime("%Y-%m-%d"),
        now_utc=ref_utc,
    )
    pushed_ok = 0
    if affected:
        try:
            pushed_ok = int(push_days_to_nutrition(store, config, dates=affected).pushed_ok)
        except (OSError, http.client.HTTPException, urllib.error.URLError, ValueError, TypeError, RuntimeError) as exc:
            logger.warning("Nutrition push after timeline sleep recalibration skipped: %s", exc)
    logger.info(
        "Re-calibrated %d sleep session(s) on late phone_screen event: %s",
        len(calibrated),
        [c.get("recordId") for c in calibrated],
    )
    res["calibratedSleeps"] = len(calibrated)
    res["nutritionPushedOk"] = pushed_ok
    return res


class _HttpCaptureClient:
    """In-memory RPK reply collector letting HTTP proxy reuse `daemon.handle_rpk_command` verbatim."""

    def __init__(self) -> None:
        self.replies: list[dict[str, Any]] = []

    async def reply_rpk_json(self, ref: RpkAppRef, payload: dict[str, Any]) -> None:
        self.replies.append({"packageId": ref.app_id, "payload": payload})


def proxy_mobile_rpk_command(
    store: HealthRawStore,
    config: Config,
    *,
    package_id: str,
    payload: dict[str, Any] | str,
) -> dict[str, Any]:
    """Execute an RPK command forwarded from phone BT SPP using NAS business logic."""
    pkg = str(package_id or "").strip() or HEALTH_PKG
    raw_bytes = (
        payload.encode("utf-8")
        if isinstance(payload, str)
        else json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )
    cap = _HttpCaptureClient()
    state_store = AutoPushStateStore(config.data_dir / "auto_push_state.json")
    coordinator = AutoPushCoordinator(state_store)
    ref = RpkAppRef(pkg, b"\x00")
    result = asyncio.run(
        handle_rpk_command(
            cap,
            store,
            config,
            coordinator,
            ref,
            raw_bytes,
            build_wb_fn=build_workbench_summary,
        )
    )
    first_reply = cap.replies[0]["payload"] if cap.replies else None
    wire_bytes = (
        len(json.dumps(first_reply, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        if first_reply is not None
        else 0
    )
    return {
        "ok": True,
        "packageId": pkg,
        "result": result,
        "reply": first_reply,
        "replies": cap.replies,
        "wireBytes": wire_bytes,
    }


def _is_phone_away_from_home(data_dir: Path, *, now_ms: int | None = None) -> bool:
    """Return True if the latest phone presence/car-BT transition indicates away-from-home or driving."""
    cur_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    events = _load_mobile_events_window(data_dir, cur_ms - 12 * 3600_000, cur_ms + 60_000)
    away = False
    driving = False
    for ev in events:
        k = str(ev.get("kind") or "")
        if k == "wifi_home_exit":
            away = True
        elif k == "wifi_home_enter":
            away = False
        elif k == "car_bt_connect":
            driving = True
        elif k == "car_bt_disconnect":
            driving = False
    return away or driving


def _read_last_jsonl_entry(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        raw = path.read_text(encoding="utf-8", errors="ignore").splitlines()
        for ln in reversed(raw):
            s = ln.strip()
            if s:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    return obj
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return None


def _counter_delta(cur: Any, last: dict[str, Any] | None, key: str) -> int | None:
    if not isinstance(cur, int) or cur < 0:
        return None
    prev = last.get(key) if isinstance(last, dict) else None
    if isinstance(prev, int) and prev >= 0:
        return (cur - prev) if cur >= prev else cur
    return 0


def _append_battery_history_if_needed(
    data_dir: Path,
    rec: dict[str, Any],
    *,
    tzinfo: Any,
    hourly_sec: float = 3600.0,
) -> dict[str, Any] | None:
    """Append a lightweight telemetry row to `battery_history.jsonl` on % change, conn change, or hourly anchor."""
    bat = rec.get("battery")
    if not isinstance(bat, int) or not (0 <= bat <= 100):
        return None

    path = Path(data_dir) / BATTERY_HISTORY_FILE
    last = _read_last_jsonl_entry(path)
    ts = float(rec.get("ts") or time.time())
    conn = bool(rec.get("connected", False))

    if last is None:
        reason = "initial"
    elif last.get("battery") != bat:
        reason = "battery_change"
    elif bool(last.get("connected", False)) != conn:
        reason = "conn_change"
    elif (ts - float(last.get("ts") or 0.0)) >= float(hourly_sec):
        reason = "hourly"
    else:
        return None

    entry: dict[str, Any] = {
        "ts": round(ts, 1),
        "localTime": datetime.fromtimestamp(ts, tz=tzinfo).strftime("%Y-%m-%d %H:%M:%S"),
        "battery": bat,
        "connected": conn,
        "host": rec.get("host") or "",
        "appVersion": rec.get("appVersion") or "",
        "reason": reason,
    }
    for count_key, delta_key in (("notifCount", "notifDelta"), ("notifSuppressed", "suppressedDelta")):
        delta = _counter_delta(rec.get(count_key), last, count_key)
        if delta is not None:
            entry[count_key] = rec[count_key]
            entry[delta_key] = delta

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except (OSError, TypeError, ValueError) as exc:
        logger.warning("Failed to append battery_history.jsonl: %s", exc)
        return None
    return entry


def summarize_battery_history(data_dir: Path, *, lookback_hours: float = 48.0, now_ts: float | None = None) -> dict[str, Any]:
    """Summarize post-charge drain rate (%/h) and correlated wrist notification counts from `battery_history.jsonl`."""
    path = Path(data_dir) / BATTERY_HISTORY_FILE
    if not path.is_file():
        return {"points": 0, "drainRatePctPerHr": None, "notifForwarded": 0, "notifSuppressed": 0}
    cur = float(time.time() if now_ts is None else now_ts)
    cutoff = cur - float(lookback_hours) * 3600.0
    pts: list[dict[str, Any]] = []
    for ln in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = ln.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(obj, dict) and float(obj.get("ts") or 0.0) >= cutoff and isinstance(obj.get("battery"), int):
            pts.append(obj)
    if not pts:
        return {"points": 0, "drainRatePctPerHr": None, "notifForwarded": 0, "notifSuppressed": 0}

    # Find start of the most recent discharge segment (after any charging jump > +1%)
    seg_start = 0
    for i in range(1, len(pts)):
        if int(pts[i]["battery"]) > int(pts[i - 1]["battery"]) + 1:
            seg_start = i
    seg = pts[seg_start:]
    hours = max(0.0, (float(seg[-1]["ts"]) - float(seg[0]["ts"])) / 3600.0)
    drop = int(seg[0]["battery"]) - int(seg[-1]["battery"])
    rate = round(drop / hours, 3) if hours >= 0.25 else None
    tot_notif = sum(int(p.get("notifDelta") or 0) for p in seg[1:])
    tot_supp = sum(int(p.get("suppressedDelta") or 0) for p in seg[1:])
    return {
        "points": len(pts),
        "segmentPoints": len(seg),
        "startBattery": int(seg[0]["battery"]),
        "latestBattery": int(seg[-1]["battery"]),
        "startTime": seg[0].get("localTime"),
        "latestTime": seg[-1].get("localTime"),
        "elapsedHours": round(hours, 2),
        "dropPct": drop,
        "drainRatePctPerHr": rate,
        "notifForwarded": tot_notif,
        "notifSuppressed": tot_supp,
    }


def record_mobile_heartbeat_and_poll_outbox(
    store: HealthRawStore,
    config: Config,
    payload: dict[str, Any],
    *,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Record phone BT bridge heartbeat and return pending NAS-originated band commands."""
    now_ts = float(time.time() if now_ts is None else now_ts)
    rec: dict[str, Any] = {
        "ts": round(now_ts, 1),
        "host": str(payload.get("host") or "Android")[:48],
        "appVersion": str(payload.get("appVersion") or "")[:24],
        "connected": bool(payload.get("connected", False)),
        "battery": int(payload["battery"]) if payload.get("battery") is not None else None,
        "mac": str(payload.get("mac") or "")[:24],
    }
    if payload.get("notifCount") is not None:
        try:
            rec["notifCount"] = max(0, int(payload["notifCount"]))
        except (TypeError, ValueError):
            pass
    if payload.get("notifSuppressed") is not None:
        try:
            rec["notifSuppressed"] = max(0, int(payload["notifSuppressed"]))
        except (TypeError, ValueError):
            pass
    _atomic_write_json(config.data_dir / MOBILE_HOST_FILE, rec)
    _append_battery_history_if_needed(config.data_dir, rec, tzinfo=config.tzinfo)

    commands: list[dict[str, Any]] = []
    spo2_status: dict[str, Any] | None = None
    if rec["connected"]:
        local_day = datetime.now(config.tzinfo).strftime("%Y-%m-%d")
        binfo = store.classify_band_activity_state(config.device_id)
        sinfo = store.get_latest_stress(config.device_id)
        pc = load_pc_presence(config.data_dir)
        cycle = resolve_sleep_cycle(store, config, today_str=local_day)
        active_water = sync_water_state_cycle(config.data_dir, cycle["key"], tz=config.tzinfo)
        away_now = _is_phone_away_from_home(config.data_dir, now_ms=int(now_ts * 1000))

        # 1. Evaluate DeskCoach stand-up alert (sleep-cycle water + away/sleep safe)
        wb_snap = build_workbench_summary(config)
        if not wb_snap.get("ok") and config.workbench_url:
            clean_wb_url = _sanitize_url_for_log(config.workbench_url)
            should_warn = False
            with _WB_WARN_LOCK:
                prev_ts = _LAST_WB_WARN_BY_URL.get(clean_wb_url, 0.0)
                if prev_ts <= 0.0 or abs(now_ts - prev_ts) >= 900.0:
                    _LAST_WB_WARN_BY_URL[clean_wb_url] = now_ts
                    should_warn = True
            if should_warn:
                logger.warning(
                    "WorkBench summary unavailable during mobile heartbeat (url=%s, token_configured=%s): %s",
                    clean_wb_url,
                    bool(config.workbench_owner_token),
                    wb_snap.get("error") or "unknown error",
                )
        coach = DeskCoach(config.data_dir)
        alert = coach.evaluate(
            binfo,
            pc_presence=pc,
            wb_summary=wb_snap if wb_snap.get("ok") else None,
            water_state=active_water,
            stress_info=sinfo,
            local_day=local_day,
            away_from_home=away_now,
        )
        if alert is not None:
            FocusSessionStore(config.data_dir).set_pending_alert(
                tab="break",
                title=alert.title,
                body=alert.body,
                reason=alert.reason,
            )
            commands.append(
                {
                    "type": "desk_alert",
                    "title": alert.title,
                    "body": alert.body,
                    "appName": alert.app_name,
                    "launchRpk": "com.jason.focus" if alert.launch_focus else "",
                    "reason": alert.reason,
                    "seatedMin": alert.seated_min,
                }
            )

        # 2. Evaluate adaptive dual-tier SmartSpO2 transitions + Stuck-ALL_DAY self-healing guard
        state_store = AutoPushStateStore(config.data_dir / "auto_push_state.json")
        coord = AutoPushCoordinator(state_store)
        try:
            from .smart_spo2 import evaluate_mobile_spo2_step

            spo2_cmds, spo2_status = evaluate_mobile_spo2_step(
                store,
                config,
                coord,
                binfo,
                pc,
                now_ts=now_ts,
            )
            commands.extend(spo2_cmds)
        except (OSError, sqlite3.Error, json.JSONDecodeError, ValueError, KeyError, TypeError) as exc:
            logger.warning("Mobile SmartSpO2 check error: %s", exc)

        # 2.5 Evaluate live circadian guardrails (02:30 focus cutoff + post-allnighter anti-noon lock-in)
        if alert is None and getattr(config, "circadian_guard_enabled", True):
            try:
                from .intervention_agent import evaluate_live_circadian_wrist_alert

                seated_now = coach.current_seated_minutes(band_state=binfo, now_ts=now_ts)
                circ_cmd = evaluate_live_circadian_wrist_alert(
                    store,
                    config,
                    band_state=binfo,
                    pc_presence=pc,
                    away_from_home=away_now,
                    state_coord=coord,
                    seated_min=seated_now,
                    now_ts=now_ts,
                )
                if circ_cmd is not None:
                    commands.append(circ_cmd)
            except (OSError, sqlite3.Error, json.JSONDecodeError, ValueError, KeyError, TypeError) as exc:
                logger.warning("Circadian guardrail check error: %s", exc)

        # 3. Change-driven silent WatchFace sync via `launch_rpk` + persisted one-shot autoClose.
        # On Mi Band 11 Vela OS, `@system.interconnect` messages to closed QuickApps are dropped,
        # so launching at most ONE dirty QuickApp (never during sleep/off-wrist, 5-min cooldown)
        # lets it request `get_summary`/`wb_today`, write `wf_data.txt`, mark synced, and autoClose!
        is_sleeping_or_off = (
            str(binfo.get("state") or "") in ("SLEEP", "SUSPECTED_SLEEP", "OFF_WRIST")
            or bool(binfo.get("sleep_signal"))
        )
        launched_sync_pkg = False
        if not is_sleeping_or_off:
            def _try_enqueue_wf_sync(pkg: str, snap_obj: dict[str, Any]) -> bool:
                h_val = content_hash(snap_obj)
                if coord.needs_push(pkg, h_val) and coord.can_mobile_launch(pkg, now_ts, cooldown_sec=300.0):
                    coord.arm_mobile_auto_close(pkg, now_ts, window_sec=25.0)
                    commands.append({"type": "launch_rpk", "packageId": pkg, "hash": h_val, "reason": "changed"})
                    return True
                return False

            try:
                h_sum = build_band_summary(store, config)
                if h_sum.get("ok") and h_sum.get("nutritionOnline", True):
                    launched_sync_pkg = _try_enqueue_wf_sync(HEALTH_PKG, h_sum)
            except (OSError, sqlite3.Error, json.JSONDecodeError, ValueError, KeyError, TypeError) as exc:
                logger.debug("Mobile outbox health check skipped: %s", exc)

            if not launched_sync_pkg and wb_snap.get("ok"):
                try:
                    _try_enqueue_wf_sync(WORKBENCH_PKG, wb_snap)
                except (OSError, json.JSONDecodeError, ValueError, KeyError, TypeError) as exc:
                    logger.debug("Mobile outbox workbench check skipped: %s", exc)

        # 4. Pop any queued one-shot OTA / raw protobuf commands (version-gated for v1.4.4+)
        try:
            queued = pop_mobile_outbox_commands(config.data_dir, app_version=rec["appVersion"])
            if queued:
                commands.extend(queued)
        except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
            logger.warning("Mobile outbox pop failed: %s", exc)

    out_hb: dict[str, Any] = {
        "ok": True,
        "mobileHost": rec,
        "commands": commands,
    }
    if spo2_status is not None:
        out_hb["spo2Scheduler"] = spo2_status
    return out_hb


def ingest_garmin_fit_upload(
    store: HealthRawStore,
    config: Config,
    raw_bytes: bytes,
    *,
    filename: str = "activity.fit",
    title: str = "",
    force_football: bool = False,
) -> dict[str, Any]:
    """Ingest a live Garmin `.FIT` upload, merge with concurrent Mi Band 11 HR/workouts, and expose to Health Connect.

    1. Archives raw `.FIT` immutably under `<data_dir>/raw_sports/`.
    2. Parses 1 Hz GPS/HR/speed/cadence + optional 25 Hz CIQ SensorLogger IMU via `garmin_fit.py`.
    3. Deduplicates/merges with any overlapping Mi Band 11 workout (±10 min) in `health_raw.db`
       (`source = 'merged_garmin935_miband11'` vs `'garmin_935_fit'`), filling missing HR from
       `health_raw.db` so Google Health Connect & 28d ACWR receive ONE unified workout with zero doubling.
    4. If soccer (or geometrically detected as a football pitch, or `force_football=True`), also
       analyzes and upserts the match into `football.db`.
    """
    from .football_bridge import get_football_store
    from .football_store import analyze_fit_bytes
    from .garmin_fit import parse_fit_bytes
    from .geo_calibration import classify_pitch_football_track
    from .imu_denoiser import clean_arm_swing_imu
    from .pro_sports import analyze_pro_workout
    from .raw_store import SportWorkoutRow, SportWorkoutSampleRow
    from .xiaomi_sports import write_workout_gpx

    parsed = parse_fit_bytes(raw_bytes)
    if not parsed.records and not parsed.accel_samples:
        raise ValueError("FIT 文件中没有有效运动记录或传感器数据")

    sha = hashlib.sha256(raw_bytes).hexdigest()
    st_sec = parsed.start_ts_utc or (parsed.records[0].ts_utc if parsed.records else parsed.accel_samples[0].ts_utc)
    en_sec = (
        parsed.records[-1].ts_utc
        if parsed.records
        else (parsed.accel_samples[-1].ts_utc if parsed.accel_samples else st_sec + (parsed.total_elapsed_s or 60.0))
    )
    st_ms = int(round(st_sec * 1000))
    en_ms = max(st_ms + 1000, int(round(en_sec * 1000)))
    dur_sec = max(1, int(round(parsed.total_elapsed_s or (en_sec - st_sec))))

    # 1. Immutable raw FIT archive
    raw_dir = config.data_dir / "raw_sports"
    raw_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.fromtimestamp(st_sec, tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    arch_path = raw_dir / f"{stamp}_{sha[:12]}.fit"
    if not arch_path.is_file():
        arch_path.write_bytes(raw_bytes)

    # 2. Check for overlapping Mi Band 11 workout (±10 min) so we merge instead of double-counting
    overlap = store.find_overlapping_workout(config.device_id, st_ms, en_ms, tolerance_ms=600_000)
    merged_with_band = False
    target_start_ms = st_ms
    if overlap is not None and not str(overlap.get("source") or "").startswith("archive_"):
        target_start_ms = int(overlap["start_ts_ms"])
        merged_with_band = True

    # Pull Mi Band 11 HR fallback when FIT has no HR (e.g., watch worn over sleeve without BLE HR broadcast)
    hr_from_fit = [r.hr for r in parsed.records if r.hr is not None]
    band_hr_map: dict[int, int] = {}
    band_hr_is_1hz = False
    if len(hr_from_fit) < max(5, len(parsed.records) // 5):
        min_1hz_samples = max(5, int(dur_sec * 0.25))
        try:
            with store.connect() as conn:
                s_hr_rows = conn.execute(
                    """
                    SELECT ts_sec, CAST(ROUND(AVG(heart_rate)) AS INTEGER) AS heart_rate
                    FROM sport_workout_samples
                    WHERE device_id = ? AND ts_sec >= ? AND ts_sec <= ?
                      AND heart_rate BETWEEN 40 AND 220
                      AND source != 'garmin_935_fit'
                    GROUP BY ts_sec
                    ORDER BY ts_sec ASC
                    """,
                    (config.device_id, int(st_sec) - 60, int(en_sec) + 60),
                ).fetchall()
                if len(s_hr_rows) >= min_1hz_samples:
                    for row in s_hr_rows:
                        band_hr_map[int(row["ts_sec"])] = int(row["heart_rate"])
                    band_hr_is_1hz = True
                else:
                    for row in conn.execute(
                        """
                        SELECT ts_ms, heart_rate FROM activity_minutes
                        WHERE device_id = ? AND ts_ms >= ? AND ts_ms <= ?
                          AND heart_rate BETWEEN 40 AND 220
                        ORDER BY ts_ms ASC
                        """,
                        (config.device_id, st_ms - 60_000, en_ms + 60_000),
                    ).fetchall():
                        band_hr_map[int(row["ts_ms"]) // 1000] = int(row["heart_rate"])
                    for row in s_hr_rows:
                        band_hr_map[int(row["ts_sec"])] = int(row["heart_rate"])
        except (sqlite3.Error, OSError, ValueError, TypeError):
            band_hr_map = {}

    def _lookup_band_hr(ts_s: int) -> int | None:
        if not band_hr_map:
            return None
        if ts_s in band_hr_map:
            return band_hr_map[ts_s]
        # Nearest within 60s
        best_k = min(band_hr_map.keys(), key=lambda k: abs(k - ts_s))
        return band_hr_map[best_k] if abs(best_k - ts_s) <= 60 else None

    # 3. Build 1 Hz samples & optional GPX mirror
    gps_pts: list[tuple[int, float, float, float | None, float | None, int | None]] = []
    sample_rows: list[SportWorkoutSampleRow] = []
    pro_sample_hrs: list[int | None] = []
    merged_hrs: list[int] = []
    max_spd_mps = 0.0
    for rec in parsed.records:
        ts_i = int(round(rec.ts_utc))
        hr_i = int(round(rec.hr)) if rec.hr is not None else _lookup_band_hr(ts_i)
        # Never persist upsampled 1-minute passive HR into 1 Hz `sport_workout_samples`
        # (prevents poisoning subsequent 1 Hz `00_v9` detection / `hr_resolution="1hz_band"` false lock!)
        persisted_sample_hr = int(round(rec.hr)) if rec.hr is not None else (hr_i if band_hr_is_1hz else None)
        if hr_i is not None and 35 <= hr_i <= 225:
            merged_hrs.append(hr_i)
        pro_sample_hrs.append(hr_i)
        spd = rec.speed_mps if (rec.speed_mps is not None and 0.0 <= rec.speed_mps <= 12.0) else None
        if spd is not None and spd > max_spd_mps:
            max_spd_mps = spd
        if rec.lat is not None and rec.lon is not None:
            gps_pts.append((ts_i, rec.lat, rec.lon, rec.altitude_m, spd, hr_i))
        sample_rows.append(
            SportWorkoutSampleRow(
                device_id=config.device_id,
                workout_start_ms=target_start_ms,
                ts_sec=ts_i,
                heart_rate=persisted_sample_hr,
                cadence_spm=int(round(rec.cadence_spm)) if rec.cadence_spm is not None else None,
                lat=rec.lat,
                lon=rec.lon,
                alt_m=rec.altitude_m,
                speed_mps=spd,
                source="garmin_935_fit",
            )
        )

    # Check geometric football pitch detection when GPS exists
    is_football = force_football or (parsed.sport in ("soccer", "football"))
    pitch_detect: dict[str, Any] | None = None
    if not is_football and len(gps_pts) >= 40:
        try:
            est_dist_km = (parsed.total_distance_m / 1000.0) if parsed.total_distance_m else 0.5
            det = classify_pitch_football_track([(p[1], p[2]) for p in gps_pts], est_dist_km, sport=parsed.sport)
            pitch_detect = det if isinstance(det, dict) else None
            if isinstance(det, dict) and det.get("isFootball"):
                is_football = True
        except (ValueError, TypeError, KeyError, ZeroDivisionError):
            pitch_detect = None

    ex_type = "soccer" if is_football else (
        {"running": "running", "cycling": "biking", "walking": "walking", "hiking": "hiking", "swimming": "swimming_pool"}.get(
            parsed.sport, "exercise_other"
        )
    )
    clean_title = title.strip() or (
        "足球 (佳明935)" if is_football else f"{parsed.sport} (佳明935 · {Path(filename).stem[:12]})"
    )

    saved_gpx_path: str | None = None
    if len(gps_pts) >= 5:
        gpx_dir = config.data_dir / "workouts_gpx"
        gpx_dir.mkdir(parents=True, exist_ok=True)
        gpx_file = write_workout_gpx(
            [{"tsSec": p[0], "lat": p[1], "lon": p[2], "alt": p[3]} for p in gps_pts],
            gpx_dir / f"{stamp}_garmin935_{ex_type}.gpx",
            name=clean_title,
        )
        saved_gpx_path = str(gpx_file)

    imu_summary: dict[str, Any] | None = None
    if len(parsed.accel_samples) >= 50:
        ax = [s.ax_mps2 for s in parsed.accel_samples]
        ay = [s.ay_mps2 for s in parsed.accel_samples]
        az = [s.az_mps2 for s in parsed.accel_samples]
        idur = parsed.accel_samples[-1].ts_utc - parsed.accel_samples[0].ts_utc
        ifs = round((len(parsed.accel_samples) - 1) / idur, 2) if idur > 0.2 else 25.0
        imu_summary = clean_arm_swing_imu(ax, ay, az, ifs).summary()

    hr_avg = int(round(sum(merged_hrs) / len(merged_hrs))) if merged_hrs else (int(round(parsed.avg_hr)) if parsed.avg_hr else (overlap.get("hr_avg") if overlap else None))
    hr_min = min(merged_hrs) if merged_hrs else (overlap.get("hr_min") if overlap else None)
    hr_max = max(merged_hrs) if merged_hrs else (int(round(parsed.max_hr)) if parsed.max_hr else (overlap.get("hr_max") if overlap else None))
    dist_m = int(round(parsed.total_distance_m)) if parsed.total_distance_m else (overlap.get("distance_m") if overlap else None)

    pro_metrics: dict[str, Any] | None = None
    if len(sample_rows) >= 30:
        try:
            rhr_p, hrmax_p = resolve_personal_hrr_baseline(store, config.device_id)
            pro_full = analyze_pro_workout(
                [
                    {
                        "ts_sec": sr.ts_sec,
                        "heart_rate": hr_eff,
                        "cadence_spm": sr.cadence_spm,
                        "alt_m": sr.alt_m,
                        "speed_mps": sr.speed_mps,
                    }
                    for sr, hr_eff in zip(sample_rows, pro_sample_hrs, strict=False)
                ],
                exercise_type=ex_type,
                rhr_bpm=rhr_p,
                hr_max_bpm=hrmax_p,
            )
            pro_metrics = {
                "hrTss": pro_full.get("hrTss"),
                "banisterTrimp": pro_full.get("banisterTrimp"),
                "seilerTid": pro_full.get("seilerTid"),
                "gap": pro_full.get("gap"),
                "aerobicDecoupling": pro_full.get("aerobicDecoupling"),
                "vo2maxSubmax": pro_full.get("vo2maxSubmax"),
                "vdotBestEffort": pro_full.get("vdotBestEffort"),
                "criticalSpeed": pro_full.get("criticalSpeed"),
                "metabolicPower": pro_full.get("metabolicPower"),
                "cyclingPower": pro_full.get("cyclingPower"),
                "hrr60": pro_full.get("hrr60"),
            }
        except (ValueError, TypeError, KeyError, ZeroDivisionError) as exc:
            logger.debug("Skipping pro_sports enrichment on FIT upload: %s", exc)

    meta_blob: dict[str, Any] = {
        "fitFile": arch_path.name,
        "fitSha256": sha[:16],
        "fitCrcValid": parsed.crc_valid,
        "mergedWithMiBand11": merged_with_band or bool(band_hr_map),
        "imu25Hz": imu_summary,
        "proMetrics": pro_metrics,
        "pitchDetect": pitch_detect,
    }
    src_tag = "merged_garmin935_miband11" if (merged_with_band or bool(band_hr_map)) else "garmin_935_fit"
    fit_gps_valid_sec = (
        sum(
            b[0] - a[0]
            for a, b in zip(gps_pts, gps_pts[1:], strict=False)
            if 0 < (b[0] - a[0]) <= 15
        )
        if len(gps_pts) >= 5
        else (int(overlap.get("gps_valid_sec") or 0) if overlap else 0)
    )
    workout_row = SportWorkoutRow(
        device_id=config.device_id,
        start_ts_ms=target_start_ms,
        end_ts_ms=max(en_ms, int(overlap["end_ts_ms"])) if overlap else en_ms,
        duration_sec=max(dur_sec, int(overlap["duration_sec"])) if overlap else dur_sec,
        exercise_type=ex_type,
        title=clean_title,
        calories=overlap.get("calories") if overlap else None,
        distance_m=dist_m,
        steps=overlap.get("steps") if overlap else None,
        hr_avg=hr_avg,
        hr_min=hr_min,
        hr_max=hr_max,
        speed_max_kmh=round(max_spd_mps * 3.6, 1) if max_spd_mps > 0 else None,
        hr_zones_json=json.dumps(meta_blob, ensure_ascii=False),
        has_gps=1 if len(gps_pts) >= 5 else (int(overlap.get("has_gps") or 0) if overlap else 0),
        gps_valid_sec=fit_gps_valid_sec,
        gpx_path=saved_gpx_path or (overlap.get("gpx_path") if overlap else None),
        source=src_tag,
    )
    store.upsert_sport_workouts([workout_row])
    if sample_rows:
        store.upsert_sport_workout_samples(sample_rows)

    # 4. Upsert into football.db when football match
    fb_match: dict[str, Any] | None = None
    if is_football and len(gps_pts) >= 10:
        fb = get_football_store(config)
        rhr_b, hrmax_b = resolve_personal_hrr_baseline(store, config.device_id)
        rec_fb = analyze_fit_bytes(
            raw_bytes,
            filename=filename,
            title=clean_title,
            tz=config.tzinfo,
            hr_rest=rhr_b,
            hr_max=hrmax_b,
            raw_store=store,
            device_id=config.device_id,
        )
        rec_geo = dict(rec_fb.get("geo") or {})
        rec_geo["source_path"] = f"raw_sports/{arch_path.name}"
        rec_fb["geo"] = rec_geo
        fb_match = fb.upsert_match(
            rec_fb,
            raw_bytes=raw_bytes,
            filename=arch_path.name,
            raw_store=store,
            device_id=config.device_id,
        )

    return {
        "ok": True,
        "archivedFile": arch_path.name,
        "workoutStartMs": target_start_ms,
        "source": src_tag,
        "mergedWithMiBand11": merged_with_band or bool(band_hr_map),
        "exerciseType": ex_type,
        "title": clean_title,
        "gpsPoints": len(gps_pts),
        "hrAvg": hr_avg,
        "hrMax": hr_max,
        "distanceM": dist_m,
        "imu25Hz": imu_summary,
        "proMetrics": pro_metrics,
        "footballMatch": fb_match,
        "healthConnectRecordId": f"miband11:sport:{target_start_ms}",
    }
