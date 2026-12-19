"""Tests for lossless multi-device vault_merger and live Garmin .FIT + Mi Band 11 fusion pipeline."""

from __future__ import annotations

import math
import sqlite3
import struct
from pathlib import Path

from miband_sync.config import Config
from miband_sync.football_bridge import get_football_store
from miband_sync.garmin_fit import (
    FIT_EPOCH_UNIX,
    MESG_ACCELEROMETER_DATA,
    MESG_RECORD,
    MESG_SESSION,
    MESG_THREE_D_SENSOR_CALIBRATION,
    fit_crc16,
)
from miband_sync.mobile_bridge import (
    export_health_connect_delta,
    ingest_garmin_fit_upload,
    resolve_personal_hrr_baseline,
)
from miband_sync.raw_store import (
    ActivityMinuteRow,
    DailySummaryRow,
    HealthRawStore,
    SleepSessionRow,
    SportWorkoutRow,
)
from miband_sync.vault_merger import merge_historical_archives_into_master
from miband_sync.webhook_pusher import push_days_to_nutrition


def _build_fit_without_hr(*, start_unix: int, sport_code: int = 20, with_25hz_imu: bool = True) -> bytes:
    """Build a valid Garmin .FIT file with GPS (no HR) + optional 25 Hz SensorLogger accel."""
    body = bytearray()

    def add_def(ltype: int, gnum: int, fields: list[tuple[int, int, int]]) -> None:
        body.append(0x40 | (ltype & 0x0F))
        body.extend(bytes([0, 0]))
        body.extend(struct.pack("<H", gnum))
        body.append(len(fields))
        for fid, fsz, btype in fields:
            body.extend(bytes([fid, fsz, btype]))

    def add_data(ltype: int, payload: bytes) -> None:
        body.append(ltype & 0x0F)
        body.extend(payload)

    base_fit = start_unix - FIT_EPOCH_UNIX
    add_def(0, MESG_SESSION, [(2, 4, 6), (5, 1, 0), (7, 4, 6), (9, 4, 6)])
    add_data(0, struct.pack("<IBII", base_fit, sport_code, 60_000, 35_000))

    # 60 GPS points on a 40m pitch (no HR field!)
    add_def(1, MESG_RECORD, [(253, 4, 6), (0, 4, 5), (1, 4, 5), (5, 4, 6), (73, 4, 6)])
    lat0, lon0 = 39.93018, 116.44720
    sc_per_deg = (2**31) / 180.0
    for i in range(60):
        ang = i * 0.25
        lat = lat0 + (12.0 * math.sin(ang)) / 111132.0
        lon = lon0 + (15.0 * math.cos(ang)) / 85000.0
        add_data(
            1,
            struct.pack(
                "<IiiII",
                base_fit + i,
                int(round(lat * sc_per_deg)),
                int(round(lon * sc_per_deg)),
                i * 400,
                4200,
            ),
        )

    if with_25hz_imu:
        add_def(3, MESG_THREE_D_SENSOR_CALIBRATION, [(0, 1, 0), (1, 4, 6), (2, 4, 6), (3, 4, 6)])
        add_data(3, struct.pack("<BIII", 0, 1, 1000, 0))
        add_def(4, MESG_ACCELEROMETER_DATA, [(253, 4, 6), (0, 2, 4), (1, 50, 4), (2, 50, 3), (3, 50, 3), (4, 50, 3)])
        for sec in range(4):
            offs = [k * 40 for k in range(25)]
            ax = [int(round(400 * math.sin(2 * math.pi * 1.5 * (sec + k / 25.0)))) for k in range(25)]
            ay = [0] * 25
            az = [1000] * 25
            add_data(
                4,
                struct.pack("<IH", base_fit + sec, 0)
                + struct.pack("<25H", *offs)
                + struct.pack("<25h", *ax)
                + struct.pack("<25h", *ay)
                + struct.pack("<25h", *az),
            )

    hdr_wo_crc = struct.pack("<BBHI4s", 14, 0x20, 2140, len(body), b".FIT")
    full_wo_crc = hdr_wo_crc + struct.pack("<H", fit_crc16(hdr_wo_crc)) + bytes(body)
    return full_wo_crc + struct.pack("<H", fit_crc16(full_wo_crc))


