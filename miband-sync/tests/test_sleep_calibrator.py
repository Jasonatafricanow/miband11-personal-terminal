"""Unit tests for evidence-based sleep calibration, dehysteresis, stage reconstruction & overwrite guard."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from miband_sync.config import Config
from miband_sync.mobile_bridge import export_health_connect_delta
from miband_sync.raw_store import (
    ActivityMinuteRow,
    HealthRawStore,
    HrvSampleRow,
    MindfulnessSessionRow,
    SleepSessionRow,
    SleepStageRow,
)
from miband_sync.sleep_calibrator import (
    STAGE_CODE_AWAKE,
    STAGE_CODE_DEEP,
    STAGE_CODE_LIGHT,
    STAGE_CODE_REM,
    apply_sleep_calibration,
    detect_calibrated_boundaries,
    find_sleep_start_for_date,
)

TZ = ZoneInfo("Asia/Shanghai")
DEV = "miband11-demo"


def _ts_ms(year: int, month: int, day: int, hour: int, minute: int, sec: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, sec, tzinfo=TZ).timestamp() * 1000)


def test_dehysteresis_prunes_motionless_awake_tails_and_keeps_real_walk(tmp_path: Path) -> None:
    store = HealthRawStore(tmp_path / "raw.db")
    start_ms = _ts_ms(2026, 12, 16, 11, 30)
    wake_ms = _ts_ms(2026, 12, 16, 15, 30)  # 240 min

    # Seed 240 minutes of sleep-level telemetry, except 13:30..13:40 real bathroom walk
    act_rows: list[ActivityMinuteRow] = []
    for off in range(240):
        t = start_ms + off * 60_000
        if 120 <= off < 130:
            # Real wake-up walk
            act_rows.append(
                ActivityMinuteRow(
                    device_id=DEV,
                    ts_ms=t,
                    local_date="2026-12-16",
                    steps=18,
                    heart_rate=92,
                    spo2=None,
                    stress=45,
                    distance_cm=1200,
                    active_calories=4,
                    energy=None,
                    raw_intensity=3,
                    raw_kind=1,
                    is_worn=1,
                    source="mobile_spp",
                )
            )
        else:
            # Motionless asleep (0 steps, HR 62-66, raw_kind=7)
            act_rows.append(
                ActivityMinuteRow(
                    device_id=DEV,
                    ts_ms=t,
                    local_date="2026-12-16",
                    steps=0,
                    heart_rate=64,
                    spo2=None,
                    stress=18,
                    distance_cm=0,
                    active_calories=0,
                    energy=None,
                    raw_intensity=0,
                    raw_kind=7,
                    is_worn=1,
                    source="mobile_spp",
                )
            )
    store.upsert_activity_minutes(act_rows)

    # Firmware wrongly marked two 30m motionless AWAKE spans (12:00..12:30, 14:10..14:40) + real 13:30..13:40
    store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id=DEV,
                start_ts_ms=start_ms,
                wakeup_ts_ms=wake_ms,
                into_bed_ts_ms=start_ms,
                wake_date="2026-12-16",
                is_awake=1,
                total_min=170,
                deep_min=30,
                light_min=110,
                rem_min=30,
                awake_min=70,
                source="mobile_spp",
            )
        ]
    )
    store.upsert_sleep_stages(
        [
            SleepStageRow(DEV, start_ms, STAGE_CODE_LIGHT, "LIGHT", "mobile_spp"),
            SleepStageRow(DEV, start_ms + 30 * 60_000, STAGE_CODE_AWAKE, "AWAKE", "mobile_spp"),  # 30m false hysteresis
            SleepStageRow(DEV, start_ms + 60 * 60_000, STAGE_CODE_DEEP, "DEEP", "mobile_spp"),
            SleepStageRow(DEV, start_ms + 90 * 60_000, STAGE_CODE_LIGHT, "LIGHT", "mobile_spp"),
            SleepStageRow(DEV, start_ms + 120 * 60_000, STAGE_CODE_AWAKE, "AWAKE", "mobile_spp"),  # 10m real walk
            SleepStageRow(DEV, start_ms + 130 * 60_000, STAGE_CODE_REM, "REM", "mobile_spp"),
            SleepStageRow(DEV, start_ms + 160 * 60_000, STAGE_CODE_AWAKE, "AWAKE", "mobile_spp"),  # 30m false hysteresis
            SleepStageRow(DEV, start_ms + 190 * 60_000, STAGE_CODE_LIGHT, "LIGHT", "mobile_spp"),
        ]
    )

    res = apply_sleep_calibration(
        store,
        DEV,
        tz=TZ,
        raw_start_ts_ms=start_ms,
        new_start_ts_ms=start_ms,
        new_wakeup_ts_ms=wake_ms,
        mode="auto",
    )
    assert res["ok"] is True
    assert res["mode"] == "dehysteresis"
    # False 60m hysteresis was restored to LIGHT; genuine 10m walk stayed AWAKE
    assert res["after"]["awakeMin"] == 10
    assert res["after"]["deepMin"] == 30
    assert res["after"]["remMin"] == 30
    assert res["after"]["lightMin"] == 170
    assert res["after"]["totalMin"] == 230


def test_truncated_sleep_boundary_extension_reconstruct_and_overwrite_guard(tmp_path: Path) -> None:
    cfg = Config.from_env(tmp_path)
    cfg = Config(**{**cfg.__dict__, "device_id": DEV})
    store = HealthRawStore(cfg.raw_db_path)

    # Breathing exercise ended at 01:50:54
    store.upsert_mindfulness_sessions(
        [
            MindfulnessSessionRow(
                device_id=DEV,
                start_ts_ms=_ts_ms(2026, 12, 17, 1, 48, 9),
                end_ts_ms=_ts_ms(2026, 12, 17, 1, 50, 54),
                duration_sec=165,
                source="band_breathing",
            )
        ]
    )

    # Minute telemetry from 01:45 to 06:15
    act_rows: list[ActivityMinuteRow] = []
    t0 = _ts_ms(2026, 12, 17, 1, 45)
    for off in range(270):  # 01:45 .. 06:14
        t = t0 + off * 60_000
        # 01:45..01:54 (off 0..9): awake/breathing winding down (HR 75 -> 70)
        if off < 10:
            hr, steps, inten, kind, stress = 74, 0, 1, 1, 35
        # 01:55..02:54 (off 10..69): early sleep & SWS (HR 57-59, k7, low stress)
        elif off < 70:
            hr, steps, inten, kind, stress = 58, 0, 0, 7, 16
        # 02:55..03:14 (off 70..89): light sleep transition (HR 63-64)
        elif off < 90:
            hr, steps, inten, kind, stress = 64, 0, 0, 1, 24
        # 03:15..03:49 (off 90..124): deep sleep block (HR 56-58, k7)
        elif off < 125:
            hr, steps, inten, kind, stress = 57, 0, 0, 7, 15
        # 03:50..04:39 (off 125..174): REM block (motionless k7, variable elevated HR 67..77)
        elif off < 175:
            hr = 76 if (off % 2 == 0) else 67
            steps, inten, kind, stress = 0, 0, 7, 28
        # 04:40..05:57 (off 175..252): light sleep through 05:57 (23m past truncated 05:34!)
        elif off <= 252:
            hr, steps, inten, kind, stress = 62, 0, 0, 7 if off % 3 != 0 else 1, 18
        # 05:58..06:14 (off 253..269): true wakeup HR spike + walking
        else:
            hr, steps, inten, kind, stress = 85, (6 if off >= 260 else 0), 2, 1, 40
        act_rows.append(
            ActivityMinuteRow(
                device_id=DEV,
                ts_ms=t,
                local_date="2026-12-17",
                steps=steps,
                heart_rate=hr,
                spo2=None,
                stress=stress,
                distance_cm=steps * 70,
                active_calories=1 if steps else 0,
                energy=None,
                raw_intensity=inten,
                raw_kind=kind,
                is_worn=1,
                source="mobile_spp",
            )
        )
    store.upsert_activity_minutes(act_rows)

    # 10-min sleep HRV samples starting 02:10 (including 4 samples before truncated 02:48!)
    hrv_data = [
        (2, 10, 56), (2, 20, 59), (2, 30, 78), (2, 40, 51),
        (2, 50, 46), (3, 10, 48), (3, 20, 54), (3, 30, 52),
        (4, 0, 21), (4, 10, 25), (4, 20, 23), (4, 50, 34), (5, 10, 41),
    ]
    store.upsert_hrv_samples(
        [
            HrvSampleRow(DEV, _ts_ms(2026, 12, 17, hh, mm), "2026-12-17", val, "mobile_spp")
            for hh, mm, val in hrv_data
        ]
    )

    # Firmware truncated sleep row: 02:48 -> 05:34 (166m, 0 stages -> misses 180m main sleep threshold!)
    raw_start = _ts_ms(2026, 12, 17, 2, 48)
    raw_wake = _ts_ms(2026, 12, 17, 5, 34)
    store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id=DEV,
                start_ts_ms=raw_start,
                wakeup_ts_ms=raw_wake,
                into_bed_ts_ms=raw_start,
                wake_date="2026-12-17",
                is_awake=1,
                total_min=166,
                deep_min=None,
                light_min=None,
                rem_min=None,
                awake_min=None,
                hrv_avg=39,
                hrv_min=21,
                hrv_max=54,
                source="mobile_spp",
            )
        ]
    )

    # Before calibration, 166m does not qualify as >=180m main sleep
    assert store.get_latest_long_sleep(DEV, min_total_min=180) is None
    assert find_sleep_start_for_date(store, DEV, "2026-12-17") == raw_start

    det = detect_calibrated_boundaries(store, DEV, raw_start_ms=raw_start, raw_wake_ms=raw_wake)
    assert det["startTsMs"] == _ts_ms(2026, 12, 17, 1, 55)
    assert det["wakeupTsMs"] == _ts_ms(2026, 12, 17, 5, 57)

    res = apply_sleep_calibration(store, DEV, tz=TZ, raw_start_ts_ms=raw_start, mode="auto")
    assert res["ok"] is True
    assert res["mode"] == "reconstruct"
    assert res["recordId"] == f"miband11:sleep:{raw_start}"
    assert res["after"]["spanMin"] == 242
    assert res["after"]["deepMin"] > 40
    assert res["after"]["remMin"] > 20
    assert res["after"]["lightMin"] > 40
    assert res["after"]["hrvMax"] == 78
    assert res["after"]["hrvMin"] == 21
    assert res["after"]["stagesCount"] >= 4

    # Now Dec 17 crosses 180m and qualifies as main sleep!
    main_sl = store.get_latest_long_sleep(DEV, min_total_min=180)
    assert main_sl is not None
    assert main_sl["start_ts_ms"] == _ts_ms(2026, 12, 17, 1, 55)
    assert main_sl["total_min"] >= 230

    # Simulate subsequent band SPP sync re-uploading the original truncated 02:48 -> 05:34 raw row + stages
    inserted_sessions = store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id=DEV,
                start_ts_ms=raw_start,
                wakeup_ts_ms=raw_wake,
                into_bed_ts_ms=raw_start,
                wake_date="2026-12-17",
                is_awake=1,
                total_min=166,
                deep_min=None,
                light_min=None,
                rem_min=None,
                awake_min=None,
                source="mobile_spp",
            )
        ]
    )
    assert inserted_sessions == 0  # Blocked by overlap guard!

    inserted_stages = store.upsert_sleep_stages(
        [
            SleepStageRow(DEV, raw_start + 10 * 60_000, STAGE_CODE_AWAKE, "AWAKE", "mobile_spp"),
        ]
    )
    assert inserted_stages == 0  # Protected inside calibrated window!

    all_sessions = store.query_sleep_sessions(since="2026-12-17", device_id=DEV)
    assert len(all_sessions) == 1
    assert all_sessions[0]["source"] == "manual_calibrated"
    assert all_sessions[0]["client_record_id"] == f"miband11:sleep:{raw_start}"

    # Verify Health Connect export preserves original recordId (so phone replaces in-place!) + full stages
    exp = export_health_connect_delta(store, cfg, since_ms=0, sleep_since_ms=0, include_diet=False)
    assert len(exp["sleepSessions"]) == 1
    sl_exp = exp["sleepSessions"][0]
    assert sl_exp["recordId"] == f"miband11:sleep:{raw_start}"
    assert sl_exp["startTsMs"] == _ts_ms(2026, 12, 17, 1, 55)
    assert sl_exp["wakeupTsMs"] == _ts_ms(2026, 12, 17, 5, 57)
    stage_names = {s["stageName"] for s in sl_exp["stages"]}
    assert {"DEEP", "LIGHT", "REM"}.issubset(stage_names)
