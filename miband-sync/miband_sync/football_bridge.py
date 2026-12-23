"""Compact Football Readiness bridge for Mi Band 11 QuickApp (com.jason.football) and NAS Web UI.

Shares a single SQLite source of truth (<data_dir>/football.db) alongside read-only HealthRawStore
(<data_dir>/health_raw.db) and auto-scans <data_dir>/football_inbox/ for dropped .gpx files.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import statistics
from datetime import datetime, timedelta, timezone
from typing import Any

from .aggregator import aggregate_day
from .config import Config
from .football_store import (
    FootballStore,
    _bannister_trimp,
    _matches_overlap_same_session,
    compute_28d_load_trend,
    scan_football_inbox,
)
from .raw_store import HealthRawStore
from .xiaomi_sports import analyze_workout_telemetry

logger = logging.getLogger("miband_sync.football_bridge")

COLD_START_MIN = 5


def get_football_store(config: Config) -> FootballStore:
    db_path = config.data_dir / "football.db"
    fb = FootballStore(db_path)
    # One-time migration from legacy football_tests.json if present
    legacy = config.data_dir / "football_tests.json"
    if legacy.is_file():
        try:
            arr = json.loads(legacy.read_text(encoding="utf-8"))
            if isinstance(arr, list):
                for item in arr:
                    if isinstance(item, dict) and item.get("ts"):
                        fb.save_sprint_test(item, tz=config.tzinfo)
            legacy.rename(config.data_dir / "football_tests.json.migrated")
        except (OSError, json.JSONDecodeError, sqlite3.Error, ValueError, TypeError) as exc:
            logger.warning("Legacy football_tests.json migration skipped: %s", exc)
    return fb


def _perf_score(t: dict[str, Any]) -> float:
    r1 = float(t.get("r1Dur") or 6.2)
    r2 = float(t.get("r2Dur") or r1)
    best_dur = max(3.0, min(r1, r2))
    peak_g = max(float(t.get("r1PeakG") or 0.0), float(t.get("r2PeakG") or 0.0))
    ret = min(1.05, r1 / max(0.5, r2))
    return (30.0 / best_dur) * 0.55 + min(5.0, peak_g) * 0.30 + ret * 1.5


def save_football_sprint_test(config: Config, payload: dict[str, Any]) -> dict[str, Any]:
    """Persist a wrist-recorded 15m shuttle sprint test (including IMU waveform trace) into football.db."""
    fb = get_football_store(config)
    return fb.save_sprint_test(payload, tz=config.tzinfo)


def _sw_source_rank(sw: dict[str, Any]) -> int:
    src = str(sw.get("source") or "")
    if src == "merged_garmin935_miband11":
        return 4
    if src == "garmin_935_fit":
        return 3
    if src.startswith("archive_"):
        return 1
    return 2


def _sample_source_prio(source: Any) -> int:
    src = str(source or "")
    if src.startswith("archive_"):
        return 0
    if src == "merged_garmin935_miband11":
        return 2
    if src == "garmin_935_fit":
        return 3
    return 1


def _merge_cluster_samples(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deterministically fuse per-second samples across cluster streams.

    Sorts by `(ts_sec, source_priority, workout_start_ms)` so higher-priority GPS/speed (Garmin FIT)
    overrides lower-priority Band GPS speed & ZUPT `is_stationary` (matching `raw_store.py:1605`)
    while preserving non-null Band 1 Hz `heart_rate`, `steps`, `stride_cm`, and `cadence_spm`.
    """
    ordered = sorted(
        rows,
        key=lambda r: (
            int(r.get("ts_sec") or 0),
            _sample_source_prio(r.get("source")),
            int(r.get("workout_start_ms") or 0),
        ),
    )
    merged: dict[int, dict[str, Any]] = {}
    for r in ordered:
        ts_v = r.get("ts_sec")
        if ts_v is None:
            continue
        ts_i = int(ts_v)
        prev = merged.get(ts_i)
        if prev is None:
            merged[ts_i] = dict(r)
        else:
            for k in (
                "heart_rate",
                "steps",
                "cadence_spm",
                "pace_sec_km",
                "dist_dm",
                "stride_cm",
                "lat",
                "lon",
                "alt_m",
                "acc_m",
                "speed_mps",
            ):
                if r.get(k) is not None:
                    prev[k] = r[k]
            if r.get("lat") is not None or r.get("speed_mps") is not None:
                prev["is_stationary"] = r.get("is_stationary")
            elif prev.get("is_stationary") is None:
                prev["is_stationary"] = r.get("is_stationary")
    return [merged[t] for t in sorted(merged.keys())]


