from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone, timedelta
from pathlib import Path

from miband_sync.config import Config
from miband_sync.mobile_bridge import (
    compute_personal_hrr,
    detect_auto_workouts,
    export_health_connect_delta,
    extract_phone_activity_intervals,
)
from miband_sync.raw_store import ActivityMinuteRow, DailySummaryRow, HealthRawStore


def _make_minute(ts_ms: int, *, steps: int = 0, hr: int = 75, inten: int = 1, dist_cm: int = 0, kcal: int = 2) -> dict:
    return {
        "ts_ms": ts_ms,
        "steps": steps,
        "heart_rate": hr,
        "raw_intensity": inten,
        "distance_cm": dist_cm,
        "active_calories": kcal,
    }


def test_hrr_distinguishes_zero_step_cycling_from_strength_and_vehicle():
    t0 = 1_797_510_000_000
    rows = []
    # 12 min zero-step cycling (118 bpm -> ~45% HRR at RHR=60, HRmax=190)
    for i in range(12):
        rows.append(_make_minute(t0 + i * 60_000, steps=0, hr=118, inten=2, kcal=7))
    # 10 min vehicle ride with bouncy elevated HR (should be strictly suppressed!)
    t_veh = t0 + 30 * 60_000
    for i in range(10):
        rows.append(_make_minute(t_veh + i * 60_000, steps=5, hr=122, inten=3, kcal=3))
    # 9 min kettlebell session with 2-min rest gap in middle (steps=0, HR peaks 135 bpm -> 58% HRR)
    t_kb = t0 + 60 * 60_000
    kb_hrs = [120, 132, 136, 98, 95, 128, 138, 134, 122]
    for i, hr in enumerate(kb_hrs):
        rows.append(_make_minute(t_kb + i * 60_000, steps=4, hr=hr, inten=2, kcal=8))

    phone_evs = [
        {"tsMs": t0, "kind": "activity", "activity": "ON_BICYCLE"},
        {"tsMs": t0 + 12 * 60_000, "kind": "activity_exit", "activity": "ON_BICYCLE"},
        {"tsMs": t_veh, "kind": "activity", "activity": "IN_VEHICLE"},
        {"tsMs": t_veh + 10 * 60_000, "kind": "activity", "activity": "STILL"},
    ]
    ivs = extract_phone_activity_intervals(phone_evs, end_cap_ms=t_kb + 20 * 60_000)
    detected = detect_auto_workouts(
        rows,
        phone_activity_intervals=ivs,
        rhr_bpm=60.0,
        hr_max_bpm=190.0,
        now_ms=t_kb + 30 * 60_000,
        settled_only=True,
    )
    types = [d["exerciseType"] for d in detected]
    assert types == ["biking", "strength_training"]
    assert detected[0]["recordId"] == f"miband11:auto:biking:{t0}"
    assert detected[1]["recordId"] == f"miband11:auto:strength_training:{t_kb}"
    assert detected[1]["durationMin"] == 9
    assert detected[1]["peakHrrPct"] >= 55.0


def test_hrr_rejects_desk_work_and_unsettled_session():
    t0 = 1_797_510_000_000
    # 20 min desk work around 88 bpm (~21.5% HRR) -> zero detections
    desk_rows = [_make_minute(t0 + i * 60_000, steps=0, hr=88, inten=1) for i in range(20)]
    assert detect_auto_workouts(desk_rows, rhr_bpm=60.0, hr_max_bpm=190.0) == []

    # Ongoing kettlebell ended 2 min ago -> filtered out when settled_only=True
    kb_rows = [_make_minute(t0 + i * 60_000, steps=2, hr=132, inten=2) for i in range(6)]
    assert (
        detect_auto_workouts(
            kb_rows,
            rhr_bpm=60.0,
            hr_max_bpm=190.0,
            now_ms=t0 + 8 * 60_000,
            settled_only=True,
        )
        == []
    )
    # Once >= 10 min settled -> exported!
    settled = detect_auto_workouts(
        kb_rows,
        rhr_bpm=60.0,
        hr_max_bpm=190.0,
        now_ms=t0 + 20 * 60_000,
        settled_only=True,
    )
    assert len(settled) == 1
    assert settled[0]["exerciseType"] == "strength_training"
    assert round(compute_personal_hrr(125, 60, 190), 2) == 0.50


