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
import json
import logging
import os
import shutil
import sqlite3
import struct
import threading
import time
import urllib.error
from datetime import datetime, timedelta, timezone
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
from .daemon import (
    HEALTH_PKG,
    WORKBENCH_PKG,
    AutoPushCoordinator,
    AutoPushStateStore,
    content_hash,
    handle_rpk_command,
)
from .desk_coach import DeskCoach, FocusSessionStore, load_pc_presence, load_pc_presence_window
from .football_store import FootballStore
from .raw_store import HealthRawStore
from .sleep_calibrator import auto_calibrate_recent_sleep_sessions
from .webhook_pusher import push_days_to_nutrition
from .workbench_bridge import build_workbench_summary
from .xiaomi_health import (
    ActivityFileId,
    commit_parsed_files,
    parse_activity_file,
    parse_hr_alert_file,
    save_raw_activity_bin,
)
from .xiaomi_proto import RpkAppRef

logger = logging.getLogger("miband_sync.mobile_bridge")

MOBILE_HOST_FILE = "mobile_host_state.json"
MOBILE_TIMELINE_FILE = "mobile_timeline.jsonl"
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
    except (OSError, json.JSONDecodeError):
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


def _atomic_write_json(path: Path, obj: dict[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(obj, ensure_ascii=False, indent=2) + "\n"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(payload)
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


def _load_workouts_for_export(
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
            except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, struct.error) as exc:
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
    if counts.get("sleep_sessions") or counts.get("activity_minutes"):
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
        except (OSError, urllib.error.URLError, ValueError, TypeError, RuntimeError) as exc:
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
    except (OSError, json.JSONDecodeError):
        return None
    return None


def _append_battery_history_if_needed(
    data_dir: Path,
    rec: dict[str, Any],
    *,
    tzinfo: Any,
    hourly_sec: float = 3600.0,
) -> dict[str, Any] | None:
    """Append a lightweight telemetry row to `battery_history.jsonl` on % change, conn change, or hourly anchor.

    Records paired notification forward/suppress counts so battery drain can be correlated directly
    against wrist vibration bursts without high-frequency log bloat.
    """
    bat = rec.get("battery")
    if not isinstance(bat, int) or not (0 <= bat <= 100):
        return None

    path = Path(data_dir) / BATTERY_HISTORY_FILE
    last = _read_last_jsonl_entry(path)
    ts = float(rec.get("ts") or time.time())
    conn = bool(rec.get("connected", False))

    reason = ""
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

    cur_notif = rec.get("notifCount")
    cur_supp = rec.get("notifSuppressed")
    notif_delta = None
    supp_delta = None
    if isinstance(cur_notif, int) and cur_notif >= 0:
        prev_n = last.get("notifCount") if isinstance(last, dict) else None
        if isinstance(prev_n, int) and prev_n >= 0:
            notif_delta = (cur_notif - prev_n) if cur_notif >= prev_n else cur_notif
        else:
            notif_delta = 0
    if isinstance(cur_supp, int) and cur_supp >= 0:
        prev_s = last.get("notifSuppressed") if isinstance(last, dict) else None
        if isinstance(prev_s, int) and prev_s >= 0:
            supp_delta = (cur_supp - prev_s) if cur_supp >= prev_s else cur_supp
        else:
            supp_delta = 0

    entry: dict[str, Any] = {
        "ts": round(ts, 1),
        "localTime": datetime.fromtimestamp(ts, tz=tzinfo).strftime("%Y-%m-%d %H:%M:%S"),
        "battery": bat,
        "connected": conn,
        "host": rec.get("host") or "",
        "appVersion": rec.get("appVersion") or "",
        "reason": reason,
    }
    if isinstance(cur_notif, int) and cur_notif >= 0:
        entry["notifCount"] = cur_notif
        entry["notifDelta"] = notif_delta
    if isinstance(cur_supp, int) and cur_supp >= 0:
        entry["notifSuppressed"] = cur_supp
        entry["suppressedDelta"] = supp_delta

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
            try:
                h_sum = build_band_summary(store, config)
                if h_sum.get("ok") and h_sum.get("nutritionOnline", True):
                    h_hash = content_hash(h_sum)
                    if coord.needs_push(HEALTH_PKG, h_hash) and coord.can_mobile_launch(
                        HEALTH_PKG, now_ts, cooldown_sec=300.0
                    ):
                        coord.arm_mobile_auto_close(HEALTH_PKG, now_ts, window_sec=25.0)
                        commands.append(
                            {
                                "type": "launch_rpk",
                                "packageId": HEALTH_PKG,
                                "hash": h_hash,
                                "reason": "changed",
                            }
                        )
                        launched_sync_pkg = True
            except (OSError, sqlite3.Error, json.JSONDecodeError, ValueError, KeyError, TypeError) as exc:
                logger.debug("Mobile outbox health check skipped: %s", exc)

            if not launched_sync_pkg:
                try:
                    if wb_snap.get("ok"):
                        w_hash = content_hash(wb_snap)
                        if coord.needs_push(WORKBENCH_PKG, w_hash) and coord.can_mobile_launch(
                            WORKBENCH_PKG, now_ts, cooldown_sec=300.0
                        ):
                            coord.arm_mobile_auto_close(WORKBENCH_PKG, now_ts, window_sec=25.0)
                            commands.append(
                                {
                                    "type": "launch_rpk",
                                    "packageId": WORKBENCH_PKG,
                                    "hash": w_hash,
                                    "reason": "changed",
                                }
                            )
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


def append_mobile_timeline_events(config: Config, events: list[dict[str, Any]]) -> dict[str, Any]:
    """Persist low-power phone context transitions (WiFi/geofence/activity/place) into JSONL with deduplication."""
    path = config.data_dir / MOBILE_TIMELINE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    seen_keys: set[tuple[int, str]] = set()
    if path.is_file():
        tail_lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()[-250:]
        for line in tail_lines:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                seen_keys.add((int(obj.get("tsMs") or 0), str(obj.get("kind") or "")))
            except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
                continue

    accepted = 0
    deduped = 0
    rows_to_write: list[str] = []
    for ev in events:
        if not isinstance(ev, dict):
            continue
        ts_ms = int(ev.get("tsMs") or ev.get("ts_ms") or int(time.time() * 1000))
        kind = str(ev.get("kind") or ev.get("type") or "").strip()[:32]
        if not kind:
            continue
        key = (ts_ms, kind)
        if key in seen_keys:
            deduped += 1
            continue
        seen_keys.add(key)
        lat_v = round(float(ev["lat"]), 5) if ev.get("lat") is not None else None
        lon_v = round(float(ev["lon"]), 5) if ev.get("lon") is not None else None
        place_v = str(ev.get("place") or "")[:48]
        if not place_v and lat_v is not None and lon_v is not None:
            try:
                from .geo_calibration import lookup_calibrated_place

                hit = lookup_calibrated_place(config.archive_dir, lat_v, lon_v)
                if hit and hit.get("name"):
                    place_v = str(hit["name"])[:48]
            except (sqlite3.Error, OSError, ValueError, TypeError):
                pass
        rec = {
            "tsMs": ts_ms,
            "kind": kind,  # wifi_home_exit, wifi_home_enter, geofence_enter, geofence_exit, activity, note
            "label": str(ev.get("label") or "")[:48],
            "place": place_v,
            "activity": str(ev.get("activity") or "")[:24],  # STILL, WALKING, RUNNING, IN_VEHICLE, ON_BICYCLE
            "wifiSsid": str(ev.get("wifiSsid") or "")[:40],
            "lat": lat_v,
            "lon": lon_v,
        }
        rows_to_write.append(json.dumps(rec, ensure_ascii=False, separators=(",", ":")))
        accepted += 1
    if rows_to_write:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(rows_to_write) + "\n")
    return {"ok": True, "accepted": accepted, "deduped": deduped}


def _load_mobile_events_window(data_dir: Path, start_ms: int, end_ms: int) -> list[dict[str, Any]]:
    path = Path(data_dir) / MOBILE_TIMELINE_FILE
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    seen: set[tuple[int, str]] = set()
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            ts = int(obj.get("tsMs") or 0)
            kind = str(obj.get("kind") or "")
            if start_ms <= ts <= end_ms:
                key = (ts, kind)
                if key in seen:
                    continue
                seen.add(key)
                out.append(obj)
        except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
            continue
    out.sort(key=lambda x: int(x.get("tsMs") or 0))
    return out


def _subtract_intervals(
    base: tuple[int, int],
    cutouts: list[tuple[int, int]],
    *,
    min_len_ms: int = 0,
) -> list[tuple[int, int]]:
    """Subtract a list of `[start, end]` intervals from `base`, returning disjoint slices >= `min_len_ms`."""
    b_start, b_end = base
    if b_end <= b_start:
        return []
    clipped = sorted(
        (max(b_start, a), min(b_end, b))
        for a, b in cutouts
        if b > b_start and a < b_end and b > a
    )
    if not clipped:
        return [(b_start, b_end)] if (b_end - b_start) >= min_len_ms else []

    merged: list[tuple[int, int]] = [clipped[0]]
    for a, b in clipped[1:]:
        pa, pb = merged[-1]
        if a <= pb:
            merged[-1] = (pa, max(pb, b))
        else:
            merged.append((a, b))

    rem: list[tuple[int, int]] = []
    cur = b_start
    for a, b in merged:
        if a > cur and (a - cur) >= min_len_ms:
            rem.append((cur, a))
        cur = max(cur, b)
    if b_end > cur and (b_end - cur) >= min_len_ms:
        rem.append((cur, b_end))
    return rem


def _load_hr_alerts_window(data_dir: Path, start_ms: int, end_ms: int) -> list[dict[str, Any]]:
    """Load Mi Band 11 High/Low HR Alert (`00_09_00_v2.bin`) episodes overlapping `[start_ms, end_ms]`."""
    raw_dir = Path(data_dir) / "raw_bin"
    if not raw_dir.is_dir():
        return []
    seen: set[tuple[int, int]] = set()
    out: list[dict[str, Any]] = []
    for p in sorted(raw_dir.glob("*_00_09_00_*.bin")):
        try:
            rec = parse_hr_alert_file(p.read_bytes())
        except (OSError, ValueError, struct.error):
            continue
        if not rec:
            continue
        a_ms = int(rec["startTsMs"])
        b_ms = int(rec["endTsMs"])
        if b_ms < start_ms or a_ms > end_ms:
            continue
        key = (a_ms, b_ms)
        if key in seen:
            continue
        seen.add(key)
        out.append(rec)
    out.sort(key=lambda r: int(r["startTsMs"]))
    return out


def _cluster_meals_for_day(
    meals: list[dict[str, Any]],
    start_ms: int,
    end_ms: int,
    *,
    gap_ms: int = 25 * 60_000,
) -> list[dict[str, Any]]:
    """Group nutrition meal items logged within `[start_ms, end_ms)` into dining episodes by `createdAtMs`."""
    in_day: list[dict[str, Any]] = []
    for m in meals:
        if not isinstance(m, dict):
            continue
        c_ms = int(m.get("createdAtMs") or 0)
        if start_ms <= c_ms < end_ms and int(m.get("kcal") or 0) > 0:
            in_day.append(m)
    if not in_day:
        return []
    in_day.sort(key=lambda m: (int(m["createdAtMs"]), str(m.get("mealId") or "")))

    groups: list[list[dict[str, Any]]] = [[in_day[0]]]
    for m in in_day[1:]:
        prev = groups[-1][-1]
        dt = int(m["createdAtMs"]) - int(prev["createdAtMs"])
        same_slot = bool(m.get("slot") and prev.get("slot") and m.get("slot") == prev.get("slot"))
        if dt <= (gap_ms if same_slot else 15 * 60_000):
            groups[-1].append(m)
        else:
            groups.append([m])

    clusters: list[dict[str, Any]] = []
    for grp in groups:
        first_ts = int(grp[0]["createdAtMs"])
        last_ts = int(grp[-1]["createdAtMs"])
        seg_end = min(end_ms, max(last_ts + 8 * 60_000, first_ts + (12 if len(grp) == 1 else 15) * 60_000))
        slots = [str(x.get("slot") or "").strip() for x in grp if str(x.get("slot") or "").strip()]
        slot = slots[0] if slots else "用餐"
        names = [str(x.get("name") or "").strip() for x in grp if str(x.get("name") or "").strip()]
        uniq_names = list(dict.fromkeys(names))
        if len(uniq_names) > 2:
            name_str = "+".join(uniq_names[:2]) + f" 等{len(uniq_names)}项"
        else:
            name_str = "+".join(uniq_names)
        kcal = sum(int(x.get("kcal") or 0) for x in grp)
        clusters.append(
            {
                "startTsMs": first_ts,
                "endTsMs": max(first_ts + 60_000, seg_end),
                "slot": slot,
                "nameSummary": name_str,
                "kcal": kcal,
                "itemCount": len(grp),
                "items": grp,
            }
        )
    return clusters


def build_day_activity_timeline(
    store: HealthRawStore,
    config: Config,
    *,
    date_str: str = "",
) -> dict[str, Any]:
    """Fuse 7 data sources into a non-overlapping, human-readable all-day personal behavior timeline:

    1. Band Sleep (`sleep_main` / `sleep_nap`, with Sleep HRV when present)
    2. Phone Home-LAN Wi-Fi / Geofence Outings (`outing`, auto-fused with meals eaten while away)
    3. Structured Workouts (`workout`: Kettlebell strength + Football matches)
    4. Native Mi Band 11 Breathing Mindfulness (`breathing`)
    5. Mi Band 11 High/Low HR Alerts (`hr_alert` from `00_09_00_v2.bin`)
    6. Standalone Clustered Meals (`meal`, grouped by real `createdAtMs`)
    7. Standalone Walking Bursts (`walk`, >= 80 steps outside sleep/outing/workout)
    8. Non-Overlapping PC Desk Work (`desk_work`, interval-subtracted against all higher-priority blocks)
    """
    tz = config.tzinfo
    now_local = datetime.now(tz)
    now_ms = int(now_local.timestamp() * 1000)
    day_str = (date_str or "").strip() or now_local.strftime("%Y-%m-%d")
    day_start = datetime.strptime(day_str, "%Y-%m-%d").replace(tzinfo=tz)
    day_end = day_start + timedelta(days=1)
    s_ms = int(day_start.timestamp() * 1000)
    e_ms = int(day_end.timestamp() * 1000)

    # Load all band minute samples for the day
    act_rows, _rhr = store.get_activity_window(config.device_id, s_ms, e_ms)

    def _window_stats(a_ms: int, b_ms: int) -> dict[str, Any]:
        sub = [r for r in act_rows if a_ms <= int(r.get("ts_ms") or 0) <= b_ms]
        steps = sum(int(r.get("steps") or 0) for r in sub)
        hrs = [int(r["heart_rate"]) for r in sub if r.get("heart_rate") and int(r["heart_rate"]) > 0]
        sts = [int(r["stress"]) for r in sub if r.get("stress") and 0 < int(r["stress"]) < 100]
        return {
            "steps": steps,
            "avgHr": round(sum(hrs) / len(hrs), 1) if hrs else None,
            "maxHr": max(hrs) if hrs else None,
            "avgStress": round(sum(sts) / len(sts), 1) if sts else None,
        }

    segments: list[dict[str, Any]] = []

    def _add_seg(
        a_ms: int,
        b_ms: int,
        kind: str,
        title: str,
        *,
        place: str = "",
        source: str = "",
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        if b_ms <= a_ms:
            return None
        dur = max(1, int(round((b_ms - a_ms) / 60_000.0)))
        st_dt = datetime.fromtimestamp(a_ms / 1000.0, tz=tz)
        en_dt = datetime.fromtimestamp(b_ms / 1000.0, tz=tz)
        stats = _window_stats(a_ms, b_ms)
        seg: dict[str, Any] = {
            "startTsMs": a_ms,
            "endTsMs": b_ms,
            "start": st_dt.strftime("%H:%M"),
            "end": en_dt.strftime("%H:%M"),
            "durationMin": dur,
            "kind": kind,
            "title": title,
            "place": place,
            "source": source,
            **stats,
        }
        if extra:
            for ek, ev in extra.items():
                if ev is not None:
                    seg[ek] = ev
        segments.append(seg)
        return seg

    # Pre-load clustered meals for this calendar day (using real createdAtMs) so outings can fuse them
    meal_clusters: list[dict[str, Any]] = []
    try:
        nut_bundle = fetch_health_connect_nutrition_bundle(config, days=3)
        meal_clusters = _cluster_meals_for_day(list(nut_bundle.get("meals") or []), s_ms, e_ms)
    except (OSError, urllib.error.URLError, json.JSONDecodeError, ValueError, KeyError, TypeError) as exc:
        logger.debug("Skipping nutrition fetch for timeline %s: %s", day_str, exc)
    consumed_meal_idx: set[int] = set()

    # 1. Sleep segments overlapping this calendar day (with HRV summary when present)
    sleep_ranges: list[tuple[int, int]] = []
    eps = store.list_merged_sleep_episodes(device_id=config.device_id, limit_rows=40, merge_gap_min=15)
    for ep in eps:
        st = int(ep["start_ts_ms"])
        wk = int(ep["wakeup_ts_ms"])
        if wk <= s_ms or st >= e_ms:
            continue
        tm = int(ep.get("total_min") or 0)
        kind = "sleep_main" if tm >= 180 else "sleep_nap"
        hrs = round(tm / 60.0, 1)
        hrv_avg = int(ep["hrv_avg"]) if ep.get("hrv_avg") is not None else None
        hrv_suffix = f" · HRV {hrv_avg}ms" if hrv_avg else ""
        lbl = f"主睡眠 ({hrs}h{hrv_suffix})" if kind == "sleep_main" else f"补觉小睡 ({hrs}h{hrv_suffix})"
        sa_s = max(st, s_ms)
        sb_s = min(wk, e_ms)
        if _add_seg(
            sa_s,
            sb_s,
            kind,
            lbl,
            place="居家",
            source="band_sleep",
            extra={"hrvAvg": hrv_avg},
        ) is not None:
            sleep_ranges.append((sa_s, sb_s))

    # 2a. Car Bluetooth driving segments (`car_bt_connect` -> `car_bt_disconnect`)
    mob_events = _load_mobile_events_window(config.data_dir, s_ms - 12 * 3600_000, e_ms)
    drive_start: dict[str, Any] | None = None
    driving_ranges: list[tuple[int, int]] = []
    for ev in mob_events:
        k = str(ev.get("kind") or "")
        ts = int(ev.get("tsMs") or 0)
        if k == "car_bt_connect":
            if drive_start is None:
                drive_start = ev
        elif k == "car_bt_disconnect":
            if drive_start is not None:
                da = max(int(drive_start["tsMs"]), s_ms)
                db = min(ts, e_ms)
                if db > da + 60_000:
                    car_name = str(drive_start.get("place") or drive_start.get("label") or "").strip()
                    title = f"驾车出行 · {car_name}" if car_name else "驾车出行"
                    _add_seg(da, db, "driving", title, place=car_name or "车内", source="phone_car_bt")
                    driving_ranges.append((da, db))
                drive_start = None
    if drive_start is not None:
        da = max(int(drive_start["tsMs"]), s_ms)
        db = min(e_ms, now_ms)
        if db > da + 60_000:
            car_name = str(drive_start.get("place") or drive_start.get("label") or "").strip()
            title = f"驾车中 · {car_name}" if car_name else "驾车中"
            _add_seg(da, db, "driving", title, place=car_name or "车内", source="phone_car_bt")
            driving_ranges.append((da, db))

    # 3. Structured Workouts (Native Band Sports + Kettlebell + Football)
    # Load before outings so outings subtract overlapping workouts instead of emitting duplicate stacked rows.
    workout_ranges: list[tuple[int, int]] = []
    workout_entries: list[tuple[int, int, dict[str, Any]]] = []
    timeline_workout_ends_ms: list[int] = []
    pre_day_workout_blocks: list[tuple[int, int]] = []
    for w in _load_workouts_for_export(
        config.data_dir,
        since_ms=s_ms - 6 * 3600_000,
        store=store,
        device_id=config.device_id,
    ):
        st = int(w["startTsMs"])
        en = int(w["endTsMs"])
        if (s_ms - 15 * 60_000) <= en <= e_ms:
            timeline_workout_ends_ms.append(en)
        if en <= s_ms or st >= e_ms:
            if en > (s_ms - 2 * 3600_000) and st < e_ms:
                pre_day_workout_blocks.append((st, en))
            continue
        notes = str(w.get("notes") or "").strip()
        title = str(w.get("title") or "运动训练")
        if notes:
            title = f"{title} · {notes}"
        wa = max(st, s_ms)
        wb = min(en, e_ms)
        w_seg = _add_seg(
            wa,
            wb,
            "workout",
            title,
            source=str(w.get("source") or "workout"),
            extra={"exerciseType": w.get("exerciseType"), "distanceM": w.get("distanceM")},
        )
        if w_seg is not None:
            workout_ranges.append((wa, wb))
            workout_entries.append((wa, wb, w_seg))

    # Pre-load PC Desk Work active blocks before outing resolution so Tailscale/VPN/Wi-Fi flaps
    # occurring while actively seated at the desktop PC are suppressed instead of hijacking `outing`.
    pc_rows = load_pc_presence_window(config.data_dir, s_ms / 1000.0, e_ms / 1000.0)
    active_pc = [p for p in pc_rows if p.get("active") and not p.get("locked") and int(p.get("idleSec", 999)) < 300]
    active_pc.sort(key=lambda p: float(p.get("ts") or 0.0))

    raw_pc_blocks: list[tuple[int, int]] = []
    blk_start: float | None = None
    blk_end: float | None = None
    for p in active_pc:
        ts = float(p.get("ts") or 0.0)
        if blk_start is None:
            blk_start = ts
            blk_end = ts
        elif ts - float(blk_end or ts) <= 8 * 60.0:
            blk_end = ts
        else:
            if float(blk_end or 0) - blk_start >= 10 * 60.0:
                raw_pc_blocks.append((max(s_ms, int(blk_start * 1000)), min(e_ms, int(float(blk_end) * 1000))))
            blk_start = ts
            blk_end = ts
    if blk_start is not None and blk_end is not None and (blk_end - blk_start) >= 10 * 60.0:
        raw_pc_blocks.append((max(s_ms, int(blk_start * 1000)), min(e_ms, int(float(blk_end) * 1000))))

    # 2b. Phone away-from-home & place/activity segments (subtract driving & workout intervals to avoid overlap)
    away_start: dict[str, Any] | None = None
    away_places: list[str] = []
    away_acts: list[str] = []

    def _emit_outing_slice(a_ms: int, b_ms: int, places: list[str], acts: list[str], *, ongoing: bool = False) -> None:
        if b_ms <= a_ms + 30_000:
            return
        # Fuse any meal clusters logged during this outing slice (with 5-min boundary grace)
        fused_meals: list[dict[str, Any]] = []
        for idx, mc in enumerate(meal_clusters):
            if idx in consumed_meal_idx:
                continue
            if (a_ms - 5 * 60_000) <= mc["startTsMs"] <= (b_ms + 5 * 60_000):
                consumed_meal_idx.add(idx)
                fused_meals.append(mc)
        place_txt = " / ".join(dict.fromkeys(p for p in places if p)) or ("外出中" if ongoing else "外出")
        act_txt = "·".join(dict.fromkeys(a for a in acts if a))
        meal_kcal = sum(int(m["kcal"]) for m in fused_meals)
        meal_desc = " / ".join(
            f"{m['slot']}{(' ' + m['nameSummary']) if m['nameSummary'] else ''}" for m in fused_meals
        )
        if meal_desc:
            base_lbl = f"外出 · {place_txt} · {meal_desc}" if place_txt not in ("外出", "外出中") else f"外出 · {meal_desc}"
            title = f"{base_lbl} ({meal_kcal} kcal)"
        elif place_txt != "外出":
            title = f"外出 · {place_txt}"
        elif act_txt:
            title = f"外出 ({act_txt})"
        else:
            title = "外出活动"
        _add_seg(
            a_ms,
            b_ms,
            "outing",
            title,
            place=place_txt,
            source="phone_wifi+nutrition+band" if fused_meals else "phone_wifi+band",
            extra={"kcal": meal_kcal} if meal_kcal > 0 else None,
        )

    def _emit_outing(raw_a_ms: int, raw_b_ms: int, places: list[str], acts: list[str], *, ongoing: bool = False) -> None:
        a_ms = max(raw_a_ms, s_ms)
        b_ms = min(raw_b_ms, e_ms)
        if b_ms <= a_ms + 30_000:
            return
        # Subtract driving, structured workouts, AND sleep intervals so a nighttime Android Doze
        # Wi-Fi disconnect can never overlap or overwrite a sleep block as "外出活动".
        sleep_ov_ms = sum(max(0, min(b_ms, sb) - max(a_ms, sa)) for sa, sb in sleep_ranges)
        pc_ov_ms = sum(max(0, min(b_ms, pb) - max(a_ms, pa)) for pa, pb in raw_pc_blocks)
        has_driving_evidence = any(min(b_ms, db) > max(a_ms, da) for da, db in driving_ranges)
        has_meal_in_span = any(
            idx not in consumed_meal_idx and (a_ms - 5 * 60_000) <= mc["startTsMs"] <= (b_ms + 5 * 60_000)
            for idx, mc in enumerate(meal_clusters)
        )
        has_context_evidence = bool(places or acts or has_driving_evidence or has_meal_in_span)

        # Guard against VPN / Tailscale exit-node / Wi-Fi toggle flaps while physically at home:
        # a bare `wifi_home_exit` with zero external context (no geofence/place, no WALKING/IN_VEHICLE,
        # no car BT, no meal) that overlaps active desktop PC use OR exhibits indoor-only band movement
        # (<150 steps and <4 steps/min when band telemetry is present) is a network toggle, not an outing.
        span_band_rows = [r for r in act_rows if a_ms <= int(r.get("ts_ms") or 0) <= b_ms]
        span_steps = sum(int(r.get("steps") or 0) for r in span_band_rows)
        span_min = max(1.0, (b_ms - a_ms) / 60_000.0)
        if not has_context_evidence:
            if (pc_ov_ms >= 5 * 60_000 or (pc_ov_ms / float(max(1, b_ms - a_ms))) >= 0.25) and (
                span_steps < 150 or (span_steps / span_min) < 5.0
            ):
                return
            if not ongoing and len(span_band_rows) >= 5 and span_steps < 150 and (span_steps / span_min) < 4.0:
                return

        cutouts = driving_ranges + workout_ranges + sleep_ranges + ([] if has_context_evidence else raw_pc_blocks)
        slices = _subtract_intervals((a_ms, b_ms), cutouts, min_len_ms=3 * 60_000) if cutouts else [(a_ms, b_ms)]
        if not slices and workout_entries:
            # Outing was fully covered by a structured workout (e.g. outdoor walk to breakfast):
            # fuse any logged meal onto the overlapping workout instead of emitting a duplicate stacked row.
            best_w: dict[str, Any] | None = None
            best_ov = 0
            for wa, wb, w_seg in workout_entries:
                ov = min(b_ms, wb) - max(a_ms, wa)
                if ov > best_ov:
                    best_ov = ov
                    best_w = w_seg
            if best_w is not None and best_ov > 0:
                fused_meals: list[dict[str, Any]] = []
                for idx, mc in enumerate(meal_clusters):
                    if idx in consumed_meal_idx:
                        continue
                    if (a_ms - 5 * 60_000) <= mc["startTsMs"] <= (b_ms + 5 * 60_000):
                        consumed_meal_idx.add(idx)
                        fused_meals.append(mc)
                if fused_meals:
                    meal_kcal = sum(int(m["kcal"]) for m in fused_meals)
                    meal_desc = " / ".join(
                        f"{m['slot']}{(' ' + m['nameSummary']) if m['nameSummary'] else ''}" for m in fused_meals
                    )
                    best_w["title"] = f"{best_w['title']} · 含{meal_desc} ({meal_kcal} kcal)"
                    best_w["kcal"] = int(best_w.get("kcal") or 0) + meal_kcal
                place_txt = " / ".join(dict.fromkeys(p for p in places if p))
                if place_txt and not best_w.get("place"):
                    best_w["place"] = place_txt
            return
        # Guard against phantom Android-Doze Wi-Fi sleep outings: if no place/activity/meal evidence
        # exists and the outing was heavily overlapped by sleep or had near-zero band steps with phone
        # screen continuously off, suppress the phantom slice.
        screen_on_ts = [int(e.get("tsMs") or 0) for e in mob_events if str(e.get("kind") or "") == "phone_screen_on"]
        screen_off_ts = [int(e.get("tsMs") or 0) for e in mob_events if str(e.get("kind") or "") == "phone_screen_off"]
        for idx_s, (sa, sb) in enumerate(slices):
            sl_ongoing = ongoing and idx_s == len(slices) - 1
            if not has_context_evidence and not sl_ongoing:
                st_slice = _window_stats(sa, sb)
                sl_steps = int(st_slice.get("steps") or 0)
                has_meal_in_slice = any(
                    idx not in consumed_meal_idx and (sa - 5 * 60_000) <= mc["startTsMs"] <= (sb + 5 * 60_000)
                    for idx, mc in enumerate(meal_clusters)
                )
                if not has_meal_in_slice:
                    # Drop zero-step tail left over from a Doze outing mostly inside sleep
                    if sleep_ov_ms >= 0.40 * (b_ms - a_ms) and sl_steps <= 15:
                        continue
                    # Drop >=20m pure-still screen-off phantom Doze disconnect (<=10 steps, no screen on)
                    has_still_evidence = sleep_ov_ms > 0 or bool(screen_off_ts) or len(span_band_rows) >= 10
                    if (
                        (sb - sa) >= 20 * 60_000
                        and sl_steps <= 10
                        and has_still_evidence
                        and not any(sa <= t <= sb for t in screen_on_ts)
                    ):
                        continue
            _emit_outing_slice(sa, sb, places, acts, ongoing=sl_ongoing)

    for ev in mob_events:
        k = str(ev.get("kind") or "")
        ts = int(ev.get("tsMs") or 0)
        if k == "wifi_home_exit":
            if away_start is None:
                away_start = ev
                away_places = []
                away_acts = []
                pl0 = str(ev.get("place") or "").strip()
                if pl0:
                    away_places.append(pl0)
        elif k == "wifi_home_enter":
            if away_start is not None:
                _emit_outing(int(away_start["tsMs"]), ts, away_places, away_acts)
                away_start = None
                away_places = []
                away_acts = []
        elif k in ("geofence_enter", "place_note", "note", "other_wifi_enter"):
            pl = str(ev.get("place") or ev.get("label") or ev.get("wifiSsid") or "").strip()
            if away_start is not None:
                if pl:
                    away_places.append(pl)
            elif pl and ts >= s_ms:
                _add_seg(ts, min(e_ms, ts + 15 * 60_000), "place", pl, place=pl, source="phone_place")
        elif k == "activity":
            act = str(ev.get("activity") or "").upper()
            cn_map = {"WALKING": "步行", "RUNNING": "跑步", "IN_VEHICLE": "乘车", "ON_BICYCLE": "骑行"}
            if act in cn_map and away_start is not None:
                away_acts.append(cn_map[act])
    if away_start is not None:
        end_cap = min(e_ms, now_ms)
        if end_cap > max(int(away_start["tsMs"]), s_ms) + 60_000:
            _emit_outing(int(away_start["tsMs"]), end_cap, away_places, away_acts, ongoing=True)

    # 4. Native Mi Band 11 Breathing / Mindfulness sessions
    mind_rows = store.list_mindfulness_sessions(config.device_id, since_ms=s_ms - 3600_000, limit=100)
    for mr in mind_rows:
        st = int(mr["start_ts_ms"])
        en = int(mr["end_ts_ms"])
        if en <= s_ms or st >= e_ms:
            continue
        dur_sec = max(1, int(mr.get("duration_sec") or ((en - st) // 1000)))
        hr_b = mr.get("hr_before")
        hr_a = mr.get("hr_after")
        dur_txt = f"{dur_sec // 60}分{dur_sec % 60}秒" if dur_sec >= 60 else f"{dur_sec}秒"
        hr_txt = f" · 心率 {hr_b}→{hr_a}" if (hr_b and hr_a) else ""
        _add_seg(
            max(st, s_ms),
            min(en, e_ms),
            "breathing",
            f"呼吸放松 ({dur_txt}{hr_txt})",
            source=str(mr.get("source") or "band_breathing"),
            extra={"hrBefore": hr_b, "hrAfter": hr_a},
        )

    # 5. Mi Band 11 High/Low Heart Rate Alerts (`00_09_00_v2.bin`)
    for al in _load_hr_alerts_window(config.data_dir, s_ms, e_ms):
        st = max(int(al["startTsMs"]), s_ms)
        en = min(int(al["endTsMs"]), e_ms)
        thr = int(al.get("thresholdBpm") or 0)
        peak = al.get("maxHr")
        if al.get("alertKind") == "high_hr":
            detail = f">{thr}" if thr else ""
            if peak:
                detail = f"{detail} · 峰值 {peak} bpm".strip(" ·")
            title = f"高心率警报 ({detail})" if detail else "高心率警报"
        else:
            title = f"心率异常警报 ({peak} bpm)" if peak else "心率异常警报"
        seg = _add_seg(
            st,
            en,
            "hr_alert",
            title,
            source="band_hr_alert",
            extra={"thresholdBpm": thr or None},
        )
        if seg is not None:
            if al.get("avgHr") is not None:
                seg["avgHr"] = al["avgHr"]
            if peak is not None:
                seg["maxHr"] = peak

    # 6. Standalone Clustered Meals (not already fused into an outing)
    for idx, mc in enumerate(meal_clusters):
        if idx in consumed_meal_idx:
            continue
        name_part = f" · {mc['nameSummary']}" if mc["nameSummary"] else ""
        title = f"{mc['slot']}{name_part} ({mc['kcal']} kcal)"
        _add_seg(
            mc["startTsMs"],
            mc["endTsMs"],
            "meal",
            title,
            source="nutrition_tracker",
            extra={"kcal": mc["kcal"], "mealCount": mc["itemCount"]},
        )

    # 6b. Layer A — Backend Auto-Workout Detection (%HRR + Band Motion + Phone ActivityRecognition)
    auto_blockers = list(pre_day_workout_blocks) + [
        (seg["startTsMs"], seg["endTsMs"])
        for seg in segments
        if seg["kind"] in ("sleep_main", "sleep_nap", "workout", "hr_alert", "breathing", "driving")
    ]
    rhr_bpm, hr_max_bpm = resolve_personal_hrr_baseline(
        store,
        config.device_id,
        fallback_rhr=_rhr,
        default_hr_max=getattr(config, "user_hr_max", 190),
    )
    rhr_base = int(round(rhr_bpm))
    phone_act_ivs = extract_phone_activity_intervals(mob_events, end_cap_ms=min(e_ms, now_ms))
    workout_ends_ms = sorted(
        set(timeline_workout_ends_ms + [int(seg["endTsMs"]) for seg in segments if seg["kind"] == "workout"])
    )
    # Include 2-hour pre-midnight activity lookback so unrecorded late-night cardio feeds Day 2's 15-min recovery guard
    pre_act_rows, _ = store.get_activity_window(config.device_id, max(0, s_ms - 2 * 3600_000), max(0, s_ms - 1))
    auto_act_rows = list(pre_act_rows) + list(act_rows)
    for aw in detect_auto_workouts(
        auto_act_rows,
        blocked_ranges=auto_blockers,
        post_workout_ends_ms=workout_ends_ms,
        phone_activity_intervals=phone_act_ivs,
        rhr_bpm=rhr_bpm,
        hr_max_bpm=hr_max_bpm,
        now_ms=now_ms,
        settled_only=False,
    ):
        aw_st = int(aw["startTsMs"])
        aw_en = int(aw["endTsMs"])
        if aw_en <= s_ms or aw_st >= e_ms:
            continue
        _add_seg(
            max(aw_st, s_ms),
            min(aw_en, e_ms),
            "workout",
            str(aw["title"]),
            source="auto_detected",
            extra={
                "autoDetected": True,
                "exerciseType": aw["exerciseType"],
                "distanceM": aw.get("distanceM"),
                "avgHrrPct": aw.get("avgHrrPct"),
                "peakHrrPct": aw.get("peakHrrPct"),
            },
        )

    # 7. Standalone significant walking bursts (>= 80 steps) not covered by sleep/outing/workout
    walk_blockers = [
        (seg["startTsMs"], seg["endTsMs"])
        for seg in segments
        if seg["kind"] in ("outing", "driving", "sleep_main", "sleep_nap", "workout")
    ]

    def _is_blocked_walk(a_ms: int, b_ms: int) -> bool:
        mid = (a_ms + b_ms) // 2
        return any(ba <= mid <= bb for ba, bb in walk_blockers)

    def _is_meaningful_walk(a_ms: int, b_ms: int, steps_n: int) -> bool:
        dur_m = max(1, int(round((b_ms - a_ms) / 60_000.0)))
        return steps_n >= 120 or (steps_n >= 80 and dur_m >= 3)

    walk_start: int | None = None
    walk_end: int | None = None
    walk_steps = 0
    for r in act_rows:
        ts = int(r.get("ts_ms") or 0)
        st_n = int(r.get("steps") or 0)
        if st_n >= 15:
            if walk_start is None:
                walk_start = ts
                walk_end = ts + 60_000
                walk_steps = st_n
            elif ts - (walk_end or ts) <= 3 * 60_000:
                walk_end = ts + 60_000
                walk_steps += st_n
            else:
                w_end = walk_end or (walk_start + 60_000)
                if _is_meaningful_walk(walk_start, w_end, walk_steps) and not _is_blocked_walk(walk_start, w_end):
                    _add_seg(walk_start, w_end, "walk", f"步行活动 ({walk_steps}步)", source="band_steps")
                walk_start = ts
                walk_end = ts + 60_000
                walk_steps = st_n
    if walk_start is not None:
        w_end = walk_end or (walk_start + 60_000)
        if _is_meaningful_walk(walk_start, w_end, walk_steps) and not _is_blocked_walk(walk_start, w_end):
            _add_seg(walk_start, w_end, "walk", f"步行活动 ({walk_steps}步)", source="band_steps")

    # 8. PC Desk Work blocks + Deterministic In-Desk Sedentary Break Activities (`desk_break`)
    # (`raw_pc_blocks` was already pre-loaded above Step 2b to suppress VPN/Wi-Fi flaps during desk work.)
    # 8a. Explicit Guided Desk Breaks (`focus_state.json` breakHistory + legacy lastBreakTs)
    #     and DeskCoach acknowledged breaks (`desk_coach_state.json` breakLog + legacy lastBreakTs)
    recorded_break_centers: list[int] = []
    non_desk_blockers = [
        (seg["startTsMs"], seg["endTsMs"])
        for seg in segments
        if seg["kind"] in ("sleep_main", "sleep_nap", "outing", "driving", "workout", "breathing")
    ]
    focus_raw = _read_json(config.data_dir / "focus_state.json")
    f_breaks: list[dict[str, Any]] = []
    if isinstance(focus_raw.get("breakHistory"), list):
        f_breaks.extend([x for x in focus_raw["breakHistory"] if isinstance(x, dict)])
    last_f_ts = float(focus_raw.get("lastBreakTs") or 0.0)
    if last_f_ts > 1_700_000_000 and not any(abs(float(x.get("ts") or 0.0) - last_f_ts) < 60.0 for x in f_breaks):
        f_breaks.append(
            {
                "ts": last_f_ts,
                "durationSec": 120,
                "activeScore": int(focus_raw.get("lastBreakScore") or 0),
                "walkSteps": int(focus_raw.get("lastBreakWalkSteps") or 0),
                "stepAudit": str(focus_raw.get("lastBreakStepAudit") or ""),
            }
        )
    for fb in f_breaks:
        end_ts = float(fb.get("ts") or 0.0)
        if end_ts <= 1_700_000_000:
            continue
        dur_sec = max(60, int(fb.get("durationSec") or 120))
        b_en_ms = int(round(end_ts * 1000))
        b_st_ms = b_en_ms - dur_sec * 1000
        if b_en_ms <= s_ms or b_st_ms >= e_ms:
            continue
        sc = int(fb.get("activeScore") or 0)
        ws_n = int(fb.get("walkSteps") or 0)
        band_break_steps = sum(
            int(r.get("steps") or 0)
            for r in act_rows
            if (b_st_ms - 60_000) <= int(r.get("ts_ms") or 0) <= (b_en_ms + 120_000)
        )
        eff_steps = max(ws_n, band_break_steps)
        detail_bits: list[str] = []
        if sc > 0:
            detail_bits.append(f"活动度{sc}%")
        if eff_steps > 0:
            detail_bits.append(f"{eff_steps}步")
        audit_s = str(fb.get("stepAudit") or "").strip()
        if audit_s and not detail_bits:
            detail_bits.append(audit_s)
        lbl = f"起身拉伸 ({' · '.join(detail_bits)})" if detail_bits else "起身拉伸 (2分钟)"
        _add_seg(
            max(s_ms, b_st_ms),
            min(e_ms, b_en_ms),
            "desk_break",
            lbl,
            place="书房",
            source="focus_break",
            extra={"activeScore": sc or None, "steps": eff_steps or None},
        )
        recorded_break_centers.append((b_st_ms + b_en_ms) // 2)

    coach_raw = _read_json(config.data_dir / "desk_coach_state.json")
    c_breaks: list[tuple[float, str]] = []
    if isinstance(coach_raw.get("breakLog"), list):
        for item in coach_raw["breakLog"]:
            if isinstance(item, dict) and float(item.get("ts") or 0.0) > 1_700_000_000:
                c_breaks.append((float(item["ts"]), str(item.get("source") or "")))
    last_c_ts = float(coach_raw.get("lastBreakTs") or 0.0)
    if last_c_ts > 1_700_000_000 and not any(abs(t - last_c_ts) < 60.0 for t, _ in c_breaks):
        c_breaks.append((last_c_ts, "manual"))
    for c_ts, c_src in c_breaks:
        b_en_ms = int(round(c_ts * 1000))
        b_st_ms = b_en_ms - 120_000
        if b_en_ms <= s_ms or b_st_ms >= e_ms:
            continue
        mid = (b_st_ms + b_en_ms) // 2
        if any(ba <= mid <= bb for ba, bb in non_desk_blockers):
            continue
        if any(abs(mid - prev_mid) <= 4 * 60_000 for prev_mid in recorded_break_centers):
            continue
        # Only slice `desk_work` for `pc_away_break` when the band corroborates actual movement (>=15 steps);
        # passive mouse/keyboard pauses reset DeskCoach live timers without fragmenting the daily timeline.
        band_break_steps = sum(
            int(r.get("steps") or 0)
            for r in act_rows
            if (b_st_ms - 180_000) <= int(r.get("ts_ms") or 0) <= (b_en_ms + 180_000)
        )
        if c_src == "pc_away_break" and band_break_steps < 15:
            continue
        lbl = f"久坐起身活动 ({band_break_steps}步)" if band_break_steps >= 15 else "久坐起身活动 (已打卡)"
        _add_seg(
            max(s_ms, b_st_ms),
            min(e_ms, b_en_ms),
            "desk_break",
            lbl,
            place="书房",
            source="desk_coach",
            extra={"steps": band_break_steps} if band_break_steps >= 15 else None,
        )
        recorded_break_centers.append(mid)

    # 8b. Deterministic Stand-Up / Walk Micro-Breaks inside PC Desk Work (`steps >= 20` within 1-6m)
    if raw_pc_blocks:
        desk_break_blockers = [
            (seg["startTsMs"] - 120_000, seg["endTsMs"] + 120_000)
            for seg in segments
            if seg["kind"] in ("sleep_main", "sleep_nap", "outing", "driving", "workout", "walk", "meal", "desk_break", "breathing")
        ]

        def _inside_pc_block(a_ms: int, b_ms: int) -> bool:
            mid = (a_ms + b_ms) // 2
            return any((pa - 120_000) <= mid <= (pb + 120_000) for pa, pb in raw_pc_blocks)

        def _blocked_desk_break(a_ms: int, b_ms: int) -> bool:
            mid = (a_ms + b_ms) // 2
            return any(ba <= mid <= bb for ba, bb in desk_break_blockers)

        db_start: int | None = None
        db_end: int | None = None
        db_steps = 0
        for r in act_rows:
            ts = int(r.get("ts_ms") or 0)
            st_n = int(r.get("steps") or 0)
            if st_n >= 10:
                if db_start is None:
                    db_start = ts
                    db_end = ts + 60_000
                    db_steps = st_n
                elif ts - (db_end or ts) <= 3 * 60_000:
                    db_end = ts + 60_000
                    db_steps += st_n
                else:
                    d_end = db_end or (db_start + 60_000)
                    if db_steps >= 20 and _inside_pc_block(db_start, d_end) and not _blocked_desk_break(db_start, d_end):
                        _add_seg(
                            db_start,
                            d_end,
                            "desk_break",
                            f"久坐起身活动 ({db_steps}步)",
                            place="书房",
                            source="band_steps+pc",
                            extra={"steps": db_steps},
                        )
                    db_start = ts
                    db_end = ts + 60_000
                    db_steps = st_n
        if db_start is not None:
            d_end = db_end or (db_start + 60_000)
            if db_steps >= 20 and _inside_pc_block(db_start, d_end) and not _blocked_desk_break(db_start, d_end):
                _add_seg(
                    db_start,
                    d_end,
                    "desk_break",
                    f"久坐起身活动 ({db_steps}步)",
                    place="书房",
                    source="band_steps+pc",
                    extra={"steps": db_steps},
                )

    higher_priority_ranges = [(seg["startTsMs"], seg["endTsMs"]) for seg in segments]
    for b_a, b_b in raw_pc_blocks:
        for sl_a, sl_b in _subtract_intervals((b_a, b_b), higher_priority_ranges, min_len_ms=5 * 60_000):
            _add_seg(sl_a, sl_b, "desk_work", "书房办公", place="书房", source="pc_heartbeat+band")

    # 9. Adaptive Bed Rest / Lying-Down Rest (`bed_rest`: distinguishes `卧床刷手机` vs `闭目静休` vs `卧床休息`)
    # Uses personal same-day sleep HR and desk-work HR baselines + zero/low-step continuity (>=12m)
    # + optional Android phone screen-on/off events (`phone_screen_on` / `phone_screen_off`).
    def _med(vals: list[float]) -> float:
        sv = sorted(vals)
        n = len(sv)
        mid = n // 2
        return float(sv[mid]) if (n % 2 == 1) else 0.5 * (sv[mid - 1] + sv[mid])

    sleep_ranges_for_ref = [(seg["startTsMs"], seg["endTsMs"]) for seg in segments if seg["kind"] in ("sleep_main", "sleep_nap")]
    sleep_and_breath_ranges = [
        (seg["startTsMs"], seg["endTsMs"])
        for seg in segments
        if seg["kind"] in ("sleep_main", "sleep_nap", "breathing")
    ]
    desk_ranges_for_ref = [(seg["startTsMs"], seg["endTsMs"]) for seg in segments if seg["kind"] == "desk_work"]
    sleep_hrs = [
        float(r["heart_rate"])
        for r in act_rows
        if r.get("heart_rate") and int(r["heart_rate"]) > 0 and int(r.get("is_worn") if r.get("is_worn") is not None else 1) != 0
        and any(a <= int(r.get("ts_ms") or 0) <= b for a, b in sleep_ranges_for_ref)
    ]
    desk_hrs = [
        float(r["heart_rate"])
        for r in act_rows
        if r.get("heart_rate") and int(r["heart_rate"]) > 0 and int(r.get("steps") or 0) == 0
        and int(r.get("is_worn") if r.get("is_worn") is not None else 1) != 0
        and any(a <= int(r.get("ts_ms") or 0) <= b for a, b in desk_ranges_for_ref)
    ]
    sleep_hr_ref = _med(sleep_hrs) if len(sleep_hrs) >= 15 else float(rhr_base)
    desk_hr_ref = _med(desk_hrs) if len(desk_hrs) >= 10 else None
    if desk_hr_ref is not None and desk_hr_ref >= sleep_hr_ref + 12.0:
        bed_hr_ceil = min(desk_hr_ref - 4.0, sleep_hr_ref + 0.72 * (desk_hr_ref - sleep_hr_ref))
    else:
        bed_hr_ceil = sleep_hr_ref + 14.0
    bed_hr_ceil = max(62.0, min(90.0, bed_hr_ceil))
    # Corroborated ceiling when strict non-desk stillness (0 steps, low motion, PC idle) co-occurs
    # with sustained phone scrolling or evening/pre-sleep rest (tolerates +8..+12 bpm cold/illness HR).
    elevated_bed_hr_ceil = max(bed_hr_ceil, min(84.0, sleep_hr_ref + 15.0))

    # Reconstruct phone screen-on intervals from `mob_events`
    screen_intervals: list[tuple[int, int]] = []
    has_screen_telemetry = False
    scr_open_ms: int | None = None
    for ev in mob_events:
        k = str(ev.get("kind") or "")
        ts_e = int(ev.get("tsMs") or 0)
        if k == "phone_screen_on":
            has_screen_telemetry = True
            if scr_open_ms is None:
                scr_open_ms = ts_e
        elif k == "phone_screen_off":
            has_screen_telemetry = True
            if scr_open_ms is not None and ts_e > scr_open_ms:
                a_c = max(s_ms, scr_open_ms)
                b_c = min(e_ms, ts_e)
                if b_c > a_c:
                    screen_intervals.append((a_c, b_c))
            scr_open_ms = None
    if scr_open_ms is not None:
        a_c = max(s_ms, scr_open_ms)
        b_c = min(e_ms, now_ms, scr_open_ms + 3 * 3600_000)
        if b_c > a_c:
            screen_intervals.append((a_c, b_c))

    def _minute_screen_on(ts_ms: int) -> bool:
        m_end = ts_ms + 60_000
        for sa, sb in screen_intervals:
            ov = min(m_end, sb) - max(ts_ms, sa)
            if ov >= 20_000:
                return True
        return False

    bed_blockers = [(seg["startTsMs"], seg["endTsMs"]) for seg in segments]

    def _is_bed_blocked(ts_ms: int) -> bool:
        return any(a <= ts_ms < b for a, b in bed_blockers)

    def _has_blocker_between(a_ms: int, b_ms: int) -> bool:
        return any(ba < b_ms and bb > a_ms for ba, bb in bed_blockers)

    bed_runs: list[list[dict[str, Any]]] = []
    cur_bed: list[dict[str, Any]] = []
    for r in act_rows:
        ts_m = int(r.get("ts_ms") or 0)
        if _is_bed_blocked(ts_m):
            if cur_bed:
                bed_runs.append(cur_bed)
                cur_bed = []
            continue
        worn_m = int(r.get("is_worn") if r.get("is_worn") is not None else 1)
        hr_m = int(r.get("heart_rate") or 0)
        st_m = int(r.get("steps") or 0)
        int_m = int(r.get("raw_intensity") or 0)
        is_cand = (
            worn_m != 0
            and 35 <= hr_m <= (elevated_bed_hr_ceil + 4.0)
            and st_m <= 5
            and int_m <= 2
        )
        if is_cand:
            if not cur_bed:
                cur_bed = [r]
            else:
                prev_ts = int(cur_bed[-1]["ts_ms"])
                gap_ms = ts_m - prev_ts
                if gap_ms <= 3 * 60_000 and not _has_blocker_between(prev_ts + 60_000, ts_m):
                    cur_bed.append(r)
                else:
                    bed_runs.append(cur_bed)
                    cur_bed = [r]
        else:
            # Allow a single brief reposition/shift minute if run resumes immediately without blocker
            if cur_bed and (ts_m - int(cur_bed[-1]["ts_ms"])) > 3 * 60_000:
                bed_runs.append(cur_bed)
                cur_bed = []
    if cur_bed:
        bed_runs.append(cur_bed)

    def _emit_bed_slice(sub_rows: list[dict[str, Any]], *, screen_flags: list[bool] | None) -> None:
        if len(sub_rows) < 12:
            return
        a_ms = int(sub_rows[0]["ts_ms"])
        b_ms = int(sub_rows[-1]["ts_ms"]) + 60_000
        for ba, _bb in bed_blockers:
            if a_ms < ba < b_ms:
                b_ms = ba
        dur_m = max(1, int(round((b_ms - a_ms) / 60_000.0)))
        if dur_m < 12:
            return
        full_win = [x for x in act_rows if a_ms <= int(x.get("ts_ms") or 0) < b_ms]
        if not full_win:
            return
        hrs = [float(x["heart_rate"]) for x in full_win if x.get("heart_rate") and int(x["heart_rate"]) > 0]
        if len(hrs) < 10:
            return
        med_hr = _med(hrs)
        tot_steps = sum(int(x.get("steps") or 0) for x in full_win)
        zero_ratio = sum(1 for x in full_win if int(x.get("steps") or 0) == 0) / float(len(full_win))
        if zero_ratio < 0.85 or tot_steps > max(25, dur_m):
            return
        intens = [int(x.get("raw_intensity") or 0) for x in full_win]
        mean_int = sum(intens) / float(len(intens))
        if mean_int > 0.65:
            return
        scr_ratio_pre = (
            (sum(1 for f in screen_flags if f) / float(max(1, len(screen_flags))))
            if screen_flags is not None
            else 0.0
        )
        a_loc = datetime.fromtimestamp(a_ms / 1000.0, tz=tz)
        near_sleep_or_breath = any(
            (a_ms - 30 * 60_000) <= bb and (b_ms + 30 * 60_000) >= ba
            for ba, bb in sleep_and_breath_ranges
        )
        strong_still = dur_m >= 20 and zero_ratio >= 0.92 and tot_steps <= 10 and mean_int <= 0.35
        corroborated = strong_still and (
            scr_ratio_pre >= 0.35 or a_loc.hour >= 20 or a_loc.hour < 8 or near_sleep_or_breath
        )
        eff_hr_ceil = elevated_bed_hr_ceil if corroborated else bed_hr_ceil
        if med_hr > eff_hr_ceil:
            return
        int_pos_ratio = sum(1 for v in intens if v > 0) / float(len(intens))
        avg_hr_i = int(round(sum(hrs) / float(len(hrs))))

        if screen_flags is not None:
            scr_min = sum(1 for f in screen_flags if f)
            scr_ratio = scr_min / float(max(1, len(screen_flags)))
            if scr_ratio >= 0.35:
                sub_kind = "bed_phone"
                title = f"卧床刷手机 (均心率 {avg_hr_i} · 亮屏 {scr_min}分)"
            elif scr_ratio <= 0.15 and int_pos_ratio <= 0.20:
                sub_kind = "bed_quiet"
                title = f"闭目静休 (均心率 {avg_hr_i})"
            else:
                sub_kind = "bed_rest"
                title = f"卧床休息 (均心率 {avg_hr_i} · 亮屏 {scr_min}分)" if scr_min > 0 else f"卧床休息 (均心率 {avg_hr_i})"
            src = "band_hr+phone_screen"
            extra = {
                "restSubKind": sub_kind,
                "phoneScreenMin": scr_min,
                "wristActivePct": round(int_pos_ratio * 100.0, 1),
            }
        else:
            if int_pos_ratio <= 0.10 and med_hr <= (sleep_hr_ref + 8.0):
                sub_kind = "bed_quiet"
                title = f"卧床静休 (均心率 {avg_hr_i})"
            else:
                sub_kind = "bed_rest"
                title = f"卧床休息 (均心率 {avg_hr_i})"
            src = "band_hr+motion"
            extra = {
                "restSubKind": sub_kind,
                "wristActivePct": round(int_pos_ratio * 100.0, 1),
            }
        _add_seg(a_ms, b_ms, "bed_rest", title, place="家", source=src, extra=extra)

    for run in bed_runs:
        if len(run) < 12:
            continue
        if not has_screen_telemetry:
            _emit_bed_slice(run, screen_flags=None)
            continue

        # Smooth brief <=3 min screen blinks inside a bed_rest block, then split ONLY when
        # contiguous screen-ON (>=15m) and screen-OFF (>=15m) sub-blocks both exist cleanly.
        raw_flags = [_minute_screen_on(int(x["ts_ms"])) for x in run]
        sm_flags = list(raw_flags)
        n_f = len(sm_flags)
        i = 0
        while i < n_f:
            j = i
            while j < n_f and sm_flags[j] == sm_flags[i]:
                j += 1
            if (j - i) <= 3 and i > 0 and j < n_f and sm_flags[i - 1] == sm_flags[j]:
                for k_i in range(i, j):
                    sm_flags[k_i] = sm_flags[i - 1]
            i = j

        # Identify major runs of smoothed screen state
        sub_spans: list[tuple[int, int, bool]] = []
        i = 0
        while i < n_f:
            j = i
            while j < n_f and sm_flags[j] == sm_flags[i]:
                j += 1
            sub_spans.append((i, j, sm_flags[i]))
            i = j
        major_spans = [sp for sp in sub_spans if (sp[1] - sp[0]) >= 15]
        if len(major_spans) >= 2 and any(sp[2] for sp in major_spans) and any(not sp[2] for sp in major_spans):
            # Merge any short trailing/leading transitional sliver into its neighboring major span
            merged_bounds: list[tuple[int, int]] = []
            for idx_m, (sa, _sb, _st) in enumerate(major_spans):
                lo = 0 if idx_m == 0 else sa
                hi = n_f if idx_m == len(major_spans) - 1 else major_spans[idx_m + 1][0]
                merged_bounds.append((lo, hi))
            for lo, hi in merged_bounds:
                _emit_bed_slice(run[lo:hi], screen_flags=raw_flags[lo:hi])
        else:
            _emit_bed_slice(run, screen_flags=raw_flags)

    segments.sort(key=lambda s: (s["startTsMs"], s["endTsMs"]))
    total_steps = sum(int(r.get("steps") or 0) for r in act_rows)
    band_steps = total_steps
    try:
        with store.connect() as conn:
            drow = conn.execute(
                "SELECT steps FROM daily_summaries WHERE device_id = ? AND day_date = ?",
                (config.device_id, day_str),
            ).fetchone()
            if drow and drow["steps"] is not None:
                band_steps = max(total_steps, int(drow["steps"]))
    except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
        logger.debug("Skipping daily_summaries step lookup for %s: %s", day_str, exc)

    today_str = now_local.strftime("%Y-%m-%d")
    water_cnt = 0
    water_ml = 0
    water_daily_cnt = 0
    water_daily_ml = 0
    water_target = 8
    sleep_cycle_meta: dict[str, Any] | None = None
    try:
        for wd in load_water_daily_summary(config.data_dir, tz=tz, days=7):
            if wd.get("dayDate") == day_str:
                water_daily_cnt = int(wd.get("count") or 0)
                water_daily_ml = int(wd.get("volumeMl") or 0)
                break
        if day_str == today_str:
            cyc = resolve_sleep_cycle(store, config, today_str=today_str)
            sleep_cycle_meta = {
                "key": cyc.get("key"),
                "anchorLabel": cyc.get("anchorLabel"),
                "mode": cyc.get("mode"),
            }
            ws = sync_water_state_cycle(config.data_dir, str(cyc.get("key") or ""), tz=tz)
            water_target = max(1, int(ws.get("target") or 8))
            water_cnt = int(ws.get("count") or 0)
            water_ml = water_cnt * 250
        else:
            ws = load_water_state(config.data_dir, "")
            if ws and int(ws.get("target") or 0) > 0:
                water_target = int(ws["target"])
            water_cnt = water_daily_cnt
            water_ml = water_daily_ml
    except (OSError, json.JSONDecodeError, ValueError, TypeError, KeyError) as exc:
        logger.debug("Skipping hydration enrichment in timeline for %s: %s", day_str, exc)

    latest_hr: int | None = None
    latest_spo2: int | None = None
    latest_stress: int | None = None
    for r in reversed(act_rows):
        if latest_hr is None and r.get("heart_rate") and int(r["heart_rate"]) > 0:
            latest_hr = int(r["heart_rate"])
        if latest_spo2 is None and r.get("spo2") and 50 <= int(r["spo2"]) <= 100:
            latest_spo2 = int(r["spo2"])
        if latest_stress is None and r.get("stress") and 0 < int(r["stress"]) < 100:
            latest_stress = int(r["stress"])
        if latest_hr is not None and latest_spo2 is not None and latest_stress is not None:
            break
    sleep_hrv = next((int(s["hrvAvg"]) for s in segments if s["kind"] in ("sleep_main", "sleep_nap") and s.get("hrvAvg")), None)
    if sleep_hrv is None:
        try:
            sleep_hrv = store.get_day_sleep_hrv_avg(config.device_id, day_str)
        except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
            logger.debug("Skipping sleep HRV lookup in timeline for %s: %s", day_str, exc)
    mob_host = load_mobile_host_state(config.data_dir) or {}

    summary = {
        "sleepMin": sum(int(s["durationMin"]) for s in segments if s["kind"] in ("sleep_main", "sleep_nap")),
        "deskWorkMin": sum(int(s["durationMin"]) for s in segments if s["kind"] == "desk_work"),
        "deskBreakCount": sum(1 for s in segments if s["kind"] == "desk_break"),
        "deskBreakMin": sum(int(s["durationMin"]) for s in segments if s["kind"] == "desk_break"),
        "deskBreakSteps": sum(int(s.get("steps") or 0) for s in segments if s["kind"] == "desk_break"),
        "outingMin": sum(int(s["durationMin"]) for s in segments if s["kind"] == "outing"),
        "drivingMin": sum(int(s["durationMin"]) for s in segments if s["kind"] == "driving"),
        "walkMin": sum(int(s["durationMin"]) for s in segments if s["kind"] == "walk"),
        "walkSteps": sum(int(s["steps"]) for s in segments if s["kind"] == "walk"),
        "workoutMin": sum(int(s["durationMin"]) for s in segments if s["kind"] == "workout"),
        "bedRestMin": sum(int(s["durationMin"]) for s in segments if s["kind"] == "bed_rest"),
        "bedPhoneMin": sum(int(s.get("phoneScreenMin") or 0) for s in segments if s["kind"] == "bed_rest"),
        "breathingMin": sum(int(s["durationMin"]) for s in segments if s["kind"] == "breathing"),
        "hrAlertCount": sum(1 for s in segments if s["kind"] == "hr_alert"),
        "mealCount": len(meal_clusters),
        "intakeKcal": sum(int(m["kcal"]) for m in meal_clusters),
        "waterCount": water_cnt,
        "waterTarget": water_target,
        "waterMl": water_ml,
        "waterDailyCount": water_daily_cnt,
        "waterDailyMl": water_daily_ml,
        "sleepCycle": sleep_cycle_meta,
        "bandSteps": band_steps,
    }
    live = {
        "hr": latest_hr,
        "spo2": latest_spo2,
        "stress": latest_stress,
        "sleepHrv": sleep_hrv,
        "battery": mob_host.get("battery"),
        "connected": bool(mob_host.get("connected")) and bool(mob_host.get("fresh")),
    }
    return {
        "ok": True,
        "date": day_str,
        "totalSteps": total_steps,
        "bandSteps": band_steps,
        "segmentCount": len(segments),
        "summary": summary,
        "live": live,
        "segments": segments,
    }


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