def _create_mock_legacy_dbs(tmp_path: Path) -> tuple[Path, Path, Path]:
    g_long = tmp_path / "garmin_longitudinal.db"
    with sqlite3.connect(g_long) as c:
        c.executescript(
            """
            CREATE TABLE daily_uds (calendar_date TEXT, tz_offset_h REAL, rhr INTEGER, min_hr INTEGER, max_hr INTEGER,
                total_steps INTEGER, total_kcal INTEGER, active_kcal INTEGER, stress_avg INTEGER, stress_max INTEGER);
            CREATE TABLE sleep_nights (id INTEGER, calendar_date TEXT, sleep_start_gmt TEXT, sleep_end_gmt TEXT,
                net_sleep_min INTEGER, deep_min INTEGER, light_min INTEGER, rem_min INTEGER, awake_min INTEGER, confirmation_type TEXT);
            CREATE TABLE activities_summary (activity_id TEXT, start_gmt_ms INTEGER, start_utc TEXT, year INTEGER,
                activity_type TEXT, name TEXT, duration_min REAL, distance_km REAL, calories REAL, avg_hr INTEGER,
                max_hr INTEGER, max_speed_kmh REAL, aerobic_te REAL, anaerobic_te REAL, vo2max INTEGER);
            CREATE TABLE biometrics_history (id INTEGER, calendar_date TEXT, weight_kg REAL, height_cm REAL,
                vo2max REAL, vo2max_cycling REAL, lthr REAL, ftp_w REAL);
            CREATE TABLE vo2max_metrics (id INTEGER, calendar_date TEXT, update_ts TEXT, device_id TEXT,
                vo2max REAL, max_met REAL, fitness_age REAL, sport TEXT, category TEXT);
            """
        )
        c.execute("INSERT INTO daily_uds VALUES ('2023-05-18', 2.0, 63, 52, 130, 2328, 2100, 400, 25, 70)")
        c.execute("INSERT INTO daily_uds VALUES ('2023-05-19', 2.0, NULL, NULL, NULL, 11, 1800, 10, NULL, NULL)")
        c.execute("INSERT INTO daily_uds VALUES ('2023-05-20', 2.0, 63, 50, 185, 10797, 2600, 900, 30, 80)")
        c.execute("INSERT INTO sleep_nights VALUES (1, '2023-05-18', '2023-05-17T22:00:00Z', '2023-05-18T05:30:00Z', 420, 90, 240, 90, 30, 'ENHANCED_CONFIRMED')")
        c.execute("INSERT INTO activities_summary VALUES ('g1', 1680253200000, '2023-03-31T09:00:00Z', 2023, 'running', 'Morning Run', 20.9, 3.2, 240, 155, 198, 17.5, 3.2, 1.1, 51)")
        c.execute("INSERT INTO biometrics_history VALUES (1, '2023-05-18', 74.2, 178.0, 51.0, NULL, 176.0, NULL)")

    g_fr = tmp_path / "garmin_history.db"
    with sqlite3.connect(g_fr) as c:
        c.executescript(
            """
            CREATE TABLE garmin_activities (file_name TEXT, start_utc TEXT, sport TEXT, sport_name TEXT,
                elapsed_min REAL, dist_km REAL, kcal REAL, avg_hr INTEGER, min_hr INTEGER, max_hr INTEGER,
                max_kmh REAL, te_aero REAL, te_anaero REAL, hrr_60s REAL, hrr_120s REAL, rr_rmssd_ms REAL,
                hrm_strap INTEGER, n_gps INTEGER);
            """
        )
        # Matches g1 within 30s -> should enrich, NOT duplicate!
        c.execute("INSERT INTO garmin_activities VALUES ('RUN1.FIT', '2023-03-31T09:00:15Z', 'running', 'Run', 20.9, 3.2, 240, 155, 92, 198, 17.5, 3.2, 1.1, 34.0, 52.0, 48.0, 1, 900)")

    a_hlth = tmp_path / "owner_apple_health.db"
    with sqlite3.connect(a_hlth) as c:
        c.executescript(
            """
            CREATE TABLE daily_summary (date TEXT, year INTEGER, steps INTEGER, steps_source TEXT,
                active_kcal REAL, basal_kcal REAL, stand_hours INTEGER, resting_hr REAL, hr_mean REAL,
                hr_min REAL, hr_max REAL, spo2_mean_pct REAL, spo2_min_pct REAL);
            CREATE TABLE sleep_nights_cleaned (sleep_date TEXT, year INTEGER, quality_flag TEXT,
                watch_onset_local TEXT, watch_wakeup_local TEXT, true_asleep_min REAL, deep_min REAL,
                core_min REAL, rem_min REAL, intra_sleep_waso_min REAL, true_local_onset TEXT,
                true_local_wakeup TEXT, local_tz_offset_h REAL, detruncated_asleep_min REAL,
                detruncated_onset_local TEXT, detruncated_wakeup_local TEXT);
            CREATE TABLE workouts (id INTEGER, activity_type TEXT, date TEXT, start_local TEXT, end_local TEXT,
                duration_min REAL, distance_km REAL, energy_kcal REAL, avg_hr REAL, max_hr REAL,
                source_name TEXT, device TEXT);
            CREATE TABLE workout_routes (filename TEXT, start_utc TEXT, region TEXT, detected_sport TEXT);
            CREATE TABLE body_metrics (id INTEGER, recorded_at TEXT, date TEXT, metric TEXT, value REAL, unit TEXT, source_name TEXT);
            """
        )
        # Dual-wear transition days + iCloud zombie day
        c.execute("INSERT INTO daily_summary VALUES ('2023-05-18', 2023, 355, 'watch', 100, 1600, 4, 76, 82, 60, 110, 98, 96)")
        c.execute("INSERT INTO daily_summary VALUES ('2023-05-19', 2023, 5314, 'watch', 450, 1650, 12, 77, 84, 58, 145, 98, 95)")
        c.execute("INSERT INTO daily_summary VALUES ('2023-05-20', 2023, 7338, 'watch', 500, 1650, 11, 67, 88, 55, 197, 98, 95)")
        c.execute("INSERT INTO daily_summary VALUES ('2025-09-01', 2025, NULL, NULL, 320, 1600, NULL, NULL, NULL, NULL, NULL, NULL, NULL)")  # zombie!
        # Secondary Garmin sleep copy ('non_watch_device') must be dropped; real AWU sleep kept
        c.execute("INSERT INTO sleep_nights_cleaned VALUES ('2023-05-18', 2023, 'non_watch_device', NULL, NULL, 410, 80, 250, 80, 10, NULL, NULL, 2.0, NULL, NULL, NULL)")
        c.execute("INSERT INTO sleep_nights_cleaned VALUES ('2023-05-19', 2023, 'clean_monophasic', '2023-05-18 23:00:00', '2023-05-19 06:30:00', 400, 75, 240, 85, 15, '2023-05-18 23:00:00', '2023-05-19 06:30:00', 2.0, 430, '2023-05-18 23:00:00', '2023-05-19 07:00:00')")
        # Garmin Connect secondary workout copy must be dropped; real Watch workout kept
        c.execute("INSERT INTO workouts VALUES (1, 'Running', '2023-03-31', '2023-03-31 11:00:00', '2023-03-31 11:20:50', 20.8, 3.2, 238, 155, 198, 'Connect', 'Garmin')")
        c.execute("INSERT INTO workouts VALUES (2, 'Soccer', '2023-05-20', '2023-05-20 19:30:00', '2023-05-20 20:30:00', 60.0, 4.1, 610, 175, 197, 'Apple Watch', 'Watch')")
        c.execute("INSERT INTO body_metrics VALUES (1, '2024-01-10', '2024-01-10', 'weight_kg', 72.5, 'kg', 'Health')")

    return g_long, g_fr, a_hlth