def test_export_health_connect_includes_settled_auto_workouts_and_dedupes_native(tmp_path: Path):
    db_path = tmp_path / "health_raw.db"
    store = HealthRawStore(db_path)
    tz = timezone(timedelta(hours=8))
    cfg = replace(
        Config.from_env(base_dir=tmp_path),
        data_dir=tmp_path,
        raw_db_path=db_path,
        device_id="miband11-test",
    )

    now_dt = datetime.now(tz)
    t_kb = int((now_dt - timedelta(hours=2)).timestamp() * 1000)
    t_kb = (t_kb // 60_000) * 60_000
    day_str = datetime.fromtimestamp(t_kb / 1000.0, tz=tz).strftime("%Y-%m-%d")

    store.upsert_daily_summaries(
        [
            DailySummaryRow(
                device_id="miband11-test",
                day_date=day_str,
                ts_ms=t_kb,
                steps=2500,
                hr_resting=58,
                hr_avg=76,
                hr_min=52,
                hr_max=138,
                spo2_avg=None,
                spo2_min=None,
                spo2_max=None,
                stress_avg=None,
                stress_min=None,
                stress_max=None,
                calories=1800,
                active_calories=320,
                standing=8,
                recovery_hours=None,
                vitality_current=None,
                source="test",
            )
        ]
    )
    mins = [
        ActivityMinuteRow(
            device_id="miband11-test",
            ts_ms=t_kb + i * 60_000,
            local_date=day_str,
            steps=5,
            heart_rate=132 if i != 3 else 102,
            spo2=None,
            stress=None,
            distance_cm=0,
            active_calories=8,
            energy=None,
            raw_intensity=2,
            raw_kind=1,
            source="test",
            is_worn=1,
        )
        for i in range(8)
    ]
    store.upsert_activity_minutes(mins)

    exported = export_health_connect_delta(store, cfg, since_ms=0, include_diet=False)
    auto_ws = [w for w in exported["workouts"] if w.get("source") == "auto_detected"]
    assert len(auto_ws) == 1
    assert auto_ws[0]["exerciseType"] == "strength_training"
    assert auto_ws[0]["recordId"].startswith("miband11:auto:strength_training:")
    assert "HRR" in auto_ws[0]["notes"]


def test_hrr_rejects_motionless_post_workout_recovery_and_shower_but_keeps_real_post_warmup_strength():
    t_walk_end = 1_797_646_020_000  # 10:07 CST
    # Reproduces 2026-12-19 10:10-10:16 CST post-walk HR recovery / shower (HR 118-128, mostly inten=0, kcal=0)
    recovery_rows = [
        _make_minute(t_walk_end + 3 * 60_000, steps=0, hr=118, inten=1, kcal=0),
        _make_minute(t_walk_end + 4 * 60_000, steps=0, hr=122, inten=0, kcal=0),
        _make_minute(t_walk_end + 5 * 60_000, steps=0, hr=125, inten=0, kcal=0),
        _make_minute(t_walk_end + 6 * 60_000, steps=20, hr=118, inten=0, kcal=0),
        _make_minute(t_walk_end + 7 * 60_000, steps=0, hr=128, inten=0, kcal=0),
        _make_minute(t_walk_end + 8 * 60_000, steps=0, hr=115, inten=0, kcal=0),
        _make_minute(t_walk_end + 9 * 60_000, steps=0, hr=119, inten=0, kcal=0),
    ]
    assert (
        detect_auto_workouts(
            recovery_rows,
            post_workout_ends_ms=[t_walk_end],
            rhr_bpm=58.0,
            hr_max_bpm=190.0,
            now_ms=t_walk_end + 30 * 60_000,
        )
        == []
    )

    # Even if casual arm movement in a post-walk shower gives inten=1 and kcal=0 for 5 min, 15-min recovery guard blocks it
    shower_rows = [
        _make_minute(t_walk_end + (3 + i) * 60_000, steps=0, hr=124, inten=1, kcal=0)
        for i in range(6)
    ]
    assert (
        detect_auto_workouts(
            shower_rows,
            post_workout_ends_ms=[t_walk_end],
            rhr_bpm=58.0,
            hr_max_bpm=190.0,
            now_ms=t_walk_end + 30 * 60_000,
        )
        == []
    )

    # Genuine kettlebell strength session right after a warmup walk (inten>=2, kcal>=10) is STILL detected
    real_kb_rows = [
        _make_minute(t_walk_end + (4 + i) * 60_000, steps=4, hr=134, inten=3, kcal=6)
        for i in range(6)
    ]
    detected = detect_auto_workouts(
        real_kb_rows,
        post_workout_ends_ms=[t_walk_end],
        rhr_bpm=58.0,
        hr_max_bpm=190.0,
        now_ms=t_walk_end + 30 * 60_000,
    )
    assert len(detected) == 1
    assert detected[0]["exerciseType"] == "strength_training"

    # Auto-detected running bout followed 4 min later by a low-intensity shower must NOT trigger false strength_training
    t_run = t_walk_end + 120 * 60_000
    run_and_shower = [
        _make_minute(t_run + i * 60_000, steps=150, hr=152, inten=6, kcal=10)
        for i in range(10)
    ] + [
        _make_minute(t_run + (14 + i) * 60_000, steps=0, hr=124, inten=1, kcal=0)
        for i in range(6)
    ]
    det_rs = detect_auto_workouts(run_and_shower, rhr_bpm=58.0, hr_max_bpm=190.0, now_ms=t_run + 40 * 60_000)
    assert [d["exerciseType"] for d in det_rs] == ["running"]


def test_post_warmup_strength_export_and_midnight_recovery_consistency(tmp_path: Path):
    from miband_sync.mobile_bridge import build_day_activity_timeline
    from miband_sync.raw_store import SportWorkoutRow

    db_path = tmp_path / "health_raw.db"
    store = HealthRawStore(db_path)
    tz = timezone(timedelta(hours=8))
    cfg = replace(
        Config.from_env(base_dir=tmp_path),
        data_dir=tmp_path,
        raw_db_path=db_path,
        device_id="miband11-test",
        nutrition_webhook_url="",
        workbench_url="",
    )

    # 1. Warmup walk ending at 10:00 CST + real kettlebell starting 4 min later (10:04-10:10) -> BOTH timeline & export detect KB!
    t_w_start = int(datetime(2026, 12, 19, 9, 45, 0, tzinfo=tz).timestamp() * 1000)
    t_w_end = int(datetime(2026, 12, 19, 10, 0, 0, tzinfo=tz).timestamp() * 1000)
    store.upsert_sport_workouts(
        [
            SportWorkoutRow(
                device_id="miband11-test",
                start_ts_ms=t_w_start,
                end_ts_ms=t_w_end,
                duration_sec=900,
                xiaomi_type=2,
                exercise_type="walking",
                title="户外健走",
                distance_m=1000,
                steps=1400,
                calories=80,
                hr_avg=115,
                hr_max=135,
                speed_max_kmh=5.2,
                has_gps=0,
                gpx_path=None,
                source="band_sport",
            )
        ]
    )
    # Also a late-night walk on Dec 18 ending 23:55 CST, followed by a Dec 19 00:00-00:06 post-walk shower (inten=1, kcal=0)
    t_mid_start = int(datetime(2026, 12, 18, 23, 35, 0, tzinfo=tz).timestamp() * 1000)
    t_mid_end = int(datetime(2026, 12, 18, 23, 55, 0, tzinfo=tz).timestamp() * 1000)
    store.upsert_sport_workouts(
        [
            SportWorkoutRow(
                device_id="miband11-test",
                start_ts_ms=t_mid_start,
                end_ts_ms=t_mid_end,
                duration_sec=1200,
                xiaomi_type=2,
                exercise_type="walking",
                title="户外健走",
                distance_m=1200,
                steps=1800,
                calories=95,
                hr_avg=118,
                hr_max=136,
                speed_max_kmh=5.5,
                has_gps=0,
                gpx_path=None,
                source="band_sport",
            )
        ]
    )

    t_day2 = int(datetime(2026, 12, 19, 0, 0, 0, tzinfo=tz).timestamp() * 1000)
    mins = [
        ActivityMinuteRow(
            device_id="miband11-test",
            ts_ms=t_day2 + i * 60_000,
            local_date="2026-12-19",
            steps=0,
            heart_rate=124,
            spo2=None,
            stress=None,
            distance_cm=0,
            active_calories=0,
            energy=None,
            raw_intensity=1,
            raw_kind=1,
            source="test",
            is_worn=1,
        )
        for i in range(6)
    ] + [
        ActivityMinuteRow(
            device_id="miband11-test",
            ts_ms=t_w_end + (4 + i) * 60_000,
            local_date="2026-12-19",
            steps=4,
            heart_rate=135,
            spo2=None,
            stress=None,
            distance_cm=0,
            active_calories=6,
            energy=None,
            raw_intensity=3,
            raw_kind=1,
            source="test",
            is_worn=1,
        )
        for i in range(6)
    ]
    store.upsert_activity_minutes(mins)

    tl = build_day_activity_timeline(store, cfg, date_str="2026-12-19")
    auto_tl = [s for s in tl["segments"] if s.get("autoDetected")]
    assert len(auto_tl) == 1
    assert auto_tl[0]["exerciseType"] == "strength_training"
    assert auto_tl[0]["startTsMs"] == t_w_end + 4 * 60_000

    # Export since midnight (after 23:55 workout) must ALSO suppress 00:00 shower AND include 10:04 KB!
    exp = export_health_connect_delta(store, cfg, since_ms=t_day2, include_diet=False)
    auto_exp = [w for w in exp["workouts"] if w.get("source") == "auto_detected"]
    assert len(auto_exp) == 1
    assert auto_exp[0]["exerciseType"] == "strength_training"
    assert auto_exp[0]["startTsMs"] == t_w_end + 4 * 60_000


def test_unrecorded_midnight_auto_run_suppresses_day2_post_run_shower(tmp_path: Path):
    from miband_sync.mobile_bridge import build_day_activity_timeline

    db_path = tmp_path / "health_raw.db"
    store = HealthRawStore(db_path)
    tz = timezone(timedelta(hours=8))
    cfg = replace(
        Config.from_env(base_dir=tmp_path),
        data_dir=tmp_path,
        raw_db_path=db_path,
        device_id="miband11-test",
        nutrition_webhook_url="",
        workbench_url="",
    )

    # Unrecorded auto-detected run 23:40-23:55 on Dec 18 + hot shower 00:01-00:07 on Dec 19
    t_run_start = int(datetime(2026, 12, 18, 23, 40, 0, tzinfo=tz).timestamp() * 1000)
    t_day2 = int(datetime(2026, 12, 19, 0, 0, 0, tzinfo=tz).timestamp() * 1000)
    rows = [
        ActivityMinuteRow(
            device_id="miband11-test",
            ts_ms=t_run_start + i * 60_000,
            local_date="2026-12-18",
            steps=150,
            heart_rate=155,
            spo2=None,
            stress=None,
            distance_cm=11000,
            active_calories=10,
            energy=None,
            raw_intensity=6,
            raw_kind=2,
            source="test",
            is_worn=1,
        )
        for i in range(15)
    ] + [
        ActivityMinuteRow(
            device_id="miband11-test",
            ts_ms=t_day2 + (1 + i) * 60_000,
            local_date="2026-12-19",
            steps=2,
            heart_rate=126,
            spo2=None,
            stress=None,
            distance_cm=0,
            active_calories=0,
            energy=None,
            raw_intensity=1,
            raw_kind=1,
            source="test",
            is_worn=1,
        )
        for i in range(6)
    ]
    store.upsert_activity_minutes(rows)

    from miband_sync.mobile_bridge import _load_workouts_for_export

    tl = build_day_activity_timeline(store, cfg, date_str="2026-12-19")
    assert [s for s in tl["segments"] if s.get("autoDetected")] == []

    # Direct post-midnight export omits the pre-midnight run AND suppresses the 00:01 post-run shower
    direct_ws = _load_workouts_for_export(
        cfg.data_dir,
        since_ms=t_day2,
        store=store,
        device_id=cfg.device_id,
        include_auto_detected=True,
    )
    assert [w for w in direct_ws if w.get("source") == "auto_detected"] == []

    # Health Connect delta (7d workout window) keeps only the real running bout and ZERO false strength_training
    exp = export_health_connect_delta(store, cfg, since_ms=t_day2, include_diet=False)
    assert [w["exerciseType"] for w in exp["workouts"] if w.get("source") == "auto_detected"] == ["running"]



