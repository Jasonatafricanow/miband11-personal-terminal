"""Tests for HealthRawStore and Gadgetbridge 2026.11.1 Xiaomi DB/ZIP importer."""

from __future__ import annotations

import sqlite3
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from miband_sync.gb_importer import import_gadgetbridge_file
from miband_sync.miwear_ble import MiWearSyncBatch, commit_ble_batch
from miband_sync.raw_store import HealthRawStore, SleepSessionRow

TZ = ZoneInfo("Asia/Shanghai")


def _create_gb_sample_db(db_path: Path) -> None:
    """Create a synthetic Gadgetbridge 2026.11.1 DB with exact GreenDAO schemas."""
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE "DEVICE" (
            "_id" INTEGER PRIMARY KEY,
            "NAME" TEXT NOT NULL,
            "MANUFACTURER" TEXT NOT NULL,
            "IDENTIFIER" TEXT NOT NULL UNIQUE,
            "TYPE" INTEGER NOT NULL,
            "TYPE_NAME" TEXT NOT NULL,
            "MODEL" TEXT,
            "ALIAS" TEXT,
            "PARENT_FOLDER" TEXT
        );
        CREATE TABLE "XIAOMI_ACTIVITY_SAMPLE" (
            "TIMESTAMP" INTEGER NOT NULL,
            "DEVICE_ID" INTEGER NOT NULL,
            "USER_ID" INTEGER NOT NULL,
            "RAW_INTENSITY" INTEGER NOT NULL,
            "STEPS" INTEGER NOT NULL,
            "RAW_KIND" INTEGER NOT NULL,
            "HEART_RATE" INTEGER NOT NULL,
            "STRESS" INTEGER,
            "SPO2" INTEGER,
            "DISTANCE_CM" INTEGER NOT NULL,
            "ACTIVE_CALORIES" INTEGER NOT NULL,
            "ENERGY" INTEGER NOT NULL,
            PRIMARY KEY ("TIMESTAMP", "DEVICE_ID") ON CONFLICT REPLACE
        ) WITHOUT ROWID;
        CREATE TABLE "XIAOMI_DAILY_SUMMARY_SAMPLE" (
            "TIMESTAMP" INTEGER NOT NULL,
            "DEVICE_ID" INTEGER NOT NULL,
            "USER_ID" INTEGER NOT NULL,
            "TIMEZONE" INTEGER,
            "STEPS" INTEGER,
            "HR_RESTING" INTEGER,
            "HR_MAX" INTEGER,
            "HR_MAX_TS" INTEGER,
            "HR_MIN" INTEGER,
            "HR_MIN_TS" INTEGER,
            "HR_AVG" INTEGER,
            "STRESS_AVG" INTEGER,
            "STRESS_MAX" INTEGER,
            "STRESS_MIN" INTEGER,
            "STANDING" INTEGER,
            "CALORIES" INTEGER,
            "SPO2_MAX" INTEGER,
            "SPO2_MAX_TS" INTEGER,
            "SPO2_MIN" INTEGER,
            "SPO2_MIN_TS" INTEGER,
            "SPO2_AVG" INTEGER,
            "TRAINING_LOAD_DAY" INTEGER,
            "TRAINING_LOAD_WEEK" INTEGER,
            "TRAINING_LOAD_LEVEL" INTEGER,
            "VITALITY_INCREASE_LIGHT" INTEGER,
            "VITALITY_INCREASE_MODERATE" INTEGER,
            "VITALITY_INCREASE_HIGH" INTEGER,
            "VITALITY_CURRENT" INTEGER,
            "ACTIVE_CALORIES" INTEGER,
            "RECOVERY_HOURS" INTEGER,
            PRIMARY KEY ("TIMESTAMP", "DEVICE_ID") ON CONFLICT REPLACE
        ) WITHOUT ROWID;
        CREATE TABLE "XIAOMI_SLEEP_STAGE_SAMPLE" (
            "TIMESTAMP" INTEGER NOT NULL,
            "DEVICE_ID" INTEGER NOT NULL,
            "USER_ID" INTEGER NOT NULL,
            "STAGE" INTEGER,
            PRIMARY KEY ("TIMESTAMP", "DEVICE_ID") ON CONFLICT REPLACE
        ) WITHOUT ROWID;
        CREATE TABLE "XIAOMI_SLEEP_TIME_SAMPLE" (
            "TIMESTAMP" INTEGER NOT NULL,
            "DEVICE_ID" INTEGER NOT NULL,
            "USER_ID" INTEGER NOT NULL,
            "WAKEUP_TIME" INTEGER,
            "IS_AWAKE" INTEGER,
            "TOTAL_DURATION" INTEGER,
            "DEEP_SLEEP_DURATION" INTEGER,
            "LIGHT_SLEEP_DURATION" INTEGER,
            "REM_SLEEP_DURATION" INTEGER,
            "AWAKE_DURATION" INTEGER,
            "INTO_BED_TIME" INTEGER,
            PRIMARY KEY ("TIMESTAMP", "DEVICE_ID") ON CONFLICT REPLACE
        ) WITHOUT ROWID;
        CREATE TABLE "XIAOMI_MANUAL_SAMPLE" (
            "TIMESTAMP" INTEGER NOT NULL,
            "DEVICE_ID" INTEGER NOT NULL,
            "USER_ID" INTEGER NOT NULL,
            "TYPE" INTEGER,
            "VALUE" INTEGER,
            PRIMARY KEY ("TIMESTAMP", "DEVICE_ID") ON CONFLICT REPLACE
        ) WITHOUT ROWID;
        """
    )

    # Device 1 = Mi Band 11 ending EE:FF; Device 2 = unrelated device (should be ignored)
    conn.execute(
        'INSERT INTO "DEVICE" VALUES (1, "Xiaomi Smart Band 11 EEFF", "Xiaomi", "AA:BB:CC:DD:EE:FF", 100, "XIAOMI", "miwear.watch.q66cn", NULL, NULL)'
    )
    conn.execute(
        'INSERT INTO "DEVICE" VALUES (2, "Old Watch", "Other", "11:22:33:44:55:66", 99, "OTHER", "other", NULL, NULL)'
    )

    # Sleep: 2026-12-11 23:30+08:00 -> 2026-12-12 07:00+08:00 (450 min, wake_date = 2026-12-12)
    start_ms = int(datetime(2026, 12, 11, 23, 30, tzinfo=TZ).timestamp() * 1000)
    wake_ms = int(datetime(2026, 12, 12, 7, 0, tzinfo=TZ).timestamp() * 1000)
    bed_ms = int(datetime(2026, 12, 11, 23, 15, tzinfo=TZ).timestamp() * 1000)
    conn.execute(
        'INSERT INTO "XIAOMI_SLEEP_TIME_SAMPLE" VALUES (?, 1, 1, ?, 0, 450, 110, 240, 85, 15, ?)',
        (start_ms, wake_ms, bed_ms),
    )
    # Unrelated device row (should be filtered out)
    conn.execute(
        'INSERT INTO "XIAOMI_SLEEP_TIME_SAMPLE" VALUES (?, 2, 1, ?, 0, 300, 60, 200, 40, 0, ?)',
        (start_ms, wake_ms, bed_ms),
    )

    # Sleep stages
    conn.execute('INSERT INTO "XIAOMI_SLEEP_STAGE_SAMPLE" VALUES (?, 1, 1, 2)', (start_ms,))
    conn.execute('INSERT INTO "XIAOMI_SLEEP_STAGE_SAMPLE" VALUES (?, 1, 1, 3)', (start_ms + 30 * 60_000,))
    conn.execute('INSERT INTO "XIAOMI_SLEEP_STAGE_SAMPLE" VALUES (?, 1, 1, 4)', (start_ms + 90 * 60_000,))

    # Minute activity samples (Unix SECONDS, including sentinel HR=255 and valid HR=62)
    t1_sec = int(datetime(2026, 12, 12, 9, 0, tzinfo=TZ).timestamp())
    t2_sec = int(datetime(2026, 12, 12, 9, 1, tzinfo=TZ).timestamp())
    conn.execute(
        'INSERT INTO "XIAOMI_ACTIVITY_SAMPLE" VALUES (?, 1, 1, 10, 120, 1, 62, 34, 98, 9000, 5, 80)',
        (t1_sec,),
    )
    conn.execute(
        'INSERT INTO "XIAOMI_ACTIVITY_SAMPLE" VALUES (?, 1, 1, 0, 0, 1, 255, 0, 0, 0, 0, 80)',
        (t2_sec,),
    )

    # Daily summary for 2026-12-12
    day_ms = int(datetime(2026, 12, 12, 12, 0, tzinfo=TZ).timestamp() * 1000)
    conn.execute(
        """
        INSERT INTO "XIAOMI_DAILY_SUMMARY_SAMPLE" (
            TIMESTAMP, DEVICE_ID, USER_ID, TIMEZONE, STEPS, HR_RESTING, HR_MAX, HR_MIN, HR_AVG,
            STRESS_AVG, SPO2_AVG, SPO2_MIN, SPO2_MAX, CALORIES, ACTIVE_CALORIES, STANDING, RECOVERY_HOURS, VITALITY_CURRENT
        ) VALUES (?, 1, 1, 8, 6840, 55, 118, 48, 66, 32, 98, 95, 99, 1950, 290, 9, 12, 65)
        """,
        (day_ms,),
    )
    conn.execute('INSERT INTO "XIAOMI_MANUAL_SAMPLE" VALUES (?, 1, 1, 1, 98)', (day_ms,))
    conn.commit()
    conn.close()


def test_import_db_and_zip_and_merge_with_ble(tmp_path: Path) -> None:
    gb_db = tmp_path / "Gadgetbridge.db"
    _create_gb_sample_db(gb_db)

    raw_store = HealthRawStore(tmp_path / "health_raw.db")
    rep = import_gadgetbridge_file(gb_db, raw_store, device_id="miband11-eeff", tz=TZ, mac_suffix="EE:FF")
    assert rep.matched_device_ids == [1]
    assert rep.counts["sleep_sessions"] == 1
    assert rep.counts["sleep_stages"] == 3
    assert rep.counts["activity_minutes"] == 2
    assert rep.counts["daily_summaries"] == 1
    assert rep.counts["manual_samples"] == 1
    assert rep.affected_dates == ["2026-12-12"]

    day = raw_store.query_day_raw("2026-12-12", device_id="miband11-eeff")
    assert len(day["sleep_sessions"]) == 1
    assert day["sleep_sessions"][0]["total_min"] == 450
    assert day["sleep_sessions"][0]["deep_min"] == 110
    # Sentinel HR=255 must be filtered to NULL so hr_avg is strictly 62.0
    assert day["activity_aggregate"]["hr_avg"] == 62.0
    assert day["activity_aggregate"]["spo2_avg"] == 98.0

    # Test ZIP export import is idempotent and yields same counts
    gb_zip = tmp_path / "Gadgetbridge_export.zip"
    with zipfile.ZipFile(gb_zip, "w") as zf:
        zf.write(gb_db, arcname="backup/Gadgetbridge.db")

    rep2 = import_gadgetbridge_file(gb_zip, raw_store, device_id="miband11-eeff", tz=TZ, mac_suffix="EE:FF")
    assert rep2.counts["sleep_sessions"] == 1
    assert raw_store.stats()["counts"]["sleep_sessions"] == 1

    # Test direct NAS BLE batch merges seamlessly into the same sleep_sessions table without duplicating
    start_ms = day["sleep_sessions"][0]["start_ts_ms"]
    ble_counts = commit_ble_batch(
        raw_store,
        MiWearSyncBatch(
            sleep_sessions=[
                SleepSessionRow(
                    device_id="miband11-eeff",
                    start_ts_ms=start_ms,
                    wakeup_ts_ms=day["sleep_sessions"][0]["wakeup_ts_ms"],
                    into_bed_ts_ms=None,  # Must NOT erase existing into_bed_ts_ms via COALESCE
                    wake_date="2026-12-12",
                    is_awake=0,
                    total_min=450,
                    deep_min=110,
                    light_min=240,
                    rem_min=85,
                    awake_min=15,
                    source="nas_ble",
                )
            ],
            sleep_stages=[],
            activity_minutes=[],
            daily_summaries=[],
        ),
    )
    assert ble_counts["sleep_sessions"] == 1
    assert raw_store.stats()["counts"]["sleep_sessions"] == 1
    merged = raw_store.query_day_raw("2026-12-12", device_id="miband11-eeff")["sleep_sessions"][0]
    assert merged["into_bed_ts_ms"] is not None
    assert merged["source"] == "nas_ble"
