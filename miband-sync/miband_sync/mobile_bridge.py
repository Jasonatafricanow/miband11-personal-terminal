"""Mobile Bridge (Stage 2A/2B) for Native Android App (HomeHub-Android / vivo X Fold5).

Provides NAS-side APIs backing the dual-copy architecture (NAS sovereign archive +
Android Health Connect) and the minimal Kotlin BT Classic SPP transparent bridge:
1. Incremental Health Connect delta export (`export_health_connect_delta`)
2. Raw MiWear `.bin` uplink ingestion (`ingest_mobile_raw_bins`)
3. RPK command proxy reusing 100% of `daemon.handle_rpk_command` (`proxy_mobile_rpk_command`)
4. Mobile BT host heartbeat & pending command outbox (`record_mobile_heartbeat_and_poll_outbox`)
5. Low-power phone context events + 4-source fused daily timeline (`build_day_activity_timeline`)
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .band_bridge import (
    build_band_summary,
    compact_summary_for_rpk,
    fetch_health_connect_nutrition_bundle,
    load_water_daily_summary,
    load_water_events,
    load_water_state,
)
from .config import Config
from .daemon import (
    AutoPushCoordinator,
    AutoPushStateStore,
    HEALTH_PKG,
    WORKBENCH_PKG,
    SmartSpo2Scheduler,
    content_hash,
    handle_rpk_command,
)
from .desk_coach import DeskCoach, FocusSessionStore, load_pc_presence, load_pc_presence_window
from .football_store import FootballStore
from .raw_store import HealthRawStore
from .webhook_pusher import push_days_to_nutrition
from .workbench_bridge import build_workbench_summary
from .xiaomi_health import ActivityFileId, commit_parsed_files, parse_activity_file
from .xiaomi_proto import RpkAppRef

logger = logging.getLogger("miband_sync.mobile_bridge")

MOBILE_HOST_FILE = "mobile_host_state.json"
MOBILE_TIMELINE_FILE = "mobile_timeline.jsonl"
MOBILE_OUTBOX_FILE = "mobile_outbox.json"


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
    except Exception:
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


def _load_workouts_for_export(data_dir: Path, *, since_ms: int = 0) -> list[dict[str, Any]]:
    """Collect structured workouts (Kettlebell from focus_state.json + Football from football.db)."""
    out: list[dict[str, Any]] = []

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
                if st_ms <= 0 or en_ms <= st_ms or en_ms <= since_ms:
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
        except Exception as exc:
            logger.debug("Skipping football workouts export: %s", exc)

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

    with store._connect() as conn:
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
            sleeps_out.append(
                {
                    "recordId": f"miband11:sleep:{st}",
                    "startTsMs": st,
                    "wakeupTsMs": wk,
                    "intoBedTsMs": int(ep.get("into_bed_ts_ms") or st),
                    "wakeDate": str(ep.get("wake_date") or ""),
                    "totalMin": int(ep.get("total_min") or 0),
                    "deepMin": int(ep["deep_min"]) if ep.get("deep_min") else None,
                    "lightMin": int(ep["light_min"]) if ep.get("light_min") else None,
                    "remMin": int(ep["rem_min"]) if ep.get("rem_min") else None,
                    "awakeMin": int(ep["awake_min"]) if ep.get("awake_min") else None,
                    "hrvAvg": int(ep["hrv_avg"]) if ep.get("hrv_avg") is not None else None,
                    "hrvMin": int(ep["hrv_min"]) if ep.get("hrv_min") is not None else None,
                    "hrvMax": int(ep["hrv_max"]) if ep.get("hrv_max") is not None else None,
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
            WHERE device_id = ?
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
    workouts_out = _load_workouts_for_export(config.data_dir, since_ms=max(0, min_ts - 7 * 86400 * 1000))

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

    parsed_files = []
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
        (raw_dir / fid.filename).write_bytes(data_bytes)
        saved_names.append(fid.filename)
        parsed_files.append(
            parse_activity_file(fid, data_bytes, device_id=config.device_id, tz=config.tzinfo, source="mobile_spp")
        )

    counts = commit_parsed_files(store, parsed_files, source="mobile_spp") if parsed_files else {
        "files": 0,
        "sleep_sessions": 0,
        "sleep_stages": 0,
        "daily_summaries": 0,
        "activity_minutes": 0,
        "affected_dates": [],
    }
    affected = counts.get("affected_dates") or []
    pushed_ok = 0
    if affected:
        try:
            ps = push_days_to_nutrition(store, config, dates=affected)
            pushed_ok = int(ps.pushed_ok)
        except Exception as exc:
            logger.warning("Mobile raw-bin nutrition push skipped: %s", exc)

    return {
        "ok": True,
        "savedFiles": saved_names,
        "skipped": skipped,
        "counts": counts,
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


def record_mobile_heartbeat_and_poll_outbox(
    store: HealthRawStore,
    config: Config,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Record phone BT bridge heartbeat and return pending NAS-originated band commands."""
    now_ts = time.time()
    rec = {
        "ts": round(now_ts, 1),
        "host": str(payload.get("host") or "Android")[:48],
        "appVersion": str(payload.get("appVersion") or "")[:24],
        "connected": bool(payload.get("connected", False)),
        "battery": int(payload["battery"]) if payload.get("battery") is not None else None,
        "mac": str(payload.get("mac") or "")[:24],
    }
    _atomic_write_json(config.data_dir / MOBILE_HOST_FILE, rec)

    commands: list[dict[str, Any]] = []
    if rec["connected"]:
        local_day = datetime.now(config.tzinfo).strftime("%Y-%m-%d")
        binfo = store.classify_band_activity_state(config.device_id)
        sinfo = store.get_latest_stress(config.device_id)
        pc = load_pc_presence(config.data_dir)

        # 1. Evaluate DeskCoach stand-up alert
        wb_snap = build_workbench_summary(config)
        coach = DeskCoach(config.data_dir)
        alert = coach.evaluate(
            binfo,
            pc_presence=pc,
            wb_summary=wb_snap if wb_snap.get("ok") else None,
            stress_info=sinfo,
            local_day=local_day,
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
                    "launchRpk": "com.jason.focus",
                    "reason": alert.reason,
                    "seatedMin": alert.seated_min,
                }
            )

        # 2. Evaluate SmartSpO2 rest-window open/close transitions
        state_store = AutoPushStateStore(config.data_dir / "auto_push_state.json")
        coord = AutoPushCoordinator(state_store)
        spo2_sched = SmartSpo2Scheduler(coord)
        if spo2_sched.window_open and spo2_sched.should_close_window(now_wall=now_ts):
            spo2_sched.mark_closed(now_wall=now_ts)
            commands.append({"type": "set_spo2_mode", "mode": 0, "reason": "window_elapsed"})
        elif not spo2_sched.window_open:
            last_sp_ms = store.get_latest_spo2_ts_ms(config.device_id)
            ok_open, reason = spo2_sched.should_open_window(
                binfo, pc, latest_spo2_ts_ms=last_sp_ms, now_wall=now_ts
            )
            if ok_open:
                spo2_sched.mark_opened(now_wall=now_ts)
                commands.append({"type": "set_spo2_mode", "mode": 2, "durationSec": 240, "reason": reason})

        # 3. Check dirty RPK summaries (Health / WorkBench) so phone can silently refresh watchface
        try:
            h_sum = build_band_summary(store, config)
            h_hash = content_hash(h_sum)
            if coord.needs_push(HEALTH_PKG, h_hash):
                commands.append(
                    {
                        "type": "push_rpk",
                        "packageId": HEALTH_PKG,
                        "payload": compact_summary_for_rpk({**h_sum, "autoClose": True}),
                        "hash": h_hash,
                    }
                )
        except Exception as exc:
            logger.debug("Mobile outbox health check skipped: %s", exc)

        try:
            if wb_snap.get("ok"):
                w_hash = content_hash(wb_snap)
                if coord.needs_push(WORKBENCH_PKG, w_hash):
                    commands.append(
                        {
                            "type": "push_rpk",
                            "packageId": WORKBENCH_PKG,
                            "payload": {**wb_snap, "autoClose": True},
                            "hash": w_hash,
                        }
                    )
        except Exception as exc:
            logger.debug("Mobile outbox workbench check skipped: %s", exc)

    return {
        "ok": True,
        "mobileHost": rec,
        "commands": commands,
    }


