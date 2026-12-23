"""Layer 1 high-granularity SQLite store (health_raw.db).

Unifies data collected via NAS direct BLE (`nas_ble`) and phone Gadgetbridge
fallback exports (`gadgetbridge_db`) into one deduplicated timeline.
"""

from __future__ import annotations

import json
import sqlite3
import statistics
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import pairwise
from pathlib import Path
from typing import Any

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS sleep_sessions (
    device_id           TEXT NOT NULL,
    start_ts_ms         INTEGER NOT NULL,
    wakeup_ts_ms        INTEGER,
    into_bed_ts_ms      INTEGER,
    wake_date           TEXT NOT NULL,
    is_awake            INTEGER NOT NULL DEFAULT 0,
    total_min           INTEGER,
    deep_min            INTEGER,
    light_min           INTEGER,
    rem_min             INTEGER,
    awake_min           INTEGER,
    hrv_avg             INTEGER,
    hrv_min             INTEGER,
    hrv_max             INTEGER,
    client_record_id    TEXT,
    source              TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    PRIMARY KEY (device_id, start_ts_ms)
);
CREATE INDEX IF NOT EXISTS idx_sleep_sessions_wake_date
    ON sleep_sessions (wake_date, start_ts_ms);

CREATE TABLE IF NOT EXISTS sleep_stages (
    device_id           TEXT NOT NULL,
    ts_ms               INTEGER NOT NULL,
    stage_code          INTEGER NOT NULL,
    stage_name          TEXT NOT NULL,
    source              TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    PRIMARY KEY (device_id, ts_ms)
);
CREATE INDEX IF NOT EXISTS idx_sleep_stages_ts
    ON sleep_stages (ts_ms);

CREATE TABLE IF NOT EXISTS sleep_calibration_history (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id           TEXT NOT NULL,
    created_at          TEXT NOT NULL,
    mode                TEXT NOT NULL,
    calibrated_start_ms INTEGER NOT NULL,
    calibrated_wake_ms  INTEGER NOT NULL,
    prev_sessions_json  TEXT NOT NULL,
    prev_stages_json    TEXT NOT NULL,
    reverted_at         TEXT
);
CREATE INDEX IF NOT EXISTS idx_sleep_cal_hist_dev
    ON sleep_calibration_history (device_id, calibrated_start_ms);

CREATE TABLE IF NOT EXISTS activity_minutes (
    device_id           TEXT NOT NULL,
    ts_ms               INTEGER NOT NULL,
    local_date          TEXT NOT NULL,
    steps               INTEGER,
    heart_rate          INTEGER,
    spo2                INTEGER,
    stress              INTEGER,
    distance_cm         INTEGER,
    active_calories     INTEGER,
    energy              INTEGER,
    raw_intensity       INTEGER,
    raw_kind            INTEGER,
    is_worn             INTEGER,
    source              TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    PRIMARY KEY (device_id, ts_ms)
);
CREATE INDEX IF NOT EXISTS idx_activity_minutes_date
    ON activity_minutes (local_date, ts_ms);

CREATE TABLE IF NOT EXISTS daily_summaries (
    device_id           TEXT NOT NULL,
    day_date            TEXT NOT NULL,
    ts_ms               INTEGER NOT NULL,
    steps               INTEGER,
    hr_resting          INTEGER,
    hr_avg              INTEGER,
    hr_min              INTEGER,
    hr_max              INTEGER,
    spo2_avg            INTEGER,
    spo2_min            INTEGER,
    spo2_max            INTEGER,
    stress_avg          INTEGER,
    stress_min          INTEGER,
    stress_max          INTEGER,
    calories            INTEGER,
    active_calories     INTEGER,
    standing            INTEGER,
    recovery_hours      INTEGER,
    vitality_current    INTEGER,
    source              TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    PRIMARY KEY (device_id, day_date)
);

CREATE TABLE IF NOT EXISTS manual_samples (
    device_id           TEXT NOT NULL,
    ts_ms               INTEGER NOT NULL,
    sample_type         INTEGER NOT NULL,
    value               INTEGER,
    source              TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    PRIMARY KEY (device_id, ts_ms, sample_type)
);

CREATE TABLE IF NOT EXISTS hrv_samples (
    device_id           TEXT NOT NULL,
    ts_ms               INTEGER NOT NULL,
    local_date          TEXT NOT NULL,
    hrv_ms              INTEGER NOT NULL,
    metric              TEXT NOT NULL DEFAULT 'rmssd',
    source              TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    PRIMARY KEY (device_id, ts_ms)
);
CREATE INDEX IF NOT EXISTS idx_hrv_samples_date
    ON hrv_samples (local_date, ts_ms);

CREATE TABLE IF NOT EXISTS mindfulness_sessions (
    device_id           TEXT NOT NULL,
    start_ts_ms         INTEGER NOT NULL,
    end_ts_ms           INTEGER NOT NULL,
    session_type        TEXT NOT NULL DEFAULT 'breathing',
    duration_sec        INTEGER NOT NULL,
    hr_before           INTEGER,
    hr_after            INTEGER,
    source              TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    PRIMARY KEY (device_id, start_ts_ms)
);
CREATE INDEX IF NOT EXISTS idx_mindfulness_start
    ON mindfulness_sessions (start_ts_ms);

CREATE TABLE IF NOT EXISTS sport_workouts (
    device_id                 TEXT NOT NULL,
    start_ts_ms               INTEGER NOT NULL,
    end_ts_ms                 INTEGER NOT NULL,
    duration_sec              INTEGER NOT NULL,
    file_subtype              INTEGER NOT NULL DEFAULT 0,
    xiaomi_type               INTEGER,
    exercise_type             TEXT NOT NULL DEFAULT 'exercise_other',
    title                     TEXT NOT NULL DEFAULT '运动训练',
    calories                  INTEGER,
    distance_m                INTEGER,
    steps                     INTEGER,
    hr_avg                    INTEGER,
    hr_min                    INTEGER,
    hr_max                    INTEGER,
    pace_avg_sec_km           INTEGER,
    speed_max_kmh             REAL,
    training_effect_aerobic   REAL,
    training_effect_anaerobic REAL,
    workout_load              INTEGER,
    recovery_hours            INTEGER,
    vo2max                    INTEGER,
    hr_zones_json             TEXT,
    has_gps                   INTEGER NOT NULL DEFAULT 0,
    gps_valid_sec             INTEGER NOT NULL DEFAULT 0,
    gpx_path                  TEXT,
    source                    TEXT NOT NULL DEFAULT 'band_sport',
    updated_at                TEXT NOT NULL,
    PRIMARY KEY (device_id, start_ts_ms)
);
CREATE INDEX IF NOT EXISTS idx_sport_workouts_start
    ON sport_workouts (start_ts_ms);

CREATE TABLE IF NOT EXISTS sport_workout_samples (
    device_id          TEXT NOT NULL,
    workout_start_ms   INTEGER NOT NULL,
    ts_sec             INTEGER NOT NULL,
    segment_idx        INTEGER NOT NULL DEFAULT 0,
    steps              INTEGER,
    heart_rate         INTEGER,
    dist_dm            INTEGER,
    stride_cm          INTEGER,
    cadence_spm        INTEGER,
    pace_sec_km        INTEGER,
    lat                REAL,
    lon                REAL,
    alt_m              REAL,
    acc_m              REAL,
    speed_mps          REAL,
    is_stationary      INTEGER NOT NULL DEFAULT 0,
    source             TEXT NOT NULL DEFAULT 'band_sport',
    updated_at         TEXT NOT NULL,
    PRIMARY KEY (device_id, workout_start_ms, ts_sec)
);
CREATE INDEX IF NOT EXISTS idx_sport_workout_samples_ts
    ON sport_workout_samples (workout_start_ms, ts_sec);

CREATE TABLE IF NOT EXISTS ingest_runs (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    received_at         TEXT NOT NULL,
    source              TEXT NOT NULL,
    origin_ref          TEXT,
    file_sha256         TEXT,
    counts_json         TEXT NOT NULL,
    status              TEXT NOT NULL,
    error_message       TEXT
);

CREATE TABLE IF NOT EXISTS webhook_pushes (
    target              TEXT NOT NULL,
    day_date            TEXT NOT NULL,
    source_event_id     TEXT NOT NULL,
    payload_hash        TEXT NOT NULL,
    pushed_at           TEXT NOT NULL,
    http_status         INTEGER,
    response_json       TEXT,
    PRIMARY KEY (target, day_date, payload_hash)
);
CREATE INDEX IF NOT EXISTS idx_webhook_pushes_day
    ON webhook_pushes (target, day_date, pushed_at);

CREATE TABLE IF NOT EXISTS body_metrics (
    device_id           TEXT NOT NULL,
    day_date            TEXT NOT NULL,
    metric              TEXT NOT NULL,
    value               REAL NOT NULL,
    unit                TEXT NOT NULL DEFAULT '',
    source              TEXT NOT NULL,
    recorded_at         TEXT,
    updated_at          TEXT NOT NULL,
    PRIMARY KEY (device_id, day_date, metric)
);
CREATE INDEX IF NOT EXISTS idx_body_metrics_metric_date
    ON body_metrics (device_id, metric, day_date DESC);

CREATE TABLE IF NOT EXISTS vault_merge_audit (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    merged_at           TEXT NOT NULL,
    run_tag             TEXT NOT NULL,
    sources_json        TEXT NOT NULL,
    summary_json        TEXT NOT NULL
);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class SleepSessionRow:
    device_id: str
    start_ts_ms: int
    wakeup_ts_ms: int | None
    into_bed_ts_ms: int | None
    wake_date: str
    is_awake: int
    total_min: int | None
    deep_min: int | None
    light_min: int | None
    rem_min: int | None
    awake_min: int | None
    source: str
    hrv_avg: int | None = None
    hrv_min: int | None = None
    hrv_max: int | None = None


@dataclass(frozen=True)
class SleepStageRow:
    device_id: str
    ts_ms: int
    stage_code: int
    stage_name: str
    source: str


@dataclass(frozen=True)
class ActivityMinuteRow:
    device_id: str
    ts_ms: int
    local_date: str
    steps: int | None
    heart_rate: int | None
    spo2: int | None
    stress: int | None
    distance_cm: int | None
    active_calories: int | None
    energy: int | None
    raw_intensity: int | None
    raw_kind: int | None
    source: str
    is_worn: int | None = None


@dataclass(frozen=True)
class DailySummaryRow:
    device_id: str
    day_date: str
    ts_ms: int
    steps: int | None
    hr_resting: int | None
    hr_avg: int | None
    hr_min: int | None
    hr_max: int | None
    spo2_avg: int | None
    spo2_min: int | None
    spo2_max: int | None
    stress_avg: int | None
    stress_min: int | None
    stress_max: int | None
    calories: int | None
    active_calories: int | None
    standing: int | None
    recovery_hours: int | None
    vitality_current: int | None
    source: str


@dataclass(frozen=True)
class ManualSampleRow:
    device_id: str
    ts_ms: int
    sample_type: int
    value: int | None
    source: str


@dataclass(frozen=True)
class HrvSampleRow:
    device_id: str
    ts_ms: int
    local_date: str
    hrv_ms: int
    source: str
    metric: str = "rmssd"


@dataclass(frozen=True)
class MindfulnessSessionRow:
    device_id: str
    start_ts_ms: int
    end_ts_ms: int
    duration_sec: int
    source: str
    session_type: str = "breathing"
    hr_before: int | None = None
    hr_after: int | None = None


@dataclass(frozen=True)
class SportWorkoutSampleRow:
    device_id: str
    workout_start_ms: int
    ts_sec: int
    segment_idx: int = 0
    steps: int | None = None
    heart_rate: int | None = None
    dist_dm: int | None = None
    stride_cm: int | None = None
    lat: float | None = None
    lon: float | None = None
    alt_m: float | None = None
    acc_m: float | None = None
    speed_mps: float | None = None
    is_stationary: int = 0
    source: str = "band_sport"
    cadence_spm: int | None = None
    pace_sec_km: int | None = None


@dataclass(frozen=True)
class SportWorkoutRow:
    device_id: str
    start_ts_ms: int
    end_ts_ms: int
    duration_sec: int
    file_subtype: int = 0
    xiaomi_type: int | None = None
    exercise_type: str = "exercise_other"
    title: str = "运动训练"
    calories: int | None = None
    distance_m: int | None = None
    steps: int | None = None
    hr_avg: int | None = None
    hr_min: int | None = None
    hr_max: int | None = None
    pace_avg_sec_km: int | None = None
    speed_max_kmh: float | None = None
    training_effect_aerobic: float | None = None
    training_effect_anaerobic: float | None = None
    workout_load: int | None = None
    recovery_hours: int | None = None
    vo2max: int | None = None
    hr_zones_json: str | None = None
    has_gps: int = 0
    gpx_path: str | None = None
    source: str = "band_sport"
    gps_valid_sec: int | None = None


@dataclass(frozen=True)
class BodyMetricRow:
    device_id: str
    day_date: str
    metric: str
    value: float
    unit: str
    source: str
    recorded_at: str | None = None