def test_vault_merger_dedup_idempotency_and_export_isolation(tmp_path: Path) -> None:
    db_path = tmp_path / "health_raw.db"
    store = HealthRawStore(db_path)
    dev_id = "miband11-test"

    # Seed one live Mi Band 11 day & workout (must remain untouched and visible to Health Connect)
    store.upsert_daily_summaries(
        [
            DailySummaryRow(
                device_id=dev_id,
                day_date="2026-12-19",
                ts_ms=1797650000000,
                steps=4200,
                hr_resting=58,
                hr_avg=76,
                hr_min=52,
                hr_max=145,
                spo2_avg=98,
                spo2_min=95,
                spo2_max=99,
                stress_avg=28,
                stress_min=12,
                stress_max=55,
                calories=1950,
                active_calories=320,
                standing=10,
                recovery_hours=None,
                vitality_current=None,
                source="mobile_spp",
            )
        ]
    )
    store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id=dev_id,
                start_ts_ms=1797600000000,
                wakeup_ts_ms=1797625200000,
                into_bed_ts_ms=1797600000000,
                wake_date="2026-12-19",
                is_awake=0,
                total_min=420,
                deep_min=85,
                light_min=245,
                rem_min=90,
                awake_min=15,
                source="algo_calibrated",
            )
        ]
    )
    store.upsert_sport_workouts(
        [
            SportWorkoutRow(
                device_id=dev_id,
                start_ts_ms=1797640000000,
                end_ts_ms=1797642000000,
                duration_sec=2000,
                exercise_type="walking",
                title="户外健走",
                hr_avg=118,
                hr_max=150,
                source="backfill_v9",
            )
        ]
    )

    g_long, g_fr, a_hlth = _create_mock_legacy_dbs(tmp_path)
    res1 = merge_historical_archives_into_master(
        db_path,
        device_id=dev_id,
        garmin_longitudinal_db=g_long,
        garmin_fr935_db=g_fr,
        apple_health_db=a_hlth,
    )
    res2 = merge_historical_archives_into_master(
        db_path,
        device_id=dev_id,
        garmin_longitudinal_db=g_long,
        garmin_fr935_db=g_fr,
        apple_health_db=a_hlth,
    )

    # Check dual-wear decisions: 05-18 Garmin, 05-19 Apple Watch, 05-20 Garmin; zombie 2025-09-01 dropped
    assert res1["daily"]["apple_empty_dropped"] == 1
    decisions = {d["date"]: d["winner"] for d in res1["daily"]["dualWearDecisions"]}
    assert decisions == {"2023-05-18": "garmin", "2023-05-19": "apple", "2023-05-20": "garmin"}

    # Check workouts: FR935 enriched into Connect (not duplicated), Apple 'Connect' copy dropped!
    assert res1["workouts"]["garmin_fr935_enriched_into_connect"] == 1
    assert res1["workouts"]["apple_connect_copies_dropped"] == 1
    assert res1["workouts"]["written"] == 2
    assert res1["workouts"]["written"] == res2["workouts"]["written"]

    # Check guards: live RHR stays 58 (not polluted by 2023), HR_max discovers 198 from 8yr history!
    rhr, hrmax = resolve_personal_hrr_baseline(store, dev_id)
    assert rhr == 58.0
    assert hrmax == 198.0

    # Check Health Connect export (even with since_ms=0!) returns ONLY live rows (0 archive leaks)
    cfg = Config.from_env(tmp_path)
    cfg = Config(**{**cfg.__dict__, "device_id": dev_id})
    hc = export_health_connect_delta(store, cfg, since_ms=0, include_diet=False)
    assert len(hc["dailySummaries"]) == 1
    assert len(hc["sleepSessions"]) == 1
    assert len(hc["workouts"]) == 1
    assert hc["workouts"][0]["title"] == "户外健走"

    # Check Nutrition webhook push dry_run only considers the 1 live day
    nut = push_days_to_nutrition(store, cfg, dry_run=True)
    assert nut.considered_days == 1