def append_mobile_timeline_events(config: Config, events: list[dict[str, Any]]) -> dict[str, Any]:
    """Persist low-power phone context transitions (WiFi/geofence/activity/place) into JSONL."""
    path = config.data_dir / MOBILE_TIMELINE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    accepted = 0
    rows_to_write: list[str] = []
    for ev in events:
        if not isinstance(ev, dict):
            continue
        ts_ms = int(ev.get("tsMs") or ev.get("ts_ms") or int(time.time() * 1000))
        kind = str(ev.get("kind") or ev.get("type") or "").strip()[:32]
        if not kind:
            continue
        rec = {
            "tsMs": ts_ms,
            "kind": kind,  # wifi_home_exit, wifi_home_enter, geofence_enter, geofence_exit, activity, note
            "label": str(ev.get("label") or "")[:48],
            "place": str(ev.get("place") or "")[:48],
            "activity": str(ev.get("activity") or "")[:24],  # STILL, WALKING, RUNNING, IN_VEHICLE, ON_BICYCLE
            "wifiSsid": str(ev.get("wifiSsid") or "")[:40],
            "lat": round(float(ev["lat"]), 5) if ev.get("lat") is not None else None,
            "lon": round(float(ev["lon"]), 5) if ev.get("lon") is not None else None,
        }
        rows_to_write.append(json.dumps(rec, ensure_ascii=False, separators=(",", ":")))
        accepted += 1
    if rows_to_write:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(rows_to_write) + "\n")
    return {"ok": True, "accepted": accepted}