class HealthRawStore:
    def __init__(self, db_path: Path | str):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    _connect = connect

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(activity_minutes)").fetchall()}
            if "is_worn" not in cols:
                conn.execute("ALTER TABLE activity_minutes ADD COLUMN is_worn INTEGER")
            sl_cols = {r[1] for r in conn.execute("PRAGMA table_info(sleep_sessions)").fetchall()}
            for cname, ctype in (
                ("hrv_avg", "INTEGER"),
                ("hrv_min", "INTEGER"),
                ("hrv_max", "INTEGER"),
                ("client_record_id", "TEXT"),
            ):
                if cname not in sl_cols:
                    conn.execute(f"ALTER TABLE sleep_sessions ADD COLUMN {cname} {ctype}")
            sws_cols = {r[1] for r in conn.execute("PRAGMA table_info(sport_workout_samples)").fetchall()}
            for cname, ctype in (
                ("cadence_spm", "INTEGER"),
                ("pace_sec_km", "INTEGER"),
            ):
                if cname not in sws_cols:
                    conn.execute(f"ALTER TABLE sport_workout_samples ADD COLUMN {cname} {ctype}")
            sw_cols = {r[1] for r in conn.execute("PRAGMA table_info(sport_workouts)").fetchall()}
            if "gps_valid_sec" not in sw_cols:
                conn.execute("ALTER TABLE sport_workouts ADD COLUMN gps_valid_sec INTEGER NOT NULL DEFAULT 0")
                # One-time migration backfill for pre-existing has_gps=1 rows so revised Summaries never clobber them:
                # compute bounded 0 < dt <= 15s coverage from sport_workout_samples if present, else fallback to duration_sec.
                gps_rows = conn.execute(
                    "SELECT device_id, start_ts_ms, duration_sec FROM sport_workouts WHERE has_gps = 1"
                ).fetchall()
                for gr in gps_rows:
                    dev_g, st_g, dur_g = gr["device_id"], int(gr["start_ts_ms"]), max(0, int(gr["duration_sec"] or 0))
                    s_ts = [
                        int(sr["ts_sec"])
                        for sr in conn.execute(
                            """SELECT DISTINCT ts_sec FROM sport_workout_samples
                               WHERE device_id = ? AND workout_start_ms BETWEEN ? AND ?
                                 AND lat IS NOT NULL AND (acc_m IS NULL OR acc_m <= 25.0)
                               ORDER BY ts_sec ASC""",
                            (dev_g, st_g - 10_000, st_g + 10_000),
                        ).fetchall()
                    ]
                    if len(s_ts) >= 2:
                        cov_g = sum(b - a for a, b in pairwise(s_ts) if 0 < (b - a) <= 15)
                        cov_g = min(dur_g, cov_g) if dur_g > 0 else cov_g
                    else:
                        any_s = conn.execute(
                            """SELECT 1 FROM sport_workout_samples
                               WHERE device_id = ? AND workout_start_ms BETWEEN ? AND ? AND lat IS NOT NULL LIMIT 1""",
                            (dev_g, st_g - 10_000, st_g + 10_000),
                        ).fetchone()
                        cov_g = 0 if any_s is not None else dur_g
                    conn.execute(
                        "UPDATE sport_workouts SET gps_valid_sec = ? WHERE device_id = ? AND start_ts_ms = ?",
                        (cov_g, dev_g, st_g),
                    )

    def upsert_sleep_sessions(self, rows: Iterable[SleepSessionRow]) -> int:
        now = utc_now_iso()
        batch = [
            (
                r.device_id,
                r.start_ts_ms,
                r.wakeup_ts_ms,
                r.into_bed_ts_ms,
                r.wake_date,
                r.is_awake,
                r.total_min,
                r.deep_min,
                r.light_min,
                r.rem_min,
                r.awake_min,
                r.hrv_avg,
                r.hrv_min,
                r.hrv_max,
                r.source,
                now,
            )
            for r in rows
        ]
        if not batch:
            return 0
        sql = """
        INSERT INTO sleep_sessions (
            device_id, start_ts_ms, wakeup_ts_ms, into_bed_ts_ms, wake_date,
            is_awake, total_min, deep_min, light_min, rem_min, awake_min,
            hrv_avg, hrv_min, hrv_max, source, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(device_id, start_ts_ms) DO UPDATE SET
            wakeup_ts_ms   = CASE
                               WHEN sleep_sessions.source IN ('manual_calibrated', 'algo_calibrated')
                                 AND excluded.source NOT IN ('manual_calibrated', 'algo_calibrated')
                               THEN sleep_sessions.wakeup_ts_ms
                               ELSE COALESCE(excluded.wakeup_ts_ms, sleep_sessions.wakeup_ts_ms)
                             END,
            into_bed_ts_ms = COALESCE(sleep_sessions.into_bed_ts_ms, excluded.into_bed_ts_ms),
            wake_date      = CASE
                               WHEN sleep_sessions.source IN ('manual_calibrated', 'algo_calibrated')
                                 AND excluded.source NOT IN ('manual_calibrated', 'algo_calibrated')
                               THEN sleep_sessions.wake_date
                               ELSE excluded.wake_date
                             END,
            is_awake       = CASE
                               WHEN sleep_sessions.source IN ('manual_calibrated', 'algo_calibrated')
                                 AND excluded.source NOT IN ('manual_calibrated', 'algo_calibrated')
                               THEN sleep_sessions.is_awake
                               ELSE excluded.is_awake
                             END,
            total_min      = CASE
                               WHEN sleep_sessions.source IN ('manual_calibrated', 'algo_calibrated')
                                 AND excluded.source NOT IN ('manual_calibrated', 'algo_calibrated')
                               THEN sleep_sessions.total_min
                               ELSE COALESCE(excluded.total_min, sleep_sessions.total_min)
                             END,
            deep_min       = CASE
                               WHEN sleep_sessions.source IN ('manual_calibrated', 'algo_calibrated')
                                 AND excluded.source NOT IN ('manual_calibrated', 'algo_calibrated')
                               THEN sleep_sessions.deep_min
                               WHEN (COALESCE(excluded.deep_min, 0) + COALESCE(excluded.light_min, 0) + COALESCE(excluded.rem_min, 0)) > 0
                                 AND (COALESCE(excluded.deep_min, 0) + COALESCE(excluded.light_min, 0) + COALESCE(excluded.rem_min, 0))
                                     >= (COALESCE(sleep_sessions.deep_min, 0) + COALESCE(sleep_sessions.light_min, 0) + COALESCE(sleep_sessions.rem_min, 0))
                               THEN excluded.deep_min
                               ELSE COALESCE(sleep_sessions.deep_min, excluded.deep_min)
                             END,
            light_min      = CASE
                               WHEN sleep_sessions.source IN ('manual_calibrated', 'algo_calibrated')
                                 AND excluded.source NOT IN ('manual_calibrated', 'algo_calibrated')
                               THEN sleep_sessions.light_min
                               WHEN (COALESCE(excluded.deep_min, 0) + COALESCE(excluded.light_min, 0) + COALESCE(excluded.rem_min, 0)) > 0
                                 AND (COALESCE(excluded.deep_min, 0) + COALESCE(excluded.light_min, 0) + COALESCE(excluded.rem_min, 0))
                                     >= (COALESCE(sleep_sessions.deep_min, 0) + COALESCE(sleep_sessions.light_min, 0) + COALESCE(sleep_sessions.rem_min, 0))
                               THEN excluded.light_min
                               ELSE COALESCE(sleep_sessions.light_min, excluded.light_min)
                             END,
            rem_min        = CASE
                               WHEN sleep_sessions.source IN ('manual_calibrated', 'algo_calibrated')
                                 AND excluded.source NOT IN ('manual_calibrated', 'algo_calibrated')
                               THEN sleep_sessions.rem_min
                               WHEN (COALESCE(excluded.deep_min, 0) + COALESCE(excluded.light_min, 0) + COALESCE(excluded.rem_min, 0)) > 0
                                 AND (COALESCE(excluded.deep_min, 0) + COALESCE(excluded.light_min, 0) + COALESCE(excluded.rem_min, 0))
                                     >= (COALESCE(sleep_sessions.deep_min, 0) + COALESCE(sleep_sessions.light_min, 0) + COALESCE(sleep_sessions.rem_min, 0))
                               THEN excluded.rem_min
                               ELSE COALESCE(sleep_sessions.rem_min, excluded.rem_min)
                             END,
            awake_min      = CASE
                               WHEN sleep_sessions.source IN ('manual_calibrated', 'algo_calibrated')
                                 AND excluded.source NOT IN ('manual_calibrated', 'algo_calibrated')
                               THEN sleep_sessions.awake_min
                               WHEN (COALESCE(excluded.deep_min, 0) + COALESCE(excluded.light_min, 0) + COALESCE(excluded.rem_min, 0)) > 0
                                 AND (COALESCE(excluded.deep_min, 0) + COALESCE(excluded.light_min, 0) + COALESCE(excluded.rem_min, 0))
                                     >= (COALESCE(sleep_sessions.deep_min, 0) + COALESCE(sleep_sessions.light_min, 0) + COALESCE(sleep_sessions.rem_min, 0))
                               THEN excluded.awake_min
                               ELSE COALESCE(sleep_sessions.awake_min, excluded.awake_min)
                             END,
            hrv_avg        = CASE
                               WHEN sleep_sessions.source IN ('manual_calibrated', 'algo_calibrated')
                                 AND excluded.source NOT IN ('manual_calibrated', 'algo_calibrated')
                                 AND sleep_sessions.hrv_avg IS NOT NULL
                               THEN sleep_sessions.hrv_avg
                               WHEN sleep_sessions.hrv_min IS NOT NULL AND sleep_sessions.hrv_max IS NOT NULL
                                 AND sleep_sessions.hrv_max > sleep_sessions.hrv_min
                                 AND (excluded.hrv_min IS NULL OR excluded.hrv_max IS NULL OR excluded.hrv_max <= excluded.hrv_min)
                               THEN sleep_sessions.hrv_avg
                               ELSE COALESCE(excluded.hrv_avg, sleep_sessions.hrv_avg)
                             END,
            hrv_min        = CASE
                               WHEN sleep_sessions.source IN ('manual_calibrated', 'algo_calibrated')
                                 AND excluded.source NOT IN ('manual_calibrated', 'algo_calibrated')
                                 AND sleep_sessions.hrv_min IS NOT NULL
                               THEN sleep_sessions.hrv_min
                               WHEN sleep_sessions.hrv_min IS NOT NULL AND excluded.hrv_min IS NOT NULL
                               THEN MIN(sleep_sessions.hrv_min, excluded.hrv_min)
                               ELSE COALESCE(excluded.hrv_min, sleep_sessions.hrv_min)
                             END,
            hrv_max        = CASE
                               WHEN sleep_sessions.source IN ('manual_calibrated', 'algo_calibrated')
                                 AND excluded.source NOT IN ('manual_calibrated', 'algo_calibrated')
                                 AND sleep_sessions.hrv_max IS NOT NULL
                               THEN sleep_sessions.hrv_max
                               WHEN sleep_sessions.hrv_max IS NOT NULL AND excluded.hrv_max IS NOT NULL
                               THEN MAX(sleep_sessions.hrv_max, excluded.hrv_max)
                               ELSE COALESCE(excluded.hrv_max, sleep_sessions.hrv_max)
                             END,
            source         = CASE
                               WHEN sleep_sessions.source IN ('manual_calibrated', 'algo_calibrated')
                                 AND excluded.source NOT IN ('manual_calibrated', 'algo_calibrated')
                               THEN sleep_sessions.source
                               ELSE excluded.source
                             END,
            updated_at     = excluded.updated_at
        """
        with self._connect() as conn:
            # Guard against incoming raw BLE/SPP rows whose start_ts_ms shifted relative to an
            # existing manual_calibrated / algo_calibrated session. For `algo_calibrated`, if
            # firmware later appends a back-to-sleep continuation (`eff_wk > max_cal_wk + 15m`),
            # unlock and extend the anchored row in-place so auto-calibration cleanly re-runs.
            dev_ids = sorted({item[0] for item in batch})
            cal_ranges: dict[str, list[tuple[int, int, str]]] = {}
            for dev in dev_ids:
                crows = conn.execute(
                    """
                    SELECT start_ts_ms, wakeup_ts_ms, total_min, source
                    FROM sleep_sessions
                    WHERE device_id = ? AND source IN ('manual_calibrated', 'algo_calibrated')
                    """,
                    (dev,),
                ).fetchall()
                cal_ranges[dev] = [
                    (
                        int(cr["start_ts_ms"]),
                        int(cr["wakeup_ts_ms"] or (int(cr["start_ts_ms"]) + max(1, int(cr["total_min"] or 60)) * 60_000)),
                        str(cr["source"]),
                    )
                    for cr in crows
                ]
            filtered_batch = []
            extended_count = 0
            extend_threshold_ms = 15 * 60_000
            for item in batch:
                dev, st_ms, wk_ms = item[0], int(item[1]), item[2]
                t_min, src = item[6], item[14]
                if src not in ("manual_calibrated", "algo_calibrated") and cal_ranges.get(dev):
                    eff_wk = int(wk_ms) if wk_ms is not None else (st_ms + max(1, int(t_min or 60)) * 60_000)
                    overlapping = [
                        (c_st, c_wk, c_src)
                        for c_st, c_wk, c_src in cal_ranges[dev]
                        if st_ms < c_wk and eff_wk > c_st
                    ]
                    if overlapping:
                        has_manual = any(c_src == "manual_calibrated" for _, _, c_src in overlapping)
                        max_cal_wk = max(c_wk for _, c_wk, _ in overlapping)
                        if (not has_manual) and eff_wk > max_cal_wk + extend_threshold_ms:
                            self._unlock_and_extend_algo_sleep(conn, dev, item, overlapping, eff_wk, now)
                            overlap_starts = {c_st for c_st, _, _ in overlapping}
                            cal_ranges[dev] = [r for r in cal_ranges[dev] if r[0] not in overlap_starts]
                            extended_count += 1
                        continue
                filtered_batch.append(item)
            if filtered_batch:
                conn.executemany(sql, filtered_batch)
        return len(filtered_batch) + extended_count

    @staticmethod
    def _unlock_and_extend_algo_sleep(
        conn: sqlite3.Connection,
        dev: str,
        item: tuple[Any, ...],
        overlapping: list[tuple[int, int, str]],
        eff_wk: int,
        now: str,
    ) -> None:
        """Unlock and extend an `algo_calibrated` row in-place when firmware appends a continuation."""
        st_ms = int(item[1])
        overlapping.sort(key=lambda x: x[0])
        anchor_st = overlapping[0][0]
        for extra_st, _, _ in overlapping[1:]:
            conn.execute(
                "DELETE FROM sleep_sessions WHERE device_id = ? AND start_ts_ms = ?",
                (dev, extra_st),
            )
        conn.execute(
            """
            DELETE FROM sleep_stages
            WHERE device_id = ? AND source = 'algo_calibrated' AND ts_ms >= ? AND ts_ms <= ?
            """,
            (dev, min(anchor_st, st_ms), eff_wk),
        )
        conn.execute(
            """
            UPDATE sleep_sessions
            SET wakeup_ts_ms   = ?,
                wake_date      = ?,
                is_awake       = ?,
                total_min      = ?,
                deep_min       = ?,
                light_min      = ?,
                rem_min        = ?,
                awake_min      = ?,
                hrv_avg        = COALESCE(?, hrv_avg),
                hrv_min        = CASE
                                   WHEN hrv_min IS NOT NULL AND ? IS NOT NULL THEN MIN(hrv_min, ?)
                                   ELSE COALESCE(?, hrv_min)
                                 END,
                hrv_max        = CASE
                                   WHEN hrv_max IS NOT NULL AND ? IS NOT NULL THEN MAX(hrv_max, ?)
                                   ELSE COALESCE(?, hrv_max)
                                 END,
                source         = ?,
                updated_at     = ?
            WHERE device_id = ? AND start_ts_ms = ?
            """,
            (
                eff_wk,
                item[4],
                item[5],
                item[6],
                item[7],
                item[8],
                item[9],
                item[10],
                item[11],
                item[12],
                item[12],
                item[12],
                item[13],
                item[13],
                item[13],
                item[14],
                now,
                dev,
                anchor_st,
            ),
        )

    def calibrate_sleep_session(
        self,
        device_id: str,
        *,
        start_ts_ms: int,
        wakeup_ts_ms: int,
        wake_date: str,
        total_min: int | None = None,
        clear_stages: bool = False,
        deep_min: int | None = None,
        light_min: int | None = None,
        rem_min: int | None = None,
        awake_min: int | None = None,
        hrv_avg: int | None = None,
        hrv_min: int | None = None,
        hrv_max: int | None = None,
        stages: Iterable[SleepStageRow] | None = None,
        client_record_id: str | None = None,
        source_label: str = "manual_calibrated",
    ) -> dict[str, Any]:
        """Calibrate a sleep session's boundaries/stages and protect it from automatic overwrite.

        Marks the row with `source = 'manual_calibrated'`, deletes any superseded overlapping raw
        rows (e.g. when onset is shifted earlier), preserves the original Health Connect
        `client_record_id` so phone sync replaces in-place without duplicates, and optionally
        replaces `sleep_stages` inside the calibrated window with `algo_calibrated` transitions.
        """
        st_ms = int(start_ts_ms)
        wk_ms = int(wakeup_ts_ms)
        if wk_ms <= st_ms:
            raise ValueError("wakeup_ts_ms must be greater than start_ts_ms")
        eff_source = source_label if source_label in ("manual_calibrated", "algo_calibrated") else "manual_calibrated"
        eff_total = int(total_min) if total_min is not None else max(1, int(round((wk_ms - st_ms) / 60_000.0)))
        now = utc_now_iso()
        stage_list = list(stages) if stages is not None else None
        with self._connect() as conn:
            prev = conn.execute(
                "SELECT * FROM sleep_sessions WHERE device_id = ? AND start_ts_ms = ?",
                (device_id, st_ms),
            ).fetchone()
            overlaps = conn.execute(
                """
                SELECT * FROM sleep_sessions
                WHERE device_id = ?
                  AND start_ts_ms != ?
                  AND start_ts_ms < ?
                  AND COALESCE(wakeup_ts_ms, start_ts_ms + COALESCE(total_min, 60) * 60000) > ?
                ORDER BY start_ts_ms ASC
                """,
                (device_id, st_ms, wk_ms, st_ms),
            ).fetchall()

            anchor = prev if prev is not None else (overlaps[0] if overlaps else None)
            into_bed = int(anchor["into_bed_ts_ms"]) if (anchor and anchor["into_bed_ts_ms"] is not None) else st_ms
            eff_hrv_avg = hrv_avg if hrv_avg is not None else (anchor["hrv_avg"] if anchor else None)
            eff_hrv_min = hrv_min if hrv_min is not None else (anchor["hrv_min"] if anchor else None)
            eff_hrv_max = hrv_max if hrv_max is not None else (anchor["hrv_max"] if anchor else None)

            if clear_stages and stage_list is None:
                eff_deep = deep_min
                eff_light = light_min
                eff_rem = rem_min
                eff_awake = awake_min
            else:
                eff_deep = deep_min if deep_min is not None else (anchor["deep_min"] if anchor else None)
                eff_light = light_min if light_min is not None else (anchor["light_min"] if anchor else None)
                eff_rem = rem_min if rem_min is not None else (anchor["rem_min"] if anchor else None)
                eff_awake = awake_min if awake_min is not None else (anchor["awake_min"] if anchor else None)

            # Preserve Health Connect client_record_id across onset boundary shifts so Android
            # deleteRecords(clientRecordIdsList) replaces the previous session with zero duplicates.
            eff_client_id = (client_record_id or "").strip() or None
            if eff_client_id is None and prev is not None and prev["client_record_id"]:
                eff_client_id = str(prev["client_record_id"])
            if eff_client_id is None and overlaps:
                for ov in overlaps:
                    if ov["client_record_id"]:
                        eff_client_id = str(ov["client_record_id"])
                        break
                if eff_client_id is None:
                    eff_client_id = f"miband11:sleep:{int(overlaps[0]['start_ts_ms'])}"
            if eff_client_id is None:
                eff_client_id = f"miband11:sleep:{st_ms}"

            # Snapshot pre-calibration sessions & stages so calibration is 100% reversible (never one-way!)
            prev_sessions_snap = [dict(r) for r in ([prev] if prev is not None else []) + list(overlaps)]
            snap_lo = st_ms
            snap_hi = wk_ms
            for ps in prev_sessions_snap:
                ps_st = int(ps["start_ts_ms"])
                ps_wk = int(ps["wakeup_ts_ms"] or (ps_st + int(ps.get("total_min") or 60) * 60_000))
                snap_lo = min(snap_lo, ps_st)
                snap_hi = max(snap_hi, ps_wk)
            prev_stages_snap = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT device_id, ts_ms, stage_code, stage_name, source, updated_at
                    FROM sleep_stages
                    WHERE device_id = ? AND ts_ms >= ? AND ts_ms <= ?
                    ORDER BY ts_ms ASC
                    """,
                    (device_id, snap_lo, snap_hi),
                ).fetchall()
            ]
            cal_cur = conn.execute(
                """
                INSERT INTO sleep_calibration_history (
                    device_id, created_at, mode, calibrated_start_ms, calibrated_wake_ms,
                    prev_sessions_json, prev_stages_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    device_id,
                    now,
                    "calibrate_sleep_session",
                    st_ms,
                    wk_ms,
                    json.dumps(prev_sessions_snap, ensure_ascii=False),
                    json.dumps(prev_stages_snap, ensure_ascii=False),
                ),
            )
            cal_history_id = int(cal_cur.lastrowid)

            # Remove superseded overlapping rows before inserting calibrated row
            stage_lo = st_ms
            stage_hi = wk_ms
            for ov in overlaps:
                ov_st = int(ov["start_ts_ms"])
                ov_wk = int(ov["wakeup_ts_ms"] or (ov_st + int(ov["total_min"] or 60) * 60_000))
                stage_lo = min(stage_lo, ov_st)
                stage_hi = max(stage_hi, ov_wk)
                conn.execute(
                    "DELETE FROM sleep_sessions WHERE device_id = ? AND start_ts_ms = ?",
                    (device_id, ov_st),
                )

            conn.execute(
                """
                INSERT INTO sleep_sessions (
                    device_id, start_ts_ms, wakeup_ts_ms, into_bed_ts_ms, wake_date,
                    is_awake, total_min, deep_min, light_min, rem_min, awake_min,
                    hrv_avg, hrv_min, hrv_max, client_record_id, source, updated_at
                ) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(device_id, start_ts_ms) DO UPDATE SET
                    wakeup_ts_ms     = excluded.wakeup_ts_ms,
                    into_bed_ts_ms   = excluded.into_bed_ts_ms,
                    wake_date        = excluded.wake_date,
                    is_awake         = 1,
                    total_min        = excluded.total_min,
                    deep_min         = excluded.deep_min,
                    light_min        = excluded.light_min,
                    rem_min          = excluded.rem_min,
                    awake_min        = excluded.awake_min,
                    hrv_avg          = excluded.hrv_avg,
                    hrv_min          = excluded.hrv_min,
                    hrv_max          = excluded.hrv_max,
                    client_record_id = excluded.client_record_id,
                    source           = excluded.source,
                    updated_at       = excluded.updated_at
                """,
                (
                    device_id,
                    st_ms,
                    wk_ms,
                    into_bed,
                    wake_date,
                    eff_total,
                    eff_deep,
                    eff_light,
                    eff_rem,
                    eff_awake,
                    eff_hrv_avg,
                    eff_hrv_min,
                    eff_hrv_max,
                    eff_client_id,
                    eff_source,
                    now,
                ),
            )

            if stage_list is not None:
                conn.execute(
                    "DELETE FROM sleep_stages WHERE device_id = ? AND ts_ms >= ? AND ts_ms <= ?",
                    (device_id, stage_lo, stage_hi),
                )
                if stage_list:
                    conn.executemany(
                        """
                        INSERT INTO sleep_stages (device_id, ts_ms, stage_code, stage_name, source, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        ON CONFLICT(device_id, ts_ms) DO UPDATE SET
                            stage_code = excluded.stage_code,
                            stage_name = excluded.stage_name,
                            source     = excluded.source,
                            updated_at = excluded.updated_at
                        """,
                        [
                            (
                                s.device_id,
                                int(s.ts_ms),
                                int(s.stage_code),
                                str(s.stage_name),
                                str(s.source or "algo_calibrated"),
                                now,
                            )
                            for s in stage_list
                        ],
                    )
            elif clear_stages:
                conn.execute(
                    "DELETE FROM sleep_stages WHERE device_id = ? AND ts_ms >= ? AND ts_ms <= ?",
                    (device_id, stage_lo, stage_hi),
                )

            row = conn.execute(
                "SELECT * FROM sleep_sessions WHERE device_id = ? AND start_ts_ms = ?",
                (device_id, st_ms),
            ).fetchone()
            out = dict(row) if row else {}
            out["calibration_id"] = cal_history_id
            return out

    def list_sleep_calibration_history(
        self,
        device_id: str,
        *,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Return recent reversible sleep calibration snapshots for audit / rollback."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, device_id, created_at, mode, calibrated_start_ms, calibrated_wake_ms, reverted_at
                FROM sleep_calibration_history
                WHERE device_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (device_id, int(limit)),
            ).fetchall()
            return [dict(r) for r in rows]

    def revert_sleep_calibration(
        self,
        device_id: str,
        calibration_id: int,
    ) -> dict[str, Any]:
        """Roll back a calibrated sleep session to its exact pre-calibration sessions & stages snapshot."""
        now = utc_now_iso()
        with self._connect() as conn:
            rec = conn.execute(
                "SELECT * FROM sleep_calibration_history WHERE device_id = ? AND id = ?",
                (device_id, int(calibration_id)),
            ).fetchone()
            if rec is None:
                raise ValueError(f"Calibration history id={calibration_id} not found")
            if rec["reverted_at"]:
                return {"ok": True, "alreadyReverted": True, "calibrationId": int(calibration_id)}

            cal_st = int(rec["calibrated_start_ms"])
            cal_wk = int(rec["calibrated_wake_ms"])
            prev_sessions = json.loads(rec["prev_sessions_json"] or "[]")
            prev_stages = json.loads(rec["prev_stages_json"] or "[]")

            # Remove the calibrated session & its stages
            conn.execute(
                "DELETE FROM sleep_sessions WHERE device_id = ? AND start_ts_ms = ?",
                (device_id, cal_st),
            )
            conn.execute(
                "DELETE FROM sleep_stages WHERE device_id = ? AND ts_ms >= ? AND ts_ms <= ?",
                (device_id, cal_st, cal_wk),
            )

            # Restore exact pre-calibration sessions & stages
            for ps in prev_sessions:
                conn.execute(
                    """
                    INSERT INTO sleep_sessions (
                        device_id, start_ts_ms, wakeup_ts_ms, into_bed_ts_ms, wake_date,
                        is_awake, total_min, deep_min, light_min, rem_min, awake_min,
                        hrv_avg, hrv_min, hrv_max, client_record_id, source, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(device_id, start_ts_ms) DO UPDATE SET
                        wakeup_ts_ms     = excluded.wakeup_ts_ms,
                        into_bed_ts_ms   = excluded.into_bed_ts_ms,
                        wake_date        = excluded.wake_date,
                        is_awake         = excluded.is_awake,
                        total_min        = excluded.total_min,
                        deep_min         = excluded.deep_min,
                        light_min        = excluded.light_min,
                        rem_min          = excluded.rem_min,
                        awake_min        = excluded.awake_min,
                        hrv_avg          = excluded.hrv_avg,
                        hrv_min          = excluded.hrv_min,
                        hrv_max          = excluded.hrv_max,
                        client_record_id = excluded.client_record_id,
                        source           = excluded.source,
                        updated_at       = excluded.updated_at
                    """,
                    (
                        ps["device_id"],
                        int(ps["start_ts_ms"]),
                        ps.get("wakeup_ts_ms"),
                        ps.get("into_bed_ts_ms"),
                        ps["wake_date"],
                        int(ps.get("is_awake") or 0),
                        ps.get("total_min"),
                        ps.get("deep_min"),
                        ps.get("light_min"),
                        ps.get("rem_min"),
                        ps.get("awake_min"),
                        ps.get("hrv_avg"),
                        ps.get("hrv_min"),
                        ps.get("hrv_max"),
                        ps.get("client_record_id"),
                        ps.get("source") or "mobile_spp",
                        now,
                    ),
                )
            for st in prev_stages:
                conn.execute(
                    """
                    INSERT INTO sleep_stages (device_id, ts_ms, stage_code, stage_name, source, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(device_id, ts_ms) DO UPDATE SET
                        stage_code = excluded.stage_code,
                        stage_name = excluded.stage_name,
                        source     = excluded.source,
                        updated_at = excluded.updated_at
                    """,
                    (
                        st["device_id"],
                        int(st["ts_ms"]),
                        int(st["stage_code"]),
                        str(st["stage_name"]),
                        str(st.get("source") or "mobile_spp"),
                        now,
                    ),
                )
            conn.execute(
                "UPDATE sleep_calibration_history SET reverted_at = ? WHERE id = ?",
                (now, int(calibration_id)),
            )
            return {
                "ok": True,
                "calibrationId": int(calibration_id),
                "restoredSessions": len(prev_sessions),
                "restoredStages": len(prev_stages),
            }

    def upsert_sleep_stages(self, rows: Iterable[SleepStageRow]) -> int:
        now = utc_now_iso()
        batch = [
            (r.device_id, int(r.ts_ms), int(r.stage_code), r.stage_name, r.source, now)
            for r in rows
        ]
        if not batch:
            return 0
        sql = """
        INSERT INTO sleep_stages (device_id, ts_ms, stage_code, stage_name, source, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(device_id, ts_ms) DO UPDATE SET
            stage_code = CASE
                           WHEN sleep_stages.source = 'algo_calibrated' AND excluded.source != 'algo_calibrated'
                           THEN sleep_stages.stage_code
                           ELSE excluded.stage_code
                         END,
            stage_name = CASE
                           WHEN sleep_stages.source = 'algo_calibrated' AND excluded.source != 'algo_calibrated'
                           THEN sleep_stages.stage_name
                           ELSE excluded.stage_name
                         END,
            source     = CASE
                           WHEN sleep_stages.source = 'algo_calibrated' AND excluded.source != 'algo_calibrated'
                           THEN sleep_stages.source
                           ELSE excluded.source
                         END,
            updated_at = excluded.updated_at
        """
        with self._connect() as conn:
            dev_ids = sorted({item[0] for item in batch})
            cal_ranges: dict[str, list[tuple[int, int]]] = {}
            for dev in dev_ids:
                crows = conn.execute(
                    """
                    SELECT start_ts_ms, wakeup_ts_ms, total_min
                    FROM sleep_sessions
                    WHERE device_id = ? AND source = 'manual_calibrated'
                    """,
                    (dev,),
                ).fetchall()
                cal_ranges[dev] = [
                    (
                        int(cr["start_ts_ms"]),
                        int(cr["wakeup_ts_ms"] or (int(cr["start_ts_ms"]) + max(1, int(cr["total_min"] or 60)) * 60_000)),
                    )
                    for cr in crows
                ]
            filtered = []
            for item in batch:
                dev, ts_ms, src = item[0], item[1], item[4]
                if src != "algo_calibrated" and cal_ranges.get(dev):
                    if any(c_st <= ts_ms <= c_wk for c_st, c_wk in cal_ranges[dev]):
                        continue
                filtered.append(item)
            if filtered:
                conn.executemany(sql, filtered)
        return len(filtered)

    def upsert_activity_minutes(self, rows: Iterable[ActivityMinuteRow]) -> int:
        now = utc_now_iso()
        batch = [
            (
                r.device_id,
                r.ts_ms,
                r.local_date,
                r.steps,
                r.heart_rate,
                r.spo2,
                r.stress,
                r.distance_cm,
                r.active_calories,
                r.energy,
                r.raw_intensity,
                r.raw_kind,
                r.is_worn,
                r.source,
                now,
            )
            for r in rows
        ]
        if not batch:
            return 0
        sql = """
        INSERT INTO activity_minutes (
            device_id, ts_ms, local_date, steps, heart_rate, spo2, stress,
            distance_cm, active_calories, energy, raw_intensity, raw_kind, is_worn, source, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(device_id, ts_ms) DO UPDATE SET
            local_date      = excluded.local_date,
            steps           = COALESCE(excluded.steps, activity_minutes.steps),
            heart_rate      = COALESCE(excluded.heart_rate, activity_minutes.heart_rate),
            spo2            = COALESCE(excluded.spo2, activity_minutes.spo2),
            stress          = COALESCE(excluded.stress, activity_minutes.stress),
            distance_cm     = COALESCE(excluded.distance_cm, activity_minutes.distance_cm),
            active_calories = COALESCE(excluded.active_calories, activity_minutes.active_calories),
            energy          = COALESCE(excluded.energy, activity_minutes.energy),
            raw_intensity   = COALESCE(excluded.raw_intensity, activity_minutes.raw_intensity),
            raw_kind        = COALESCE(excluded.raw_kind, activity_minutes.raw_kind),
            is_worn         = COALESCE(excluded.is_worn, activity_minutes.is_worn),
            source          = excluded.source,
            updated_at      = excluded.updated_at
        """
        with self._connect() as conn:
            conn.executemany(sql, batch)
        return len(batch)

    def upsert_daily_summaries(self, rows: Iterable[DailySummaryRow]) -> int:
        now = utc_now_iso()

        def _bound(val: int | None, lo: int, hi: int) -> int | None:
            if val is None:
                return None
            iv = int(val)
            return iv if lo <= iv <= hi else None

        batch = [
            (
                r.device_id,
                r.day_date,
                r.ts_ms,
                r.steps,
                _bound(r.hr_resting, 35, 140),
                _bound(r.hr_avg, 30, 230),
                _bound(r.hr_min, 30, 230),
                _bound(r.hr_max, 30, 230),
                _bound(r.spo2_avg, 50, 100),
                _bound(r.spo2_min, 50, 100),
                _bound(r.spo2_max, 50, 100),
                _bound(r.stress_avg, 1, 100),
                _bound(r.stress_min, 1, 100),
                _bound(r.stress_max, 1, 100),
                r.calories,
                r.active_calories,
                _bound(r.standing, 0, 24),
                r.recovery_hours,
                r.vitality_current,
                r.source,
                now,
            )
            for r in rows
        ]
        if not batch:
            return 0
        sql = """
        INSERT INTO daily_summaries (
            device_id, day_date, ts_ms, steps, hr_resting, hr_avg, hr_min, hr_max,
            spo2_avg, spo2_min, spo2_max, stress_avg, stress_min, stress_max,
            calories, active_calories, standing, recovery_hours, vitality_current,
            source, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(device_id, day_date) DO UPDATE SET
            ts_ms            = MAX(daily_summaries.ts_ms, excluded.ts_ms),
            steps            = COALESCE(MAX(daily_summaries.steps, excluded.steps), excluded.steps, daily_summaries.steps),
            hr_resting       = CASE
                                   WHEN excluded.hr_resting IS NULL THEN
                                       CASE WHEN daily_summaries.hr_resting BETWEEN 35 AND 140 THEN daily_summaries.hr_resting ELSE NULL END
                                   WHEN daily_summaries.hr_resting IS NULL OR daily_summaries.hr_resting NOT BETWEEN 35 AND 140 THEN excluded.hr_resting
                                   ELSE MIN(daily_summaries.hr_resting, excluded.hr_resting)
                               END,
            hr_avg           = COALESCE(excluded.hr_avg, CASE WHEN daily_summaries.hr_avg BETWEEN 30 AND 230 THEN daily_summaries.hr_avg ELSE NULL END),
            hr_min           = CASE
                                   WHEN excluded.hr_min IS NULL THEN
                                       CASE WHEN daily_summaries.hr_min BETWEEN 30 AND 230 THEN daily_summaries.hr_min ELSE NULL END
                                   WHEN daily_summaries.hr_min IS NULL OR daily_summaries.hr_min NOT BETWEEN 30 AND 230 THEN excluded.hr_min
                                   ELSE MIN(daily_summaries.hr_min, excluded.hr_min)
                               END,
            hr_max           = CASE
                                   WHEN excluded.hr_max IS NULL THEN
                                       CASE WHEN daily_summaries.hr_max BETWEEN 30 AND 230 THEN daily_summaries.hr_max ELSE NULL END
                                   WHEN daily_summaries.hr_max IS NULL OR daily_summaries.hr_max NOT BETWEEN 30 AND 230 THEN excluded.hr_max
                                   ELSE MAX(daily_summaries.hr_max, excluded.hr_max)
                               END,
            spo2_avg         = COALESCE(excluded.spo2_avg, CASE WHEN daily_summaries.spo2_avg BETWEEN 50 AND 100 THEN daily_summaries.spo2_avg ELSE NULL END),
            spo2_min         = CASE
                                   WHEN excluded.spo2_min IS NULL THEN
                                       CASE WHEN daily_summaries.spo2_min BETWEEN 50 AND 100 THEN daily_summaries.spo2_min ELSE NULL END
                                   WHEN daily_summaries.spo2_min IS NULL OR daily_summaries.spo2_min NOT BETWEEN 50 AND 100 THEN excluded.spo2_min
                                   ELSE MIN(daily_summaries.spo2_min, excluded.spo2_min)
                               END,
            spo2_max         = CASE
                                   WHEN excluded.spo2_max IS NULL THEN
                                       CASE WHEN daily_summaries.spo2_max BETWEEN 50 AND 100 THEN daily_summaries.spo2_max ELSE NULL END
                                   WHEN daily_summaries.spo2_max IS NULL OR daily_summaries.spo2_max NOT BETWEEN 50 AND 100 THEN excluded.spo2_max
                                   ELSE MAX(daily_summaries.spo2_max, excluded.spo2_max)
                               END,
            stress_avg       = COALESCE(excluded.stress_avg, CASE WHEN daily_summaries.stress_avg BETWEEN 1 AND 100 THEN daily_summaries.stress_avg ELSE NULL END),
            stress_min       = CASE
                                   WHEN excluded.stress_min IS NULL THEN
                                       CASE WHEN daily_summaries.stress_min BETWEEN 1 AND 100 THEN daily_summaries.stress_min ELSE NULL END
                                   WHEN daily_summaries.stress_min IS NULL OR daily_summaries.stress_min NOT BETWEEN 1 AND 100 THEN excluded.stress_min
                                   ELSE MIN(daily_summaries.stress_min, excluded.stress_min)
                               END,
            stress_max       = CASE
                                   WHEN excluded.stress_max IS NULL THEN
                                       CASE WHEN daily_summaries.stress_max BETWEEN 1 AND 100 THEN daily_summaries.stress_max ELSE NULL END
                                   WHEN daily_summaries.stress_max IS NULL OR daily_summaries.stress_max NOT BETWEEN 1 AND 100 THEN excluded.stress_max
                                   ELSE MAX(daily_summaries.stress_max, excluded.stress_max)
                               END,
            calories         = COALESCE(MAX(daily_summaries.calories, excluded.calories), excluded.calories, daily_summaries.calories),
            active_calories  = COALESCE(MAX(daily_summaries.active_calories, excluded.active_calories), excluded.active_calories, daily_summaries.active_calories),
            standing         = CASE
                                   WHEN excluded.standing IS NULL THEN daily_summaries.standing
                                   WHEN daily_summaries.standing IS NULL OR daily_summaries.standing > 24 THEN excluded.standing
                                   ELSE MAX(daily_summaries.standing, excluded.standing)
                               END,
            recovery_hours   = COALESCE(excluded.recovery_hours, daily_summaries.recovery_hours),
            vitality_current = COALESCE(excluded.vitality_current, daily_summaries.vitality_current),
            source           = excluded.source,
            updated_at       = excluded.updated_at
        """
        with self._connect() as conn:
            conn.executemany(sql, batch)
        return len(batch)

    def upsert_manual_samples(self, rows: Iterable[ManualSampleRow]) -> int:
        now = utc_now_iso()
        batch = [
            (r.device_id, r.ts_ms, r.sample_type, r.value, r.source, now)
            for r in rows
        ]
        if not batch:
            return 0
        sql = """
        INSERT INTO manual_samples (device_id, ts_ms, sample_type, value, source, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(device_id, ts_ms, sample_type) DO UPDATE SET
            value      = COALESCE(excluded.value, manual_samples.value),
            source     = excluded.source,
            updated_at = excluded.updated_at
        """
        with self._connect() as conn:
            conn.executemany(sql, batch)
        return len(batch)

    def upsert_hrv_samples(self, rows: Iterable[HrvSampleRow]) -> int:
        now = utc_now_iso()
        batch = [
            (r.device_id, r.ts_ms, r.local_date, int(r.hrv_ms), r.metric, r.source, now)
            for r in rows
            if 1 <= int(r.hrv_ms) <= 250
        ]
        if not batch:
            return 0
        sql = """
        INSERT INTO hrv_samples (device_id, ts_ms, local_date, hrv_ms, metric, source, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(device_id, ts_ms) DO UPDATE SET
            local_date = excluded.local_date,
            hrv_ms     = excluded.hrv_ms,
            metric     = excluded.metric,
            source     = excluded.source,
            updated_at = excluded.updated_at
        """
        with self._connect() as conn:
            conn.executemany(sql, batch)
        return len(batch)

    def upsert_mindfulness_sessions(self, rows: Iterable[MindfulnessSessionRow]) -> int:
        now = utc_now_iso()
        batch = [
            (
                r.device_id,
                r.start_ts_ms,
                r.end_ts_ms,
                r.session_type,
                max(1, int(r.duration_sec)),
                r.hr_before,
                r.hr_after,
                r.source,
                now,
            )
            for r in rows
            if r.end_ts_ms > r.start_ts_ms
        ]
        if not batch:
            return 0
        sql = """
        INSERT INTO mindfulness_sessions (
            device_id, start_ts_ms, end_ts_ms, session_type, duration_sec,
            hr_before, hr_after, source, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(device_id, start_ts_ms) DO UPDATE SET
            end_ts_ms    = MAX(mindfulness_sessions.end_ts_ms, excluded.end_ts_ms),
            session_type = excluded.session_type,
            duration_sec = MAX(mindfulness_sessions.duration_sec, excluded.duration_sec),
            hr_before    = COALESCE(excluded.hr_before, mindfulness_sessions.hr_before),
            hr_after     = COALESCE(excluded.hr_after, mindfulness_sessions.hr_after),
            source       = excluded.source,
            updated_at   = excluded.updated_at
        """
        with self._connect() as conn:
            conn.executemany(sql, batch)
        return len(batch)

    def upsert_sport_workouts(self, rows: Iterable[SportWorkoutRow]) -> int:
        now = utc_now_iso()
        batch = [
            (
                r.device_id,
                int(r.start_ts_ms),
                max(int(r.end_ts_ms), int(r.start_ts_ms) + 1000),
                max(0, int(r.duration_sec)),
                int(r.file_subtype),
                int(r.xiaomi_type) if r.xiaomi_type is not None else None,
                str(r.exercise_type or "exercise_other"),
                str(r.title or "运动训练"),
                int(r.calories) if r.calories is not None and r.calories > 0 else None,
                int(r.distance_m) if r.distance_m is not None and r.distance_m > 0 else None,
                int(r.steps) if r.steps is not None and r.steps > 0 else None,
                int(r.hr_avg) if r.hr_avg is not None and 20 <= r.hr_avg <= 240 else None,
                int(r.hr_min) if r.hr_min is not None and 20 <= r.hr_min <= 240 else None,
                int(r.hr_max) if r.hr_max is not None and 20 <= r.hr_max <= 240 else None,
                int(r.pace_avg_sec_km) if r.pace_avg_sec_km is not None and r.pace_avg_sec_km > 0 else None,
                round(float(r.speed_max_kmh), 2) if r.speed_max_kmh is not None and r.speed_max_kmh > 0 else None,
                round(float(r.training_effect_aerobic), 1)
                if r.training_effect_aerobic is not None and r.training_effect_aerobic > 0
                else None,
                round(float(r.training_effect_anaerobic), 1)
                if r.training_effect_anaerobic is not None and r.training_effect_anaerobic > 0
                else None,
                int(r.workout_load) if r.workout_load is not None and r.workout_load > 0 else None,
                int(r.recovery_hours) if r.recovery_hours is not None and r.recovery_hours > 0 else None,
                int(r.vo2max) if r.vo2max is not None and 10 <= r.vo2max <= 100 else None,
                r.hr_zones_json,
                1 if r.has_gps else 0,
                (max(0, int(r.gps_valid_sec)) if r.gps_valid_sec is not None else (max(0, int(r.duration_sec)) if r.has_gps else 0)),
                r.gpx_path,
                str(r.source or "band_sport"),
                now,
            )
            for r in rows
            if int(r.start_ts_ms) > 0
        ]
        if not batch:
            return 0
        sql = """
        INSERT INTO sport_workouts (
            device_id, start_ts_ms, end_ts_ms, duration_sec, file_subtype, xiaomi_type,
            exercise_type, title, calories, distance_m, steps, hr_avg, hr_min, hr_max,
            pace_avg_sec_km, speed_max_kmh, training_effect_aerobic, training_effect_anaerobic,
            workout_load, recovery_hours, vo2max, hr_zones_json, has_gps, gps_valid_sec, gpx_path, source, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(device_id, start_ts_ms) DO UPDATE SET
            end_ts_ms                 = MAX(sport_workouts.end_ts_ms, excluded.end_ts_ms),
            duration_sec              = CASE
                WHEN excluded.has_gps = 0 THEN excluded.duration_sec
                WHEN sport_workouts.has_gps = 0
                     OR sport_workouts.xiaomi_type IS NOT NULL
                     OR sport_workouts.calories IS NOT NULL
                     OR sport_workouts.hr_avg IS NOT NULL
                    THEN sport_workouts.duration_sec
                ELSE MAX(sport_workouts.duration_sec, excluded.duration_sec)
            END,
            file_subtype              = CASE WHEN excluded.file_subtype > 0 THEN excluded.file_subtype ELSE sport_workouts.file_subtype END,
            xiaomi_type               = COALESCE(excluded.xiaomi_type, sport_workouts.xiaomi_type),
            exercise_type             = CASE
                WHEN excluded.xiaomi_type IS NOT NULL THEN excluded.exercise_type
                WHEN sport_workouts.xiaomi_type IS NULL
                     AND sport_workouts.exercise_type IN ('exercise_other', 'walking')
                     AND excluded.exercise_type != 'exercise_other'
                    THEN excluded.exercise_type
                ELSE sport_workouts.exercise_type
            END,
            title                     = CASE
                WHEN excluded.xiaomi_type IS NOT NULL THEN excluded.title
                WHEN sport_workouts.xiaomi_type IS NULL
                     AND sport_workouts.exercise_type IN ('exercise_other', 'walking')
                     AND excluded.exercise_type != 'exercise_other'
                    THEN excluded.title
                ELSE sport_workouts.title
            END,
            calories                  = COALESCE(excluded.calories, sport_workouts.calories),
            distance_m                = CASE
                WHEN excluded.has_gps = 1 AND excluded.gps_valid_sec > 0
                     AND excluded.gps_valid_sec * 100 >= (
                         CASE
                             WHEN excluded.has_gps = 0 THEN excluded.duration_sec
                             WHEN sport_workouts.has_gps = 0
                                  OR sport_workouts.xiaomi_type IS NOT NULL
                                  OR sport_workouts.calories IS NOT NULL
                                  OR sport_workouts.hr_avg IS NOT NULL
                                 THEN sport_workouts.duration_sec
                             ELSE MAX(sport_workouts.duration_sec, excluded.duration_sec)
                         END
                     ) * 85
                    THEN COALESCE(excluded.distance_m, sport_workouts.distance_m)
                WHEN excluded.has_gps = 1
                    THEN COALESCE(sport_workouts.distance_m, excluded.distance_m)
                WHEN sport_workouts.has_gps = 1 AND COALESCE(sport_workouts.gps_valid_sec, 0) > 0
                     AND COALESCE(sport_workouts.gps_valid_sec, 0) * 100 >= (
                         CASE
                             WHEN excluded.has_gps = 0 THEN excluded.duration_sec
                             WHEN sport_workouts.has_gps = 0
                                  OR sport_workouts.xiaomi_type IS NOT NULL
                                  OR sport_workouts.calories IS NOT NULL
                                  OR sport_workouts.hr_avg IS NOT NULL
                                 THEN sport_workouts.duration_sec
                             ELSE MAX(sport_workouts.duration_sec, excluded.duration_sec)
                         END
                     ) * 85
                    THEN COALESCE(sport_workouts.distance_m, excluded.distance_m)
                ELSE COALESCE(excluded.distance_m, sport_workouts.distance_m)
            END,
            steps                     = COALESCE(excluded.steps, sport_workouts.steps),
            hr_avg                    = COALESCE(excluded.hr_avg, sport_workouts.hr_avg),
            hr_min                    = COALESCE(excluded.hr_min, sport_workouts.hr_min),
            hr_max                    = COALESCE(excluded.hr_max, sport_workouts.hr_max),
            pace_avg_sec_km           = COALESCE(excluded.pace_avg_sec_km, sport_workouts.pace_avg_sec_km),
            speed_max_kmh             = CASE
                WHEN excluded.has_gps = 1 AND excluded.gps_valid_sec > 0
                     AND excluded.gps_valid_sec * 100 >= (
                         CASE
                             WHEN excluded.has_gps = 0 THEN excluded.duration_sec
                             WHEN sport_workouts.has_gps = 0
                                  OR sport_workouts.xiaomi_type IS NOT NULL
                                  OR sport_workouts.calories IS NOT NULL
                                  OR sport_workouts.hr_avg IS NOT NULL
                                 THEN sport_workouts.duration_sec
                             ELSE MAX(sport_workouts.duration_sec, excluded.duration_sec)
                         END
                     ) * 85
                    THEN COALESCE(excluded.speed_max_kmh, sport_workouts.speed_max_kmh)
                WHEN excluded.has_gps = 1
                    THEN COALESCE(sport_workouts.speed_max_kmh, excluded.speed_max_kmh)
                WHEN sport_workouts.has_gps = 1 AND COALESCE(sport_workouts.gps_valid_sec, 0) > 0
                     AND COALESCE(sport_workouts.gps_valid_sec, 0) * 100 >= (
                         CASE
                             WHEN excluded.has_gps = 0 THEN excluded.duration_sec
                             WHEN sport_workouts.has_gps = 0
                                  OR sport_workouts.xiaomi_type IS NOT NULL
                                  OR sport_workouts.calories IS NOT NULL
                                  OR sport_workouts.hr_avg IS NOT NULL
                                 THEN sport_workouts.duration_sec
                             ELSE MAX(sport_workouts.duration_sec, excluded.duration_sec)
                         END
                     ) * 85
                    THEN COALESCE(sport_workouts.speed_max_kmh, excluded.speed_max_kmh)
                ELSE COALESCE(excluded.speed_max_kmh, sport_workouts.speed_max_kmh)
            END,
            training_effect_aerobic   = COALESCE(excluded.training_effect_aerobic, sport_workouts.training_effect_aerobic),
            training_effect_anaerobic = COALESCE(excluded.training_effect_anaerobic, sport_workouts.training_effect_anaerobic),
            workout_load              = COALESCE(excluded.workout_load, sport_workouts.workout_load),
            recovery_hours            = COALESCE(excluded.recovery_hours, sport_workouts.recovery_hours),
            vo2max                    = COALESCE(excluded.vo2max, sport_workouts.vo2max),
            hr_zones_json             = COALESCE(excluded.hr_zones_json, sport_workouts.hr_zones_json),
            has_gps                   = MAX(sport_workouts.has_gps, excluded.has_gps),
            gps_valid_sec             = CASE
                WHEN excluded.has_gps = 1 AND excluded.gps_valid_sec >= COALESCE(sport_workouts.gps_valid_sec, 0)
                    THEN excluded.gps_valid_sec
                WHEN excluded.has_gps = 1 AND sport_workouts.source = excluded.source
                    THEN excluded.gps_valid_sec
                ELSE COALESCE(sport_workouts.gps_valid_sec, 0)
            END,
            gpx_path                  = COALESCE(excluded.gpx_path, sport_workouts.gpx_path),
            source                    = excluded.source,
            updated_at                = excluded.updated_at
        """
        with self._connect() as conn:
            # Execute row-by-row inside one transaction so same-batch ±10s Summary+GPS pairs snap cleanly too
            for item in batch:
                dev_id, st_ms, f_sub = item[0], item[1], item[4]
                exact = conn.execute(
                    "SELECT 1 FROM sport_workouts WHERE device_id = ? AND start_ts_ms = ? LIMIT 1",
                    (dev_id, st_ms),
                ).fetchone()
                if exact is None and f_sub > 0:
                    near = conn.execute(
                        """
                        SELECT start_ts_ms FROM sport_workouts
                        WHERE device_id = ? AND file_subtype = ? AND start_ts_ms BETWEEN ? AND ?
                        ORDER BY ABS(start_ts_ms - ?) ASC LIMIT 1
                        """,
                        (dev_id, f_sub, st_ms - 10_000, st_ms + 10_000, st_ms),
                    ).fetchone()
                    if near is not None:
                        canon_ms = int(near["start_ts_ms"])
                        item = (item[0], canon_ms, max(item[2], canon_ms + 1000)) + item[3:]
                conn.execute(sql, item)
        return len(batch)

    def list_sport_workouts(
        self,
        device_id: str,
        *,
        since_ms: int = 0,
        limit: int = 100,
        exclude_archive: bool = False,
    ) -> list[dict[str, Any]]:
        arch_clause = " AND source NOT LIKE 'archive_%'" if exclude_archive else ""
        with self._connect() as conn:
            # Take newest `limit` workouts when capped, then return in ascending chronological order
            rows = conn.execute(
                f"""
                SELECT * FROM (
                    SELECT *
                    FROM sport_workouts
                    WHERE device_id = ? AND end_ts_ms > ?{arch_clause}
                    ORDER BY start_ts_ms DESC
                    LIMIT ?
                )
                ORDER BY start_ts_ms ASC
                """,
                (device_id, int(since_ms), int(limit)),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_workout_exercise_type(
        self,
        device_id: str,
        workout_start_ms: int,
        *,
        tolerance_ms: int = 10_000,
    ) -> str | None:
        target = int(workout_start_ms)
        with self._connect() as conn:
            # Only return authoritative Summary-backed exercise_type (`xiaomi_type IS NOT NULL`)
            # so a prior GPS-only default guess ("walking") can never mask a companion 01_v9 soccer Summary!
            row = conn.execute(
                """
                SELECT exercise_type FROM sport_workouts
                WHERE device_id = ? AND start_ts_ms BETWEEN ? AND ?
                  AND xiaomi_type IS NOT NULL
                  AND exercise_type IS NOT NULL
                ORDER BY ABS(start_ts_ms - ?) ASC
                LIMIT 1
                """,
                (device_id, target - int(tolerance_ms), target + int(tolerance_ms), target),
            ).fetchone()
            return str(row["exercise_type"]) if row is not None else None

    def upsert_sport_workout_samples(self, rows: Iterable[SportWorkoutSampleRow]) -> int:
        now = utc_now_iso()
        batch = [
            (
                r.device_id,
                int(r.workout_start_ms),
                int(r.ts_sec),
                max(0, int(r.segment_idx)),
                int(r.steps) if r.steps is not None and 0 <= int(r.steps) <= 15 else None,
                int(r.heart_rate) if r.heart_rate is not None and 25 <= int(r.heart_rate) <= 240 else None,
                int(r.dist_dm) if r.dist_dm is not None and 0 <= int(r.dist_dm) <= 5000 else None,
                int(r.stride_cm) if r.stride_cm is not None and 15 <= int(r.stride_cm) <= 250 else None,
                int(r.cadence_spm) if r.cadence_spm is not None and 0 <= int(r.cadence_spm) <= 260 else None,
                int(r.pace_sec_km) if r.pace_sec_km is not None and 90 <= int(r.pace_sec_km) <= 3600 else None,
                float(r.lat) if r.lat is not None else None,
                float(r.lon) if r.lon is not None else None,
                float(r.alt_m) if r.alt_m is not None else None,
                float(r.acc_m) if r.acc_m is not None else None,
                float(r.speed_mps) if r.speed_mps is not None else None,
                1 if r.is_stationary else 0,
                str(r.source or "band_sport"),
                now,
            )
            for r in rows
            if int(r.workout_start_ms) > 0 and int(r.ts_sec) > 0
        ]
        if not batch:
            return 0
        sql = """
        INSERT INTO sport_workout_samples (
            device_id, workout_start_ms, ts_sec, segment_idx, steps, heart_rate, dist_dm, stride_cm,
            cadence_spm, pace_sec_km,
            lat, lon, alt_m, acc_m, speed_mps, is_stationary, source, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(device_id, workout_start_ms, ts_sec) DO UPDATE SET
            segment_idx   = CASE WHEN excluded.steps IS NOT NULL THEN excluded.segment_idx ELSE sport_workout_samples.segment_idx END,
            steps         = COALESCE(excluded.steps, sport_workout_samples.steps),
            heart_rate    = COALESCE(excluded.heart_rate, sport_workout_samples.heart_rate),
            dist_dm       = COALESCE(excluded.dist_dm, sport_workout_samples.dist_dm),
            stride_cm     = COALESCE(excluded.stride_cm, sport_workout_samples.stride_cm),
            cadence_spm   = COALESCE(excluded.cadence_spm, sport_workout_samples.cadence_spm),
            pace_sec_km   = COALESCE(excluded.pace_sec_km, sport_workout_samples.pace_sec_km),
            lat           = COALESCE(excluded.lat, sport_workout_samples.lat),
            lon           = COALESCE(excluded.lon, sport_workout_samples.lon),
            alt_m         = COALESCE(excluded.alt_m, sport_workout_samples.alt_m),
            acc_m         = COALESCE(excluded.acc_m, sport_workout_samples.acc_m),
            speed_mps     = COALESCE(excluded.speed_mps, sport_workout_samples.speed_mps),
            is_stationary = CASE WHEN excluded.lat IS NOT NULL THEN excluded.is_stationary ELSE sport_workout_samples.is_stationary END,
            source        = CASE
                WHEN excluded.source = 'garmin_935_fit'
                     AND sport_workout_samples.source IS NOT NULL
                     AND sport_workout_samples.source != 'garmin_935_fit'
                    THEN 'merged_garmin935_miband11'
                ELSE excluded.source
            END,
            updated_at    = excluded.updated_at
        """
        with self._connect() as conn:
            conn.executemany(sql, batch)
        return len(batch)

    def list_sport_workout_samples(
        self,
        device_id: str,
        workout_start_ms: int,
        *,
        limit: int = 20_000,
        tolerance_ms: int = 10_000,
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            target = int(workout_start_ms)
            rows = conn.execute(
                """
                SELECT *
                FROM sport_workout_samples
                WHERE device_id = ? AND workout_start_ms BETWEEN ? AND ?
                ORDER BY ts_sec ASC
                LIMIT ?
                """,
                (device_id, target - int(tolerance_ms), target + int(tolerance_ms), int(limit)),
            ).fetchall()
            return [dict(r) for r in rows]

    def _resolve_workout_start_ms(
        self,
        conn: sqlite3.Connection,
        device_id: str,
        workout_start_ms: int,
        tolerance_ms: int = 10_000,
        *,
        required_col: str | None = None,
    ) -> int:
        _VALID_COLS = {"steps", "cadence_spm", "heart_rate", "stride_cm"}
        col_clause = f" AND {required_col} IS NOT NULL" if required_col in _VALID_COLS else ""
        target = int(workout_start_ms)
        exact = conn.execute(
            f"SELECT 1 FROM sport_workout_samples WHERE device_id = ? AND workout_start_ms = ?{col_clause} LIMIT 1",
            (device_id, target),
        ).fetchone()
        if exact is not None or tolerance_ms <= 0:
            return target
        near = conn.execute(
            f"""
            SELECT workout_start_ms
            FROM sport_workout_samples
            WHERE device_id = ? AND workout_start_ms BETWEEN ? AND ?{col_clause}
            GROUP BY workout_start_ms
            ORDER BY ABS(workout_start_ms - ?) ASC
            LIMIT 1
            """,
            (device_id, target - int(tolerance_ms), target + int(tolerance_ms), target),
        ).fetchone()
        return int(near["workout_start_ms"]) if near is not None else target

    def get_workout_steps_by_sec(
        self,
        device_id: str,
        workout_start_ms: int,
        *,
        tolerance_ms: int = 10_000,
    ) -> dict[int, int]:
        with self._connect() as conn:
            key_ms = self._resolve_workout_start_ms(conn, device_id, workout_start_ms, tolerance_ms, required_col="steps")
            rows = conn.execute(
                """
                SELECT ts_sec, steps
                FROM sport_workout_samples
                WHERE device_id = ? AND workout_start_ms = ? AND steps IS NOT NULL
                ORDER BY ts_sec ASC
                """,
                (device_id, key_ms),
            ).fetchall()
            return {int(r["ts_sec"]): int(r["steps"]) for r in rows}

    def get_workout_cadence_by_sec(
        self,
        device_id: str,
        workout_start_ms: int,
        *,
        tolerance_ms: int = 10_000,
    ) -> dict[int, int]:
        with self._connect() as conn:
            key_ms = self._resolve_workout_start_ms(conn, device_id, workout_start_ms, tolerance_ms, required_col="cadence_spm")
            rows = conn.execute(
                """
                SELECT ts_sec, cadence_spm
                FROM sport_workout_samples
                WHERE device_id = ? AND workout_start_ms = ? AND cadence_spm IS NOT NULL
                ORDER BY ts_sec ASC
                """,
                (device_id, key_ms),
            ).fetchall()
            return {int(r["ts_sec"]): int(r["cadence_spm"]) for r in rows}

    def get_workout_hr_by_sec(
        self,
        device_id: str,
        workout_start_ms: int,
        *,
        tolerance_ms: int = 10_000,
    ) -> dict[int, int]:
        with self._connect() as conn:
            key_ms = self._resolve_workout_start_ms(conn, device_id, workout_start_ms, tolerance_ms, required_col="heart_rate")
            rows = conn.execute(
                """
                SELECT ts_sec, heart_rate
                FROM sport_workout_samples
                WHERE device_id = ? AND workout_start_ms = ? AND heart_rate IS NOT NULL
                ORDER BY ts_sec ASC
                """,
                (device_id, key_ms),
            ).fetchall()
            return {int(r["ts_sec"]): int(r["heart_rate"]) for r in rows}

    def get_workout_stride_by_sec(
        self,
        device_id: str,
        workout_start_ms: int,
        *,
        tolerance_ms: int = 10_000,
    ) -> dict[int, int]:
        with self._connect() as conn:
            key_ms = self._resolve_workout_start_ms(conn, device_id, workout_start_ms, tolerance_ms, required_col="stride_cm")
            rows = conn.execute(
                """
                SELECT ts_sec, stride_cm
                FROM sport_workout_samples
                WHERE device_id = ? AND workout_start_ms = ? AND stride_cm IS NOT NULL
                ORDER BY ts_sec ASC
                """,
                (device_id, key_ms),
            ).fetchall()
            return {int(r["ts_sec"]): int(r["stride_cm"]) for r in rows}

    def list_hrv_samples(
        self,
        device_id: str,
        *,
        since_ms: int = 0,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT ts_ms, local_date, hrv_ms, metric, source
                FROM hrv_samples
                WHERE device_id = ? AND ts_ms > ?
                ORDER BY ts_ms ASC
                LIMIT ?
                """,
                (device_id, int(since_ms), int(limit)),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_day_sleep_hrv_avg(self, device_id: str, day_date: str) -> int | None:
        """Return authoritative Sleep HRV (RMSSD, ms) for `day_date` (prefers main sleep header avg)."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT hrv_avg
                FROM sleep_sessions
                WHERE device_id = ? AND wake_date = ? AND hrv_avg IS NOT NULL AND hrv_avg BETWEEN 1 AND 250
                ORDER BY COALESCE(total_min, 0) DESC, wakeup_ts_ms DESC
                LIMIT 1
                """,
                (device_id, day_date),
            ).fetchone()
            if row and row["hrv_avg"] is not None:
                return int(row["hrv_avg"])
            srow = conn.execute(
                """
                SELECT ROUND(AVG(hrv_ms)) AS avg_ms, COUNT(*) AS cnt
                FROM hrv_samples
                WHERE device_id = ? AND local_date = ? AND hrv_ms BETWEEN 1 AND 250
                """,
                (device_id, day_date),
            ).fetchone()
            if srow and int(srow["cnt"] or 0) >= 3 and srow["avg_ms"] is not None:
                return int(round(float(srow["avg_ms"])))
        return None

    def get_day_sleep_hrv_min(self, device_id: str, day_date: str) -> int | None:
        """Return lowest per-session Sleep HRV (RMSSD, ms) on `day_date` so multi-episode evening dips remain visible."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT MIN(hrv_avg) AS min_hrv
                FROM sleep_sessions
                WHERE device_id = ? AND wake_date = ?
                  AND (is_awake = 0 OR COALESCE(total_min, 0) > 0)
                  AND hrv_avg IS NOT NULL AND hrv_avg BETWEEN 1 AND 250
                """,
                (device_id, day_date),
            ).fetchone()
            if row and row["min_hrv"] is not None:
                return int(row["min_hrv"])
        return self.get_day_sleep_hrv_avg(device_id, day_date)

    def list_mindfulness_sessions(
        self,
        device_id: str,
        *,
        since_ms: int = 0,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT start_ts_ms, end_ts_ms, session_type, duration_sec, hr_before, hr_after, source
                FROM mindfulness_sessions
                WHERE device_id = ? AND end_ts_ms > ?
                ORDER BY start_ts_ms ASC
                LIMIT ?
                """,
                (device_id, int(since_ms), int(limit)),
            ).fetchall()
            return [dict(r) for r in rows]

    def list_manual_samples(
        self,
        device_id: str,
        *,
        since_ms: int = 0,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT ts_ms, sample_type, value, source
                FROM manual_samples
                WHERE device_id = ? AND ts_ms > ?
                ORDER BY ts_ms ASC
                LIMIT ?
                """,
                (device_id, int(since_ms), int(limit)),
            ).fetchall()
            return [dict(r) for r in rows]

    def record_ingest_run(
        self,
        source: str,
        origin_ref: str | None,
        file_sha256: str | None,
        counts: dict[str, int],
        status: str = "ok",
        error_message: str | None = None,
    ) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO ingest_runs (received_at, source, origin_ref, file_sha256, counts_json, status, error_message)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    utc_now_iso(),
                    source,
                    origin_ref,
                    file_sha256,
                    json.dumps(counts, ensure_ascii=False),
                    status,
                    error_message,
                ),
            )
            return int(cur.lastrowid)

    def has_pushed_payload(self, target: str, day_date: str, payload_hash: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM webhook_pushes
                WHERE target = ? AND day_date = ? AND payload_hash = ?
                  AND http_status BETWEEN 200 AND 299
                LIMIT 1
                """,
                (target, day_date, payload_hash),
            ).fetchone()
            return row is not None

    def record_webhook_push(
        self,
        target: str,
        day_date: str,
        source_event_id: str,
        payload_hash: str,
        http_status: int | None,
        response_obj: Any,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO webhook_pushes (
                    target, day_date, source_event_id, payload_hash, pushed_at, http_status, response_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    target,
                    day_date,
                    source_event_id,
                    payload_hash,
                    utc_now_iso(),
                    http_status,
                    json.dumps(response_obj, ensure_ascii=False),
                ),
            )

    def list_all_dates(
        self,
        device_id: str | None = None,
        since: str | None = None,
        *,
        exclude_archive: bool = False,
    ) -> list[str]:
        def sub(table: str, col: str) -> tuple[str, list[Any]]:
            wheres: list[str] = []
            ps: list[Any] = []
            if device_id:
                wheres.append("device_id = ?")
                ps.append(device_id)
            if exclude_archive:
                wheres.append("source NOT LIKE 'archive_%'")
            w_sql = (" WHERE " + " AND ".join(wheres)) if wheres else ""
            return f"SELECT DISTINCT {col} AS d FROM {table}{w_sql}", ps

        s1, p1 = sub("sleep_sessions", "wake_date")
        s2, p2 = sub("daily_summaries", "day_date")
        s3, p3 = sub("activity_minutes", "local_date")
        union_params: list[Any] = [*p1, *p2, *p3]
        sql = f"""
        SELECT DISTINCT d FROM (
            {s1}
            UNION
            {s2}
            UNION
            {s3}
        )
        """
        if since:
            sql += " WHERE d >= ?"
            union_params.append(since)
        sql += " ORDER BY d ASC"
        with self._connect() as conn:
            return [row["d"] for row in conn.execute(sql, union_params).fetchall()]

    def upsert_body_metrics(self, rows: Iterable[BodyMetricRow]) -> int:
        now = utc_now_iso()
        batch = [
            (r.device_id, r.day_date, r.metric, float(r.value), r.unit, r.source, r.recorded_at, now)
            for r in rows
        ]
        if not batch:
            return 0
        sql = """
        INSERT INTO body_metrics (
            device_id, day_date, metric, value, unit, source, recorded_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(device_id, day_date, metric) DO UPDATE SET
            value       = CASE
                              WHEN body_metrics.source NOT LIKE 'archive_%' AND excluded.source LIKE 'archive_%'
                              THEN body_metrics.value ELSE excluded.value
                          END,
            unit        = CASE
                              WHEN body_metrics.source NOT LIKE 'archive_%' AND excluded.source LIKE 'archive_%'
                              THEN body_metrics.unit ELSE COALESCE(NULLIF(excluded.unit, ''), body_metrics.unit)
                          END,
            source      = CASE
                              WHEN body_metrics.source NOT LIKE 'archive_%' AND excluded.source LIKE 'archive_%'
                              THEN body_metrics.source ELSE excluded.source
                          END,
            recorded_at = COALESCE(excluded.recorded_at, body_metrics.recorded_at),
            updated_at  = excluded.updated_at
        """
        with self._connect() as conn:
            conn.executemany(sql, batch)
        return len(batch)

    def list_body_metrics(
        self,
        device_id: str,
        *,
        metric: str | None = None,
        since: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        wheres = ["device_id = ?"]
        params: list[Any] = [device_id]
        if metric:
            wheres.append("metric = ?")
            params.append(metric)
        if since:
            wheres.append("day_date >= ?")
            params.append(since)
        params.append(max(1, int(limit)))
        sql = f"""
        SELECT * FROM body_metrics
        WHERE {' AND '.join(wheres)}
        ORDER BY day_date DESC, metric ASC
        LIMIT ?
        """
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def find_overlapping_workout(
        self,
        device_id: str,
        start_ts_ms: int,
        end_ts_ms: int,
        *,
        tolerance_ms: int = 600_000,
    ) -> dict[str, Any] | None:
        """Return an existing workout in `sport_workouts` overlapping `[start_ts_ms, end_ts_ms]` within tolerance."""
        sql = """
        SELECT * FROM sport_workouts
        WHERE device_id = ?
          AND start_ts_ms <= ?
          AND end_ts_ms >= ?
        ORDER BY ABS(start_ts_ms - ?) ASC
        LIMIT 1
        """
        with self._connect() as conn:
            row = conn.execute(
                sql,
                (device_id, int(end_ts_ms) + int(tolerance_ms), int(start_ts_ms) - int(tolerance_ms), int(start_ts_ms)),
            ).fetchone()
            return dict(row) if row is not None else None

    def record_vault_merge_audit(
        self,
        run_tag: str,
        sources: dict[str, Any],
        summary: dict[str, Any],
    ) -> int:
        now = utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO vault_merge_audit (merged_at, run_tag, sources_json, summary_json) VALUES (?, ?, ?, ?)",
                (now, str(run_tag), json.dumps(sources, ensure_ascii=False), json.dumps(summary, ensure_ascii=False)),
            )
            return int(cur.lastrowid or 0)

    def list_vault_merge_audits(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM vault_merge_audit ORDER BY id DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["sources"] = json.loads(d.pop("sources_json") or "{}")
                d["summary"] = json.loads(d.pop("summary_json") or "{}")
                out.append(d)
            return out

    def query_sleep_sessions(
        self, since: str | None = None, limit: int = 60, device_id: str | None = None
    ) -> list[dict[str, Any]]:
        where = []
        params: list[Any] = []
        if device_id:
            where.append("device_id = ?")
            params.append(device_id)
        if since:
            where.append("wake_date >= ?")
            params.append(since)
        sql = "SELECT * FROM sleep_sessions"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY start_ts_ms DESC LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def query_sleep_stages(
        self, start_ts_ms: int, end_ts_ms: int, device_id: str | None = None
    ) -> list[dict[str, Any]]:
        where = ["ts_ms >= ?", "ts_ms <= ?"]
        params: list[Any] = [start_ts_ms, end_ts_ms]
        if device_id:
            where.append("device_id = ?")
            params.append(device_id)
        sql = (
            "SELECT device_id, ts_ms, stage_code, stage_name, source FROM sleep_stages "
            "WHERE " + " AND ".join(where) + " ORDER BY ts_ms ASC"
        )
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def query_day_raw(self, day_date: str, device_id: str | None = None) -> dict[str, Any]:
        with self._connect() as conn:
            if device_id:
                sleeps = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM sleep_sessions WHERE device_id = ? AND wake_date = ? ORDER BY start_ts_ms ASC",
                        (device_id, day_date),
                    ).fetchall()
                ]
                summary_row = conn.execute(
                    "SELECT * FROM daily_summaries WHERE device_id = ? AND day_date = ?",
                    (device_id, day_date),
                ).fetchone()
                act_agg = conn.execute(
                    """
                    SELECT
                        COUNT(*) AS sample_count,
                        SUM(COALESCE(steps, 0)) AS steps_sum,
                        SUM(COALESCE(active_calories, 0)) AS active_kcal_sum,
                        ROUND(AVG(CASE WHEN heart_rate BETWEEN 30 AND 230 THEN heart_rate END), 1) AS hr_avg,
                        MIN(CASE WHEN heart_rate BETWEEN 30 AND 230 THEN heart_rate END) AS hr_min,
                        MAX(CASE WHEN heart_rate BETWEEN 30 AND 230 THEN heart_rate END) AS hr_max,
                        ROUND(AVG(spo2), 1) AS spo2_avg,
                        MIN(spo2) AS spo2_min,
                        ROUND(AVG(stress), 1) AS stress_avg,
                        MAX(ts_ms) AS last_ts_ms
                    FROM activity_minutes
                    WHERE device_id = ? AND local_date = ?
                    """,
                    (device_id, day_date),
                ).fetchone()
                hr_vals = [
                    int(r[0])
                    for r in conn.execute(
                        """
                        SELECT heart_rate FROM activity_minutes
                        WHERE device_id = ? AND local_date = ? AND heart_rate BETWEEN 35 AND 220
                        ORDER BY heart_rate ASC
                        """,
                        (device_id, day_date),
                    ).fetchall()
                ]
            else:
                sleeps = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM sleep_sessions WHERE wake_date = ? ORDER BY start_ts_ms ASC",
                        (day_date,),
                    ).fetchall()
                ]
                summary_row = conn.execute(
                    "SELECT * FROM daily_summaries WHERE day_date = ? ORDER BY updated_at DESC LIMIT 1",
                    (day_date,),
                ).fetchone()
                act_agg = conn.execute(
                    """
                    SELECT
                        COUNT(*) AS sample_count,
                        SUM(COALESCE(steps, 0)) AS steps_sum,
                        SUM(COALESCE(active_calories, 0)) AS active_kcal_sum,
                        ROUND(AVG(CASE WHEN heart_rate BETWEEN 30 AND 230 THEN heart_rate END), 1) AS hr_avg,
                        MIN(CASE WHEN heart_rate BETWEEN 30 AND 230 THEN heart_rate END) AS hr_min,
                        MAX(CASE WHEN heart_rate BETWEEN 30 AND 230 THEN heart_rate END) AS hr_max,
                        ROUND(AVG(spo2), 1) AS spo2_avg,
                        MIN(spo2) AS spo2_min,
                        ROUND(AVG(stress), 1) AS stress_avg,
                        MAX(ts_ms) AS last_ts_ms
                    FROM activity_minutes
                    WHERE local_date = ?
                    """,
                    (day_date,),
                ).fetchone()
                hr_vals = [
                    int(r[0])
                    for r in conn.execute(
                        """
                        SELECT heart_rate FROM activity_minutes
                        WHERE local_date = ? AND heart_rate BETWEEN 35 AND 220
                        ORDER BY heart_rate ASC
                        """,
                        (day_date,),
                    ).fetchall()
                ]

        act_dict = dict(act_agg) if act_agg else None
        if act_dict is not None:
            act_dict["hr_sample_count"] = len(hr_vals)
            act_dict["hr_floor_35"] = hr_vals[0] if hr_vals else None
            act_dict["hr_p05"] = hr_vals[int(len(hr_vals) * 0.05)] if len(hr_vals) >= 60 else None

        return {
            "day_date": day_date,
            "sleep_sessions": sleeps,
            "daily_summary": dict(summary_row) if summary_row else None,
            "activity_aggregate": act_dict,
        }

    def stats(self) -> dict[str, Any]:
        with self._connect() as conn:
            counts = {}
            for tbl in (
                "sleep_sessions",
                "sleep_stages",
                "activity_minutes",
                "daily_summaries",
                "manual_samples",
                "hrv_samples",
                "mindfulness_sessions",
                "ingest_runs",
                "webhook_pushes",
            ):
                counts[tbl] = int(conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])
            last_run = conn.execute(
                "SELECT received_at, source, origin_ref, status, counts_json FROM ingest_runs ORDER BY id DESC LIMIT 1"
            ).fetchone()
            return {
                "counts": counts,
                "last_ingest": dict(last_run) if last_run else None,
            }

    def list_merged_sleep_episodes(
        self,
        device_id: str | None = None,
        *,
        limit_rows: int = 80,
        merge_gap_min: int = 90,
    ) -> list[dict[str, Any]]:
        """Return recent completed sleep episodes merged across brief awakenings.

        Note: Mi Band 11 v6 SleepSummary sets `is_awake=1` on completed wakes with real
        `total_min > 0`, so we only skip awake-only placeholders (`is_awake=1 AND total_min<=0`).
        """
        with self._connect() as conn:
            if device_id:
                rows = conn.execute(
                    """
                    SELECT start_ts_ms, wakeup_ts_ms, into_bed_ts_ms, total_min,
                           deep_min, light_min, rem_min, awake_min,
                           hrv_avg, hrv_min, hrv_max, wake_date,
                           client_record_id, source
                    FROM sleep_sessions
                    WHERE device_id = ?
                      AND (is_awake = 0 OR COALESCE(total_min, 0) > 0)
                      AND wakeup_ts_ms IS NOT NULL
                    ORDER BY wakeup_ts_ms DESC
                    LIMIT ?
                    """,
                    (device_id, int(limit_rows)),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT start_ts_ms, wakeup_ts_ms, into_bed_ts_ms, total_min,
                           deep_min, light_min, rem_min, awake_min,
                           hrv_avg, hrv_min, hrv_max, wake_date,
                           client_record_id, source
                    FROM sleep_sessions
                    WHERE (is_awake = 0 OR COALESCE(total_min, 0) > 0)
                      AND wakeup_ts_ms IS NOT NULL
                    ORDER BY wakeup_ts_ms DESC
                    LIMIT ?
                    """,
                    (int(limit_rows),),
                ).fetchall()

        if not rows:
            return []

        ordered = sorted((dict(r) for r in rows), key=lambda r: int(r["start_ts_ms"]))
        gap_ms = int(merge_gap_min) * 60_000
        merged: list[dict[str, Any]] = []
        for r in ordered:
            st = int(r["start_ts_ms"])
            wk = int(r["wakeup_ts_ms"])
            tm = int(r["total_min"] or 0)
            if tm <= 0 and wk > st:
                tm = max(0, (wk - st) // 60_000)
            if tm <= 0:
                continue
            dm = int(r.get("deep_min") or 0)
            lm = int(r.get("light_min") or 0)
            rm = int(r.get("rem_min") or 0)
            am = int(r.get("awake_min") or 0)
            h_avg = r.get("hrv_avg")
            h_min = r.get("hrv_min")
            h_max = r.get("hrv_max")
            if merged and st <= merged[-1]["wakeup_ts_ms"] + gap_ms:
                prev = merged[-1]
                # Deduplicate overlapping summary/stage rows instead of double-counting minutes
                if st < prev["wakeup_ts_ms"] and wk <= prev["wakeup_ts_ms"] + 5 * 60_000:
                    prev["wakeup_ts_ms"] = max(prev["wakeup_ts_ms"], wk)
                    prev["total_min"] = max(prev["total_min"], tm)
                    prev["deep_min"] = max(prev["deep_min"], dm)
                    prev["light_min"] = max(prev["light_min"], lm)
                    prev["rem_min"] = max(prev["rem_min"], rm)
                    prev["awake_min"] = max(prev["awake_min"], am)
                else:
                    prev["wakeup_ts_ms"] = max(prev["wakeup_ts_ms"], wk)
                    prev["total_min"] += tm
                    prev["deep_min"] += dm
                    prev["light_min"] += lm
                    prev["rem_min"] += rm
                    prev["awake_min"] += am
                if prev.get("hrv_avg") is None and h_avg is not None:
                    prev["hrv_avg"] = int(h_avg)
                if h_min is not None:
                    prev["hrv_min"] = min(prev["hrv_min"], int(h_min)) if prev.get("hrv_min") is not None else int(h_min)
                if h_max is not None:
                    prev["hrv_max"] = max(prev["hrv_max"], int(h_max)) if prev.get("hrv_max") is not None else int(h_max)
                if not prev.get("client_record_id") and r.get("client_record_id"):
                    prev["client_record_id"] = str(r["client_record_id"])
                if r.get("source") == "manual_calibrated":
                    prev["source"] = "manual_calibrated"
                prev["wake_date"] = r.get("wake_date") or prev["wake_date"]
            else:
                merged.append(
                    {
                        "start_ts_ms": st,
                        "wakeup_ts_ms": wk,
                        "into_bed_ts_ms": int(r["into_bed_ts_ms"]) if r.get("into_bed_ts_ms") is not None else st,
                        "total_min": tm,
                        "deep_min": dm,
                        "light_min": lm,
                        "rem_min": rm,
                        "awake_min": am,
                        "hrv_avg": int(h_avg) if h_avg is not None else None,
                        "hrv_min": int(h_min) if h_min is not None else None,
                        "hrv_max": int(h_max) if h_max is not None else None,
                        "wake_date": r.get("wake_date") or "",
                        "client_record_id": str(r["client_record_id"]) if r.get("client_record_id") else None,
                        "source": str(r.get("source") or ""),
                    }
                )
        return merged

    def get_latest_long_sleep(
        self,
        device_id: str | None = None,
        *,
        min_total_min: int = 180,
        merge_gap_min: int = 90,
    ) -> dict[str, Any] | None:
        """Return the latest completed main/long sleep (merging fragments within merge_gap_min)."""
        merged = self.list_merged_sleep_episodes(
            device_id=device_id, limit_rows=24, merge_gap_min=merge_gap_min
        )
        for ep in reversed(merged):
            if int(ep["total_min"]) >= int(min_total_min):
                return ep
        return None

    def classify_band_activity_state(
        self,
        device_id: str,
        *,
        now_ms: int | None = None,
        window_min: int = 30,
        max_stale_min: int = 90,
        min_samples: int = 3,
    ) -> dict[str, Any]:
        """Classify current wrist state into SLEEP / OFF_WRIST / AWAKE_SEDENTARY / ACTIVE / UNKNOWN.

        Uses Mi Band 11 hardware DailyDetails v4 signals (`is_worn`, `raw_kind`, `raw_intensity`)
        fused with minute-level `heart_rate`, `active_calories`, and `steps`.
        """
        cur_ms = int(datetime.now(timezone.utc).timestamp() * 1000) if now_ms is None else int(now_ms)
        stale_cutoff = cur_ms - int(max_stale_min) * 60_000
        lookback_cutoff = cur_ms - 180 * 60_000
        win_cutoff = cur_ms - int(window_min) * 60_000

        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT ts_ms, steps, heart_rate, active_calories, raw_intensity, raw_kind, is_worn
                FROM activity_minutes
                WHERE device_id = ? AND ts_ms >= ? AND ts_ms <= ?
                ORDER BY ts_ms ASC
                """,
                (device_id, lookback_cutoff, cur_ms + 300_000),
            ).fetchall()
            rhr_rows = conn.execute(
                """
                SELECT hr_resting FROM daily_summaries
                WHERE device_id = ? AND hr_resting IS NOT NULL AND hr_resting > 35
                ORDER BY day_date DESC LIMIT 7
                """,
                (device_id,),
            ).fetchall()
            recent_sleep_row = conn.execute(
                """
                SELECT start_ts_ms, wakeup_ts_ms, total_min
                FROM sleep_sessions
                WHERE device_id = ?
                  AND (is_awake = 0 OR COALESCE(total_min, 0) > 0)
                  AND wakeup_ts_ms IS NOT NULL
                  AND wakeup_ts_ms <= ?
                  AND wakeup_ts_ms >= ?
                ORDER BY wakeup_ts_ms DESC
                LIMIT 1
                """,
                (device_id, cur_ms + 300_000, cur_ms - 12 * 3600_000),
            ).fetchone()
            covering_sleep_row = conn.execute(
                """
                SELECT start_ts_ms, wakeup_ts_ms
                FROM sleep_sessions
                WHERE device_id = ?
                  AND start_ts_ms <= ?
                  AND (wakeup_ts_ms IS NULL OR wakeup_ts_ms >= ?)
                ORDER BY start_ts_ms DESC
                LIMIT 1
                """,
                (device_id, cur_ms, cur_ms - 5 * 60_000),
            ).fetchone()

        rhr_vals = [int(r["hr_resting"]) for r in rhr_rows if r["hr_resting"] is not None]
        rhr = int(round(statistics.median(rhr_vals))) if rhr_vals else 66
        # Resting HR is the daily floor; real Band 11 light/REM sleep HR averages ~rhr+4..+14 bpm
        # (61..72 bpm when rhr=58) while awake desk sitting averages ~77..95 bpm.
        sleep_hr_thresh = min(max(rhr + 7, 66), 72)
        sleep_hr_cap = min(max(rhr + 14, 73), 77)

        def _classify_slice(grp: list[sqlite3.Row], *, require_tail_active: bool = False) -> tuple[str, dict[str, Any]]:
            n = len(grp)
            steps_sum = sum(int(r["steps"] or 0) for r in grp)
            kcal_sum = sum(int(r["active_calories"] or 0) for r in grp)
            hrs = [int(r["heart_rate"]) for r in grp if r["heart_rate"] and int(r["heart_rate"]) > 0]
            hr_cov = len(hrs) / n if n else 0.0
            hr_mean = (sum(hrs) / len(hrs)) if hrs else 0.0
            worn_vals = [int(r["is_worn"]) for r in grp if r["is_worn"] is not None]
            worn_ratio = (sum(worn_vals) / len(worn_vals)) if worn_vals else None
            kinds = [int(r["raw_kind"]) for r in grp if r["raw_kind"] is not None]
            sleep_kind_ratio = (sum(1 for k in kinds if k == 7) / len(kinds)) if kinds else None
            awake_kind_ratio = (sum(1 for k in kinds if k == 1) / len(kinds)) if kinds else None
            active_kind_ratio = (sum(1 for k in kinds if k in (2, 3)) / len(kinds)) if kinds else None
            ints = [int(r["raw_intensity"]) for r in grp if r["raw_intensity"] is not None]
            motion_ratio = (sum(1 for v in ints if v >= 1) / len(ints)) if ints else None

            metrics = {
                "samples": n,
                "steps": steps_sum,
                "kcal": kcal_sum,
                "hr_mean": round(hr_mean, 1),
                "hr_cov": round(hr_cov, 2),
                "rhr_ref": sleep_hr_thresh,
                "worn_ratio": round(worn_ratio, 2) if worn_ratio is not None else None,
                "sleep_kind_ratio": round(sleep_kind_ratio, 2) if sleep_kind_ratio is not None else None,
                "awake_kind_ratio": round(awake_kind_ratio, 2) if awake_kind_ratio is not None else None,
                "motion_ratio": round(motion_ratio, 2) if motion_ratio is not None else None,
            }

            if steps_sum == 0 and hr_cov < 0.45:
                return "OFF_WRIST", metrics
            if require_tail_active and n > 0:
                # For the current live 30m window, a brief 25..119-step trip >10m ago must NOT
                # keep the user stuck in ACTIVE for 30 straight minutes after sitting back down.
                tail_cut = int(grp[-1]["ts_ms"]) - 10 * 60_000
                tail_grp = [r for r in grp if int(r["ts_ms"]) >= tail_cut]
                tail_steps = sum(int(r["steps"] or 0) for r in tail_grp)
                tail_kinds = [int(r["raw_kind"]) for r in tail_grp if r["raw_kind"] is not None]
                tail_active = (sum(1 for k in tail_kinds if k in (2, 3)) / len(tail_kinds)) if tail_kinds else 0.0
                if tail_steps >= 15 or tail_active >= 0.2 or steps_sum >= 120:
                    return "ACTIVE", metrics
            elif steps_sum >= 25 or (active_kind_ratio is not None and active_kind_ratio >= 0.2):
                return "ACTIVE", metrics

            # True Sleep signature (calibrated on Mi Band 11 v4 live sleep traces 2026-12-15/16):
            # During light/REM sleep Band 11 alternates raw_kind=7 (sleep/still) and raw_kind=1
            # with slp_kind >= 0.15 (vs ~0.00 during awake desk work), steps=0, and HR <= sleep_hr_cap
            # (even when tossing/turning causes brief motion_ratio 0.10..0.20).
            if (
                steps_sum == 0
                and kcal_sum <= 10
                and sleep_kind_ratio is not None
                and sleep_kind_ratio >= 0.15
                and (motion_ratio is None or motion_ratio <= 0.20)
                and (hr_mean == 0 or hr_mean <= sleep_hr_cap)
            ):
                return "SLEEP", metrics

            still_no_burn = (
                steps_sum == 0
                and kcal_sum <= 2
                and (motion_ratio is None or motion_ratio <= 0.10)
            )
            if still_no_burn and (hr_mean == 0 or hr_mean <= sleep_hr_thresh):
                if sleep_kind_ratio is None or sleep_kind_ratio >= 0.08 or hr_mean == 0 or hr_mean <= sleep_hr_thresh - 4:
                    return "SLEEP", metrics

            strong_awake = (
                kcal_sum >= 3
                or (motion_ratio is not None and motion_ratio >= 0.14)
                or (hr_mean > sleep_hr_thresh + 2)
            )
            if not strong_awake and kcal_sum <= 2 and (hr_mean == 0 or hr_mean <= sleep_hr_thresh):
                if sleep_kind_ratio is None or sleep_kind_ratio >= 0.10 or hr_mean <= sleep_hr_thresh - 4:
                    return "SLEEP", metrics
            return "AWAKE_SEDENTARY", metrics

        if not rows:
            return {"state": "UNKNOWN", "sedentary_minutes": 0, "samples": 0}
        latest_ts = int(rows[-1]["ts_ms"])
        if latest_ts < stale_cutoff:
            return {"state": "UNKNOWN", "sedentary_minutes": 0, "samples": 0, "stale_min": round((cur_ms - latest_ts) / 60_000, 1)}

        recent = [r for r in rows if int(r["ts_ms"]) >= win_cutoff]
        if len(recent) < int(min_samples):
            anchor_cut = latest_ts - int(window_min) * 60_000
            recent = [r for r in rows if int(r["ts_ms"]) >= anchor_cut]
        if len(recent) < int(min_samples):
            return {"state": "UNKNOWN", "sedentary_minutes": 0, "samples": len(recent)}

        state, metrics = _classify_slice(recent, require_tail_active=True)

        # Build 15-minute historical buckets once for both sleep-exit hysteresis and sedentary streak
        buckets: dict[int, list[sqlite3.Row]] = {}
        for r in rows:
            b = int(r["ts_ms"]) // (15 * 60_000)
            buckets.setdefault(b, []).append(r)

        last_sleep_end_ms = int(recent_sleep_row["wakeup_ts_ms"]) if recent_sleep_row else None
        sleep_hysteresis = False

        # Sleep-exit hysteresis: avoid breaking an active sleep window on a single brief toss/turn
        # or reminder blip when the last 90 minutes had clear sleep evidence and current biometrics
        # still show no real wake-up (steps < 10, low burn, resting HR, low wrist motion).
        if state == "AWAKE_SEDENTARY":
            hist_cut_ms = latest_ts - 90 * 60_000
            prior_sleep_evidence = covering_sleep_row is not None
            if not prior_sleep_evidence and last_sleep_end_ms is not None and (cur_ms - last_sleep_end_ms) <= 30 * 60_000:
                prior_sleep_evidence = True
            if not prior_sleep_evidence:
                recent_slp_ticks = 0
                for b, grp in buckets.items():
                    if (b + 1) * 15 * 60_000 < hist_cut_ms or len(grp) < 3:
                        continue
                    b_st, _ = _classify_slice(grp)
                    if b_st == "SLEEP":
                        prior_sleep_evidence = True
                        break
                    recent_slp_ticks += sum(1 for r in grp if r["raw_kind"] == 7)
                if recent_slp_ticks >= 5:
                    prior_sleep_evidence = True

            if prior_sleep_evidence:
                r_steps = int(metrics.get("steps") or 0)
                r_kcal = int(metrics.get("kcal") or 0)
                r_hr = float(metrics.get("hr_mean") or 0.0)
                r_mot = metrics.get("motion_ratio")
                still_not_awake = (
                    r_steps < 10
                    and r_kcal <= 6
                    and (r_hr == 0.0 or r_hr <= sleep_hr_cap)
                    and (r_mot is None or float(r_mot) < 0.22)
                )
                if still_not_awake:
                    state = "SLEEP"
                    sleep_hysteresis = True

        sedentary_minutes = 0
        if state == "AWAKE_SEDENTARY":
            for b in sorted(buckets.keys(), reverse=True):
                grp = buckets[b]
                if len(grp) < 3:
                    continue
                b_end_ms = int(grp[-1]["ts_ms"])
                if last_sleep_end_ms is not None and b_end_ms <= last_sleep_end_ms:
                    break
                b_steps = sum(int(r["steps"] or 0) for r in grp)
                b_state, _ = _classify_slice(grp)
                if b_steps >= 20 or b_state in ("ACTIVE", "SLEEP", "OFF_WRIST"):
                    if b_state not in ("SLEEP", "OFF_WRIST"):
                        step_ticks = [int(r["ts_ms"]) for r in grp if int(r["steps"] or 0) >= 10]
                        if step_ticks:
                            tail_min = max(0, int((b_end_ms - max(step_ticks)) // 60_000))
                            sedentary_minutes += tail_min
                    break
                sedentary_minutes += max(len(grp), 15) if len(grp) >= 10 else len(grp)

        sleep_signal = (
            state == "SLEEP"
            or sleep_hysteresis
            or covering_sleep_row is not None
            or (
                int(metrics.get("steps") or 0) == 0
                and int(metrics.get("kcal") or 0) <= 2
                and (
                    (metrics.get("sleep_kind_ratio") is not None and float(metrics["sleep_kind_ratio"]) >= 0.10)
                    or (
                        metrics.get("motion_ratio") is not None
                        and float(metrics["motion_ratio"]) < 0.08
                        and float(metrics.get("hr_mean") or 0.0) <= sleep_hr_cap
                    )
                )
            )
        )

        # Most recent minute showing unambiguous physical movement/standing (catches indoor stand-up
        # & stretching even when short bouts do not register continuous pedometer steps!)
        active_ticks_ms = [
            int(r["ts_ms"])
            for r in rows
            if (int(r["steps"] or 0) >= 15)
            or (r["raw_intensity"] is not None and int(r["raw_intensity"]) >= 2)
            or (r["raw_kind"] is not None and int(r["raw_kind"]) in (2, 3))
        ]
        last_active_ts = round(max(active_ticks_ms) / 1000.0, 1) if active_ticks_ms else None

        return {
            "state": state,
            "sedentary_minutes": sedentary_minutes,
            "latest_ts_ms": latest_ts,
            "sleep_signal": sleep_signal,
            "sleep_hysteresis": sleep_hysteresis,
            "sleep_hr_cap": sleep_hr_cap,
            "last_sleep_end_ts": round(last_sleep_end_ms / 1000.0, 1) if last_sleep_end_ms is not None else None,
            "last_active_ts": last_active_ts,
            **metrics,
        }

    def is_band_recently_idle(
        self,
        device_id: str,
        *,
        now_ms: int | None = None,
        window_min: int = 45,
        max_stale_min: int = 90,
        min_samples: int = 3,
    ) -> bool:
        """Return True ONLY when band is truly sleeping or off-wrist (NOT awake at a desk)."""
        info = self.classify_band_activity_state(
            device_id,
            now_ms=now_ms,
            window_min=window_min,
            max_stale_min=max_stale_min,
            min_samples=min_samples,
        )
        return info.get("state") in ("SLEEP", "OFF_WRIST")

    def get_activity_window(
        self,
        device_id: str,
        start_ts_ms: int,
        end_ts_ms: int,
    ) -> tuple[list[dict[str, Any]], int]:
        """Return minute-level activity rows inside [start_ts_ms, end_ts_ms] plus latest resting HR."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT ts_ms, steps, heart_rate, spo2, stress, distance_cm, active_calories, raw_intensity, raw_kind, is_worn
                FROM activity_minutes
                WHERE device_id = ? AND ts_ms >= ? AND ts_ms <= ?
                ORDER BY ts_ms ASC
                """,
                (device_id, int(start_ts_ms), int(end_ts_ms)),
            ).fetchall()
            rhr_row = conn.execute(
                """
                SELECT hr_resting FROM daily_summaries
                WHERE device_id = ? AND hr_resting IS NOT NULL AND hr_resting > 35
                ORDER BY day_date DESC LIMIT 1
                """,
                (device_id,),
            ).fetchone()
        rhr = int(rhr_row["hr_resting"]) if rhr_row else 66
        return [dict(r) for r in rows], rhr

    def get_latest_stress(
        self,
        device_id: str,
        *,
        now_ms: int | None = None,
        max_age_hours: int = 8,
    ) -> dict[str, Any]:
        """Return latest HRV stress reading, daily avg, tier (calm/warn/high/none) & light hints."""
        cur_ms = int(datetime.now(timezone.utc).timestamp() * 1000) if now_ms is None else int(now_ms)
        cutoff = cur_ms - int(max_age_hours) * 3600_000
        with self._connect() as conn:
            latest = conn.execute(
                """
                SELECT ts_ms, stress, local_date FROM activity_minutes
                WHERE device_id = ? AND stress IS NOT NULL AND stress > 0 AND ts_ms >= ?
                ORDER BY ts_ms DESC LIMIT 1
                """,
                (device_id, cutoff),
            ).fetchone()
            avg_row = None
            if latest:
                avg_row = conn.execute(
                    """
                    SELECT ROUND(AVG(stress)) AS avg_s, COUNT(*) AS cnt
                    FROM activity_minutes
                    WHERE device_id = ? AND local_date = ? AND stress IS NOT NULL AND stress > 0
                    """,
                    (device_id, latest["local_date"]),
                ).fetchone()

        if not latest:
            return {
                "value": None,
                "avg": None,
                "level": "none",
                "watchHint": "",
                "focusHint": "",
                "recMin": 0,
            }

        val = int(latest["stress"])
        avg_val = int(avg_row["avg_s"]) if (avg_row and avg_row["avg_s"] is not None) else val
        if val >= 75:
            level, w_hint, f_hint, rec_m = "high", "需呼吸放松", f"压{val}偏高 · 建议先做2分钟放松", 15
        elif val >= 60:
            level, w_hint, f_hint, rec_m = "warn", "建议小休", f"压{val}偏紧 · 建议15分轻量任务", 15
        else:
            level, w_hint, f_hint, rec_m = "calm", "松弛", f"压{val}松弛 · 适合深度专注", 0

        return {
            "value": val,
            "avg": avg_val,
            "tsMs": int(latest["ts_ms"]),
            "level": level,
            "watchHint": w_hint,
            "focusHint": f_hint,
            "recMin": rec_m,
        }

    def get_latest_spo2_ts_ms(self, device_id: str) -> int | None:
        """Return epoch ms of the latest minute-level SpO2 sample in activity_minutes."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT MAX(ts_ms) AS ts_ms
                FROM activity_minutes
                WHERE device_id = ? AND spo2 IS NOT NULL AND spo2 BETWEEN 50 AND 100
                """,
                (device_id,),
            ).fetchone()
        if row and row["ts_ms"] is not None:
            return int(row["ts_ms"])
        return None

    def count_recent_spo2_samples(
        self,
        device_id: str,
        *,
        window_min: int = 25,
        now_ms: int | None = None,
    ) -> int:
        """Count minute-level SpO2 readings in the last `window_min` minutes (detects stuck ALL_DAY mode)."""
        cur_ms = int(datetime.now(timezone.utc).timestamp() * 1000) if now_ms is None else int(now_ms)
        cutoff = cur_ms - int(window_min) * 60_000
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM activity_minutes
                WHERE device_id = ? AND spo2 IS NOT NULL AND spo2 BETWEEN 50 AND 100
                  AND ts_ms >= ? AND ts_ms <= ?
                """,
                (device_id, cutoff, cur_ms + 300_000),
            ).fetchone()
        return int(row["cnt"]) if row and row["cnt"] is not None else 0