def test_garmin_fit_live_upload_merges_with_miband_and_exports_to_health_connect(tmp_path: Path) -> None:
    cfg = Config.from_env(tmp_path)
    store = HealthRawStore(tmp_path / "health_raw.db")
    start_unix = 1797650000  # 2026-12-19

    # Seed concurrent Mi Band 11 minute HR + overlapping band workout (missing GPS)
    store.upsert_activity_minutes(
        [
            ActivityMinuteRow(
                device_id=cfg.device_id,
                ts_ms=(start_unix + m * 60) * 1000,
                local_date="2026-12-19",
                steps=95,
                heart_rate=168 + m,
                spo2=None,
                stress=None,
                distance_cm=6000,
                active_calories=12,
                energy=12,
                raw_intensity=5,
                raw_kind=1,
                source="mobile_spp",
                is_worn=1,
            )
            for m in range(3)
        ]
    )
    band_start_ms = (start_unix - 120) * 1000
    store.upsert_sport_workouts(
        [
            SportWorkoutRow(
                device_id=cfg.device_id,
                start_ts_ms=band_start_ms,
                end_ts_ms=(start_unix + 120) * 1000,
                duration_sec=240,
                exercise_type="soccer",
                title="足球 (手环)",
                hr_avg=169,
                hr_max=186,
                has_gps=0,
                source="band_sport",
            )
        ]
    )

    fit_bytes = _build_fit_without_hr(start_unix=start_unix, sport_code=20, with_25hz_imu=True)
    res = ingest_garmin_fit_upload(store, cfg, fit_bytes, filename="935_match.fit", title="晚场五人制")

    assert res["ok"] is True
    assert res["mergedWithMiBand11"] is True
    assert res["source"] == "merged_garmin935_miband11"
    # Merged into the overlapping Mi Band 11 workout slot (single row, zero double-count!)
    assert res["workoutStartMs"] == band_start_ms
    assert res["hrAvg"] is not None and 165 <= res["hrAvg"] <= 175
    assert res["imu25Hz"] is not None and res["imu25Hz"]["fsHz"] == 25.0
    assert res["footballMatch"] is not None

    # Verify football.db received the match with fused Mi Band 11 HR & 25 Hz IMU metadata
    fb = get_football_store(cfg)
    matches = fb.list_matches()
    assert len(matches) == 1
    assert matches[0]["avg_hr"] is not None
    assert "imu_25hz" in (matches[0].get("metabolic") or {})

    # Verify Health Connect delta export exposes EXACTLY 1 merged workout (zero duplicates!)
    hc = export_health_connect_delta(store, cfg, since_ms=0, include_diet=False)
    assert len(hc["workouts"]) == 1
    assert hc["workouts"][0]["hasGps"] is True
    assert hc["workouts"][0]["source"] == "merged_garmin935_miband11"


def test_http_upload_track_endpoint_json_fit(tmp_path: Path) -> None:
    import base64
    import json
    import threading
    import urllib.request
    from http.server import ThreadingHTTPServer

    from miband_sync.web_console import make_console_handler

    cfg = Config.from_env(tmp_path)
    store = HealthRawStore(tmp_path / "health_raw.db")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_console_handler(cfg, store))
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        fit_bytes = _build_fit_without_hr(start_unix=1797655000, sport_code=20, with_25hz_imu=True)
        payload = json.dumps(
            {
                "filename": "fr935_test.fit",
                "title": "中枢上传测试",
                "dataB64": base64.b64encode(fit_bytes).decode("ascii"),
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/mobile/football/upload-track",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            assert resp.status == 200
            out = json.loads(resp.read().decode("utf-8"))
        assert out["ok"] is True
        assert out["exerciseType"] == "soccer"
        assert out["gpsPoints"] == 60
        assert out["imu25Hz"]["fsHz"] == 25.0
        assert out["footballMatch"] is not None
    finally:
        srv.shutdown()
        srv.server_close()