def _load_mobile_events_window(data_dir: Path, start_ms: int, end_ms: int) -> list[dict[str, Any]]:
    path = Path(data_dir) / MOBILE_TIMELINE_FILE
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            ts = int(obj.get("tsMs") or 0)
            if start_ms <= ts <= end_ms:
                out.append(obj)
        except Exception:
            continue
    out.sort(key=lambda x: int(x.get("tsMs") or 0))
    return out


def build_day_activity_timeline(
    store: HealthRawStore,
    config: Config,
    *,
    date_str: str = "",
) -> dict[str, Any]:
    """Fuse sleep, phone context events (WiFi/geofence/activity), PC presence, and band minutes
    into a human-readable all-day personal behavior timeline (e.g. '08:28-08:52 外出 · 吃早饭')."""
    tz = config.tzinfo
    now_local = datetime.now(tz)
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

    def _add_seg(a_ms: int, b_ms: int, kind: str, title: str, *, place: str = "", source: str = "") -> None:
        if b_ms <= a_ms:
            return
        dur = max(1, int(round((b_ms - a_ms) / 60_000.0)))
        st_dt = datetime.fromtimestamp(a_ms / 1000.0, tz=tz)
        en_dt = datetime.fromtimestamp(b_ms / 1000.0, tz=tz)
        stats = _window_stats(a_ms, b_ms)
        segments.append(
            {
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
        )

    # 1. Sleep segments overlapping this calendar day
    eps = store.list_merged_sleep_episodes(device_id=config.device_id, limit_rows=40, merge_gap_min=15)
    for ep in eps:
        st = int(ep["start_ts_ms"])
        wk = int(ep["wakeup_ts_ms"])
        if wk < s_ms or st > e_ms:
            continue
        tm = int(ep.get("total_min") or 0)
        kind = "sleep_main" if tm >= 180 else "sleep_nap"
        hrs = round(tm / 60.0, 1)
        lbl = f"主睡眠 ({hrs}h)" if kind == "sleep_main" else f"补觉小睡 ({hrs}h)"
        _add_seg(max(st, s_ms), min(wk, e_ms), kind, lbl, place="居家", source="band_sleep")

    # 2. Phone away-from-home & place/activity segments (WiFi exit -> enter, geofence, notes)
    mob_events = _load_mobile_events_window(config.data_dir, s_ms, e_ms)
    away_start: dict[str, Any] | None = None
    away_places: list[str] = []
    away_acts: list[str] = []
    for ev in mob_events:
        k = str(ev.get("kind") or "")
        ts = int(ev.get("tsMs") or 0)
        if k == "wifi_home_exit":
            if away_start is None:
                away_start = ev
                away_places = []
                away_acts = []
        elif k == "wifi_home_enter":
            if away_start is not None:
                a_ms = int(away_start["tsMs"])
                place_txt = " / ".join(dict.fromkeys(p for p in away_places if p)) or str(away_start.get("place") or "外出")
                act_txt = "·".join(dict.fromkeys(a for a in away_acts if a))
                title = f"外出 · {place_txt}" if place_txt != "外出" else (f"外出 ({act_txt})" if act_txt else "外出活动")
                _add_seg(a_ms, ts, "outing", title, place=place_txt, source="phone_wifi+band")
                away_start = None
                away_places = []
                away_acts = []
        elif k in ("geofence_enter", "place_note", "note"):
            pl = str(ev.get("place") or ev.get("label") or "").strip()
            if away_start is not None:
                if pl:
                    away_places.append(pl)
            elif pl:
                _add_seg(ts, ts + 15 * 60_000, "place", pl, place=pl, source="phone_place")
        elif k == "activity":
            act = str(ev.get("activity") or "").upper()
            cn_map = {"WALKING": "步行", "RUNNING": "跑步", "IN_VEHICLE": "乘车", "ON_BICYCLE": "骑行"}
            if act in cn_map and away_start is not None:
                away_acts.append(cn_map[act])
    if away_start is not None:
        a_ms = int(away_start["tsMs"])
        end_cap = min(e_ms, int(now_local.timestamp() * 1000))
        if end_cap > a_ms + 60_000:
            place_txt = " / ".join(dict.fromkeys(p for p in away_places if p)) or "外出中"
            _add_seg(a_ms, end_cap, "outing", f"外出 · {place_txt}", place=place_txt, source="phone_wifi+band")

    # 3. PC Desk work blocks (contiguous active heartbeats >= 15 min)
    pc_rows = load_pc_presence_window(config.data_dir, s_ms / 1000.0, e_ms / 1000.0)
    active_pc = [p for p in pc_rows if p.get("active") and not p.get("locked") and int(p.get("idleSec", 999)) < 300]
    active_pc.sort(key=lambda p: float(p.get("ts") or 0.0))
    blk_start: float | None = None
    blk_end: float | None = None
    for p in active_pc:
        ts = float(p.get("ts") or 0.0)
        if blk_start is None:
            blk_start = ts
            blk_end = ts
        elif ts - float(blk_end or ts) <= 10 * 60.0:
            blk_end = ts
        else:
            if float(blk_end or 0) - blk_start >= 15 * 60.0:
                _add_seg(int(blk_start * 1000), int(float(blk_end) * 1000), "desk_work", "书房办公", place="书房", source="pc_heartbeat+band")
            blk_start = ts
            blk_end = ts
    if blk_start is not None and blk_end is not None and (blk_end - blk_start) >= 15 * 60.0:
        _add_seg(int(blk_start * 1000), int(blk_end * 1000), "desk_work", "书房办公", place="书房", source="pc_heartbeat+band")

    # 4. Standalone significant walking bursts (>= 80 steps in contiguous active minutes) not covered by outing
    outing_ranges = [(seg["startTsMs"], seg["endTsMs"]) for seg in segments if seg["kind"] in ("outing", "sleep_main", "sleep_nap")]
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
                if walk_steps >= 80 and not any(a <= walk_start <= b for a, b in outing_ranges):
                    _add_seg(walk_start, walk_end or (walk_start + 60_000), "walk", f"步行活动 ({walk_steps}步)", source="band_steps")
                walk_start = ts
                walk_end = ts + 60_000
                walk_steps = st_n
    if walk_start is not None and walk_steps >= 80 and not any(a <= walk_start <= b for a, b in outing_ranges):
        _add_seg(walk_start, walk_end or (walk_start + 60_000), "walk", f"步行活动 ({walk_steps}步)", source="band_steps")

    segments.sort(key=lambda s: (s["startTsMs"], s["endTsMs"]))
    total_steps = sum(int(r.get("steps") or 0) for r in act_rows)
    return {
        "ok": True,
        "date": day_str,
        "totalSteps": total_steps,
        "segmentCount": len(segments),
        "segments": segments,
    }
