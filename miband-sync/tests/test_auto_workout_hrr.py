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