def collect_multisport_load_sessions(
    store: HealthRawStore,
    config: Config,
    *,
    as_of_date: str | None = None,
    lookback_days: int = 84,
    rhr_bpm: float = 58.0,
    hr_max_bpm: float = 190.0,
) -> list[dict[str, Any]]:
    """Collect multi-sport training loads (1 Hz Banister TRIMP + full telemetry from band workouts + kettlebell) for 84d-warmed EWMA ACWR."""
    if as_of_date:
        day_start = datetime.strptime(as_of_date, "%Y-%m-%d").replace(tzinfo=config.tzinfo)
        end_excl_dt = day_start + timedelta(days=1)
        cutoff_ms = int((day_start - timedelta(days=max(7, int(lookback_days)))).timestamp() * 1000)
        end_cap_ms = int(end_excl_dt.timestamp() * 1000)
    else:
        anchor_dt = datetime.now(timezone.utc).astimezone(config.tzinfo)
        cutoff_ms = int((anchor_dt - timedelta(days=max(7, int(lookback_days)))).timestamp() * 1000)
        end_cap_ms = int(anchor_dt.timestamp() * 1000) + 1_000

    sessions: list[dict[str, Any]] = []
    sport_ranges: list[tuple[int, int]] = []

    # 1. Native Mi Band 11 + Garmin FIT workouts (`sport_workouts` + 1 Hz `sport_workout_samples` Banister TRIMP & telemetry)
    # Cluster overlapping dual-watch rows (>=50% intersection, e.g. FR935 FIT uploaded before Mi Band 01_v11+00_v9)
    # so non-football multi-device recordings are fused into one session instead of double-counting TRIMP.
    try:
        raw_sws = [
            sw
            for sw in store.list_sport_workouts(config.device_id, since_ms=cutoff_ms, limit=300)
            if int(sw.get("start_ts_ms") or 0) > 0
            and int(sw.get("end_ts_ms") or 0) > int(sw.get("start_ts_ms") or 0)
            and int(sw.get("start_ts_ms") or 0) < end_cap_ms
        ]
        sw_clusters: list[list[dict[str, Any]]] = []
        for sw in raw_sws:
            st_i = int(sw["start_ts_ms"])
            en_i = int(sw["end_ts_ms"])
            matched_idxs = [
                idx
                for idx, cl in enumerate(sw_clusters)
                if any(
                    _matches_overlap_same_session(st_i, en_i, int(m["start_ts_ms"]), int(m["end_ts_ms"]))
                    for m in cl
                )
            ]
            if not matched_idxs:
                sw_clusters.append([sw])
            else:
                primary = sw_clusters[matched_idxs[0]]
                primary.append(sw)
                for idx in reversed(matched_idxs[1:]):
                    primary.extend(sw_clusters.pop(idx))

        all_sw_starts = {int(sw["start_ts_ms"]) for sw in raw_sws}

        for cl in sw_clusters:
            rep = max(
                cl,
                key=lambda m: (
                    _sw_source_rank(m),
                    int(bool(m.get("has_gps"))),
                    int(m.get("hr_avg") is not None),
                    int(m.get("duration_sec") or 0),
                    -int(m["start_ts_ms"]),
                ),
            )
            st_ms = min(int(m["start_ts_ms"]) for m in cl)
            en_ms = max(int(m["end_ts_ms"]) for m in cl)
            cl_starts = {int(m["start_ts_ms"]) for m in cl}
            other_starts = all_sw_starts - cl_starts
            cl_min_sec = max(0, (st_ms // 1000) - 15)
            cl_max_sec = (en_ms // 1000) + 15
            ex_type = str(rep.get("exercise_type") or "workout")
            title = str(rep.get("title") or "运动训练")
            local_date = datetime.fromtimestamp(st_ms / 1000.0, tz=timezone.utc).astimezone(config.tzinfo).strftime("%Y-%m-%d")

            cardio_load = 0.0
            tel: dict[str, Any] | None = None
            seen_s: dict[tuple[int, int], dict[str, Any]] = {}
            for m in cl:
                m_st = int(m["start_ts_ms"])
                # First fetch exact workout_start_ms stream (up to 50k sec ~13.8h, never truncated by sibling interleaving)
                for row_s in store.list_sport_workout_samples(config.device_id, m_st, limit=50_000, tolerance_ms=0):
                    ts_s = int(row_s.get("ts_sec") or 0)
                    k_s = (int(row_s.get("workout_start_ms") or 0), ts_s)
                    if k_s not in seen_s:
                        seen_s[k_s] = row_s
                # Then include ±10s orphan companion streams (e.g. 00_v9 header 2s off 01_v9 Summary) ONLY when they
                # do NOT belong to another cluster's workout_start_ms and stay inside this cluster's time bounds.
                for row_s in store.list_sport_workout_samples(config.device_id, m_st, limit=60_000, tolerance_ms=10_000):
                    ws_s = int(row_s.get("workout_start_ms") or 0)
                    ts_s = int(row_s.get("ts_sec") or 0)
                    if ws_s in other_starts or ts_s < cl_min_sec or ts_s > cl_max_sec:
                        continue
                    k_s = (ws_s, ts_s)
                    if k_s not in seen_s:
                        seen_s[k_s] = row_s
            samples = _merge_cluster_samples(list(seen_s.values())) if seen_s else []
            if samples:
                tel = analyze_workout_telemetry(
                    samples,
                    exercise_type=ex_type,
                    rhr_bpm=rhr_bpm,
                    hr_max_bpm=hr_max_bpm,
                )
                cardio_load = float(tel.get("banisterTrimp") or 0.0)
            if cardio_load <= 0.5:
                hr_cands = [m for m in cl if m.get("hr_avg")]
                if hr_cands:
                    best_hr = max(
                        hr_cands,
                        key=lambda m: (_sw_source_rank(m), int(m.get("duration_sec") or 0)),
                    )
                    dur_min = max(1.0, float(best_hr.get("duration_sec") or ((en_ms - st_ms) // 1000)) / 60.0)
                    cardio_load = _bannister_trimp(dur_min, float(best_hr["hr_avg"]), hr_rest=rhr_bpm, hr_max=hr_max_bpm)
                else:
                    wl_vals = [float(m["workout_load"]) for m in cl if m.get("workout_load")]
                    if wl_vals:
                        cardio_load = max(wl_vals)

            if cardio_load > 0.5:
                sport_ranges.append((st_ms, en_ms))
                sess_item: dict[str, Any] = {
                    "date": local_date,
                    "start_ts_ms": st_ms,
                    "end_ts_ms": en_ms,
                    "title": title,
                    "sport": ex_type,
                    "cardio_load": round(cardio_load, 1),
                    "mech_load": 0.0,
                    "total_load": round(cardio_load, 1),
                    "burnout": int(max(45, min(95, round(46 + cardio_load * 0.45)))),
                }
                if tel is not None:
                    sess_item["telemetry"] = {
                        "banisterTrimp": tel.get("banisterTrimp"),
                        "edwardsTrimp": tel.get("edwardsTrimp"),
                        "hrZonesSec": tel.get("hrZonesSec"),
                        "hrr60": tel.get("hrr60"),
                        "hrr120": tel.get("hrr120"),
                        "hrrGateReason": tel.get("hrrGateReason"),
                        "cardiacEfficiencyMPerBeat": tel.get("cardiacEfficiencyMPerBeat"),
                        "peakEpocProxyScore": tel.get("peakEpocProxyScore"),
                        "epocMethod": tel.get("epocMethod"),
                        "phases": tel.get("phases"),
                        "totalDistanceM": tel.get("totalDistanceM"),
                    }
                sessions.append(sess_item)
    except (sqlite3.Error, OSError, ValueError, TypeError, KeyError) as exc:
        logger.warning("Skipping band sport_workouts for unified ACWR: %s", exc)

    # 2. Kettlebell strength sessions from focus_state.json (group sets within 20 min into one session)
    focus_path = config.data_dir / "focus_state.json"
    if focus_path.is_file():
        try:
            focus_raw = json.loads(focus_path.read_text(encoding="utf-8"))
            kb_raw: list[tuple[int, int, int, int, int, int]] = []
            for item in focus_raw.get("kbHistory") or []:
                if not isinstance(item, dict):
                    continue
                end_ts = float(item.get("ts") or 0.0)
                if end_ts <= 1_700_000_000:
                    continue
                dur_sec = max(15, int(item.get("durationSec") or 120))
                en_ms = int(round(end_ts * 1000))
                st_ms = max(0, en_ms - dur_sec * 1000)
                if en_ms < cutoff_ms or st_ms >= end_cap_ms:
                    continue
                # Deduplicate kettlebell sets overlapping an already-counted native band workout (±10 min)
                if any(st_ms <= b + 600_000 and en_ms >= a - 600_000 for a, b in sport_ranges):
                    continue
                reps = int(item.get("reps") or 0)
                w_kg = int(item.get("weightKg") or 16)
                vol = int(item.get("volumeKg") or (reps * w_kg))
                kb_raw.append((st_ms, en_ms, dur_sec, reps, w_kg, vol))

            kb_raw.sort(key=lambda x: x[0])
            kb_groups: list[list[tuple[int, int, int, int, int, int]]] = []
            for row_kb in kb_raw:
                if kb_groups and (row_kb[0] - kb_groups[-1][-1][1]) <= 20 * 60_000:
                    kb_groups[-1].append(row_kb)
                else:
                    kb_groups.append([row_kb])

            for grp in kb_groups:
                st_ms = grp[0][0]
                en_ms = max(x[1] for x in grp)
                tot_dur_min = sum(x[2] for x in grp) / 60.0
                tot_reps = sum(x[3] for x in grp)
                w_kg = max(x[4] for x in grp)
                tot_vol = sum(x[5] for x in grp)
                kb_load = round(min(45.0, max(2.0, tot_dur_min * 1.4 + tot_vol / 250.0)), 1)
                local_date = datetime.fromtimestamp(st_ms / 1000.0, tz=timezone.utc).astimezone(config.tzinfo).strftime("%Y-%m-%d")
                sessions.append(
                    {
                        "date": local_date,
                        "start_ts_ms": st_ms,
                        "end_ts_ms": en_ms,
                        "title": f"壶铃训练 ({w_kg}kg×{tot_reps}, {len(grp)}组)",
                        "sport": "strength_training",
                        "cardio_load": round(kb_load * 0.45, 1),
                        "mech_load": round(kb_load * 0.55, 1),
                        "total_load": kb_load,
                        "burnout": int(max(45, min(88, round(48 + kb_load * 0.6)))),
                    }
                )
        except (OSError, json.JSONDecodeError, ValueError, TypeError, KeyError) as exc:
            logger.debug("Skipping kettlebell history for unified ACWR: %s", exc)

    return sessions


def build_football_dashboard_data(
    store: HealthRawStore,
    config: Config,
    *,
    as_of_date: str | None = None,
) -> dict[str, Any]:
    """Assemble full structured dataset for the Porcelain Light NAS Web Console."""
    fb = get_football_store(config)
    now_local = datetime.now(timezone.utc).astimezone(config.tzinfo)
    dates = store.list_all_dates(device_id=config.device_id)
    if as_of_date:
        dates = [d for d in dates if d <= as_of_date]
    latest_day = aggregate_day(store, dates[-1], device_id=config.device_id, tz=config.tzinfo) if dates else None

    rec_history: list[dict[str, Any]] = []
    rhr_vals: list[int] = []
    for d in dates[-14:]:
        rec = aggregate_day(store, d, device_id=config.device_id, tz=config.tzinfo)
        if rec.rhr_bpm is not None:
            rhr_vals.append(rec.rhr_bpm)
        rec_history.append(
            {
                "date": d,
                "sleepH": rec.sleep_hours,
                "deepPct": rec.deep_sleep_pct,
                "rhr": rec.rhr_bpm,
                "steps": rec.steps,
            }
        )
    rhr_base = round(sum(rhr_vals) / len(rhr_vals), 1) if rhr_vals else None

    # Only mutate football.db (backfill pending HR + scan inbox) on live dashboard requests (`as_of_date is None`)
    # using consistent personal (hr_rest, hr_max) from `resolve_personal_hrr_baseline`, so historical `as_of_date`
    # queries remain strictly read-only and never compute TRIMP under stale historical baselines.
    if as_of_date is None:
        from .mobile_bridge import resolve_personal_hrr_baseline

        rhr_p, hrmax_p = resolve_personal_hrr_baseline(
            store, config.device_id, default_hr_max=getattr(config, "user_hr_max", 190)
        )
        fb.backfill_pending_match_hr(
            store,
            device_id=config.device_id,
            tz=config.tzinfo,
            min_ts_ms=max(0, int((now_local - timedelta(days=7)).timestamp() * 1000)),
            max_ts_ms=int((now_local + timedelta(hours=2)).timestamp() * 1000),
            hr_rest=rhr_p,
            hr_max=hrmax_p,
        )
        scan_football_inbox(
            config.data_dir / "football_inbox",
            fb,
            tz=config.tzinfo,
            raw_store=store,
            device_id=config.device_id,
            hr_rest=rhr_p,
            hr_max=hrmax_p,
        )

    sleep_h = latest_day.sleep_hours if latest_day else None
    deep_pct = latest_day.deep_sleep_pct if latest_day else None
    rhr = latest_day.rhr_bpm if latest_day else None

    weak: list[str] = []
    good: list[str] = []
    if sleep_h is not None:
        if sleep_h < 6.2:
            weak.append(f"睡{sleep_h:.1f}h偏短")
        elif sleep_h >= 7.2:
            good.append(f"睡{sleep_h:.1f}h")
    if deep_pct is not None and deep_pct < 16.0:
        weak.append(f"深睡{deep_pct:.0f}%偏低")
    if rhr is not None and rhr_base is not None:
        if rhr - rhr_base >= 4.0:
            weak.append(f"静息心率+{rhr - rhr_base:.0f}")
        elif rhr - rhr_base <= 1.0:
            good.append(f"静息{rhr}")

    if sleep_h is None and rhr is None:
        rec_tag = "待同步"
        rec_sub = "佩戴手环睡眠后更新"
    elif len(weak) >= 2:
        rec_tag = "恢复偏弱"
        rec_sub = " · ".join(weak[:2])
    elif len(weak) == 1:
        rec_tag = "恢复一般"
        rec_sub = " · ".join((weak + good)[:2])
    else:
        rec_tag = "恢复充分"
        rec_sub = " · ".join(good[:2]) if good else f"睡{sleep_h or '--'}h · 心率{rhr or '--'}"

    tests = fb.list_sprint_tests(limit=60)
    n_tests = len(tests)
    if n_tests == 0:
        pre = {
            "coldStart": True,
            "readyIndex": None,
            "readyStr": f"0/{COLD_START_MIN}",
            "progress": "冷启动",
            "status": "待首测",
            "deltaPct": None,
            "recTag": rec_tag,
            "recSub": rec_sub,
            "diag": f"在手环打开「足球状态」跑 5 次 15m 折返后自动解锁个人基线。当前恢复：{rec_tag}（{rec_sub}）。",
        }
    elif n_tests < COLD_START_MIN:
        last = tests[-1]
        r1, r2 = float(last["r1Dur"]), float(last["r2Dur"])
        ret = float(last["retentionPct"])
        pre = {
            "coldStart": True,
            "readyIndex": None,
            "readyStr": f"{n_tests}/{COLD_START_MIN}",
            "progress": "建档中",
            "status": f"{r1:.1f}s/{r2:.1f}s 保{ret:.0f}%",
            "deltaPct": None,
            "recTag": rec_tag,
            "recSub": rec_sub,
            "diag": f"已入库 {n_tests}/5 次手环 50Hz 实测，完成后解锁个人准备度百分比。当前恢复：{rec_tag}（{rec_sub}）。",
        }
    else:
        hist_scores = [_perf_score(x) for x in tests[:-1][-10:]]
        base = statistics.median(hist_scores) if hist_scores else _perf_score(tests[-1])
        cur = _perf_score(tests[-1])
        delta_pct = round(100.0 * (cur - base) / max(0.01, base), 1)
        ready_idx = int(max(55, min(100, round(88.0 + delta_pct * 1.4))))
        status = (
            "状态在线"
            if delta_pct >= 1.5
            else ("状态正常" if delta_pct >= -3.0 else "启动偏沉")
        )
        diag = (
            f"主动启动较个人基线 {delta_pct:+.1f}%，{rec_tag}（{rec_sub}）。"
            + ("下半场注意体能分配。" if rec_tag == "恢复偏弱" else "可按正常节奏投入。")
        )
        pre = {
            "coldStart": False,
            "readyIndex": ready_idx,
            "readyStr": f"{ready_idx}%",
            "progress": f"基线{n_tests}次",
            "status": status,
            "deltaPct": delta_pct,
            "recTag": rec_tag,
            "recSub": rec_sub,
            "diag": diag,
        }

    matches = fb.list_matches(limit=120)
    extra_sessions = collect_multisport_load_sessions(
        store,
        config,
        as_of_date=as_of_date,
        lookback_days=84,
        rhr_bpm=float(rhr_base or rhr or 58.0),
    )
    load_trend = compute_28d_load_trend(
        matches,
        tz=config.tzinfo,
        extra_sessions=extra_sessions,
        as_of_date=as_of_date,
    )
    workout_telemetry = [
        {
            "date": s["date"],
            "title": s["title"],
            "sport": s["sport"],
            "startTsMs": s["start_ts_ms"],
            "endTsMs": s["end_ts_ms"],
            **s["telemetry"],
        }
        for s in extra_sessions
        if s.get("telemetry")
    ][-10:]

    return {
        "ok": True,
        "updatedAt": now_local.strftime("%H:%M"),
        "today": now_local.strftime("%Y-%m-%d"),
        "pre": pre,
        "tests": list(reversed(tests[-20:])),
        "matches": matches,
        "loadTrend": load_trend,
        "workoutTelemetry": list(reversed(workout_telemetry)),
        "recovery": {
            "date": latest_day.day_date if latest_day else "--",
            "sleepH": round(sleep_h, 1) if sleep_h is not None else None,
            "deepPct": round(deep_pct, 1) if deep_pct is not None else None,
            "rhr": rhr,
            "rhrBase": rhr_base,
            "history": rec_history,
        },
        "inboxDir": str(config.data_dir / "football_inbox"),
    }


def build_football_summary(store: HealthRawStore, config: Config, *, action_result: str = "") -> dict[str, Any]:
    """Assemble compact (<1.2 KB) Football Readiness JSON payload for Mi Band 11 QuickApp."""
    dash = build_football_dashboard_data(store, config)
    pre = dash["pre"]
    matches = dash["matches"]
    lt = dash["loadTrend"]
    rec = dash["recovery"]

    if matches:
        m = matches[0]
        src_s = str(m.get("source") or "")
        tag = (
            "手环心率"
            if src_s == "miband11_hr"
            else (
                "GPX实录"
                if src_s.startswith(("gpx_", "garmin_fit_"))
                else ("佳明实录" if src_s.startswith("garmin_") else "手动记录")
            )
        )
        spd_part = f"{m['max_spd_kmh']:.1f}km/h" if m.get("max_spd_kmh") is not None else "无GPS"
        if m.get("peak_accel_mps2"):
            spd_part += f"·{m['peak_accel_mps2']:.1f}m/s²"
        match_out = {
            "date": m["date"][5:],
            "tag": tag,
            "title": m["title"][:12],
            "burnout": int(m["burnout"]),
            "activeMin": int(round(m["moving_min"] if m.get("moving_min") is not None else m["active_min"])),
            "distKm": f"{m['dist_km']:.2f}" if m.get("dist_km") is not None else "--",
            "hsrM": m["hsr_m"] if m.get("hsr_m") is not None else "--",
            "sprints": m["sprints"] if m.get("sprints") is not None else "--",
            "dropPct": int(round(m["drop_pct"])) if m.get("drop_pct") is not None else 0,
            "avgHr": m["avg_hr"] if m.get("avg_hr") is not None else "--",
            "maxHr": m["max_hr"] if m.get("max_hr") is not None else "--",
            "accels": m["accels"] if m.get("accels") is not None else "--",
            "decels": m["decels"] if m.get("decels") is not None else "--",
            "maxSpd": spd_part,
            "conf": f"覆盖{m['coverage_pct']:.0f}%" if m.get("coverage_pct") is not None else m["conf_level"],
            "summary": m["summary"],
        }
        load_out = {
            "ratio": f"{lt['ratio']:.2f}",
            "label": lt["label"],
            "expl": lt["expl"],
            "cardio": f"{m['cardio_load']:.0f}",
            "mech": f"{m['mech_load']:.0f}",
        }
    else:
        match_out = {
            "date": "示例",
            "tag": "原型示例",
            "title": "待导入真实球赛",
            "burnout": 85,
            "activeMin": 88,
            "distKm": "4.80",
            "hsrM": 779,
            "sprints": 19,
            "dropPct": 24,
            "avgHr": 141,
            "maxHr": 165,
            "accels": 82,
            "decels": 68,
            "maxSpd": "25.7km/h",
            "conf": "示例",
            "summary": "打开 NAS 网页端上传 GPX 或一键补录手环心率球赛后，此处自动切为你的真实数据。",
        }
        load_out = {
            "ratio": "1.00",
            "label": "暂无真实球赛",
            "expl": "在 NAS 足球看板上传 GPX 或补录一场球，自动统计 28 天心肺/机械负荷常态。",
            "cardio": "--",
            "mech": "--",
        }

    out: dict[str, Any] = {
        "ok": True,
        "updatedAt": dash["updatedAt"],
        "pre": {
            "readyStr": pre["readyStr"],
            "progress": pre["progress"],
            "status": pre["status"],
            "recTag": pre["recTag"],
            "recSub": pre["recSub"],
            "diag": pre["diag"],
        },
        "match": match_out,
        "load": load_out,
        "rec": {
            "sleepH": f"{rec['sleepH']:.1f}" if rec["sleepH"] is not None else "--",
            "deepPct": f"{rec['deepPct']:.0f}" if rec["deepPct"] is not None else "--",
            "rhr": str(rec["rhr"]) if rec["rhr"] is not None else "--",
        },
    }
    if action_result:
        out["actionResult"] = action_result
    return out
