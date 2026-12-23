"""Importer for Gadgetbridge 2026.11.1 SQLite (.db) and ZIP exports.

Matches exact GreenDAO tables extracted from Gadgetbridge versionCode=257:
- DEVICE
- XIAOMI_SLEEP_TIME_SAMPLE
- XIAOMI_SLEEP_STAGE_SAMPLE
- XIAOMI_ACTIVITY_SAMPLE
- XIAOMI_DAILY_SUMMARY_SAMPLE
- XIAOMI_MANUAL_SAMPLE
"""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
import tempfile
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .raw_store import (
    ActivityMinuteRow,
    DailySummaryRow,
    HealthRawStore,
    ManualSampleRow,
    SleepSessionRow,
    SleepStageRow,
)

# Xiaomi MiWear sleep stage integer codes (Gadgetbridge SleepStagesParser / ActivityKind).
SLEEP_STAGE_NAMES: dict[int, str] = {
    0: "unknown",
    1: "awake",
    2: "light",
    3: "deep",
    4: "rem",
    5: "awake",
}

SQLITE_MAGIC = b"SQLite format 3\x00"


def normalize_ts_ms(ts: int | float | None) -> int | None:
    if ts is None:
        return None
    v = int(ts)
    if v <= 0:
        return None
    # Unix seconds (< year 2286) vs milliseconds
    if v < 10_000_000_000:
        return v * 1000
    return v


def ts_ms_to_local_date(ts_ms: int, tz: ZoneInfo) -> str:
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).astimezone(tz).strftime("%Y-%m-%d")


def _clean_hr(v: Any) -> int | None:
    if v is None:
        return None
    n = int(v)
    return n if 30 <= n <= 240 else None


def _clean_spo2(v: Any) -> int | None:
    if v is None:
        return None
    n = int(v)
    return n if 50 <= n <= 100 else None


def _clean_stress(v: Any) -> int | None:
    if v is None:
        return None
    n = int(v)
    return n if 1 <= n <= 100 else None


def _clean_nonneg(v: Any) -> int | None:
    if v is None:
        return None
    n = int(v)
    return n if n >= 0 else None


def _normalize_duration_min(
    raw_val: int | None,
    span_ms: int | None,
    ref_total_raw: int | None = None,
) -> int | None:
    """Convert Xiaomi sleep duration fields to minutes, resilient to min vs sec."""
    if raw_val is None or raw_val < 0:
        return None
    if raw_val == 0:
        return 0
    # Determine unit from ref_total_raw (or raw_val itself) compared against span_ms.
    probe = ref_total_raw if (ref_total_raw is not None and ref_total_raw > 0) else raw_val
    is_seconds = False
    if span_ms is not None and span_ms > 0:
        span_min = span_ms / 60_000.0
        span_sec = span_ms / 1000.0
        if abs(probe - span_sec) < abs(probe - span_min) and probe > 1440:
            is_seconds = True
    elif probe > 1440:
        is_seconds = True
    return int(round(raw_val / 60.0)) if is_seconds else int(raw_val)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass(frozen=True)
class ImportReport:
    source_path: str
    file_sha256: str
    matched_device_ids: list[int]
    counts: dict[str, int]
    affected_dates: list[str]


def _extract_db_from_zip(zip_path: Path, tmp_dir: Path, max_bytes: int) -> Path:
    with zipfile.ZipFile(zip_path, "r") as zf:
        candidates = [
            info
            for info in zf.infolist()
            if not info.is_dir()
            and (info.filename.lower().endswith(".db") or "gadgetbridge" in Path(info.filename).name.lower())
            and not info.filename.lower().endswith((".wal", ".shm", ".journal", ".json", ".xml"))
        ]
        # Prefer *.db files first, largest first
        candidates.sort(key=lambda i: (not i.filename.lower().endswith(".db"), -i.file_size))
        for info in candidates:
            if info.file_size > max_bytes:
                raise ValueError(f"ZIP entry {info.filename} exceeds max allowed size ({max_bytes} bytes)")
            with zf.open(info, "r") as src:
                head = src.read(16)
                if head != SQLITE_MAGIC:
                    continue
                out_path = tmp_dir / "extracted_gadgetbridge.db"
                with out_path.open("wb") as dst:
                    dst.write(head)
                    written = len(head)
                    while True:
                        chunk = src.read(1024 * 1024)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > max_bytes:
                            raise ValueError("Extracted SQLite database exceeds max allowed size")
                        dst.write(chunk)
                return out_path
    raise ValueError(f"No valid SQLite database found inside ZIP archive: {zip_path.name}")


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    return {r[1].upper() for r in rows}


def _existing_tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {r[0] for r in rows}


def _select_device_ids(
    conn: sqlite3.Connection,
    tables: set[str],
    mac_suffix: str | None = None,
) -> list[int]:
    if "DEVICE" not in tables:
        return []
    rows = conn.execute(
        'SELECT "_id", "NAME", "MANUFACTURER", "IDENTIFIER", "MODEL" FROM "DEVICE"'
    ).fetchall()
    if not rows:
        return []
    suffix = (mac_suffix or "").strip().upper()
    if suffix:
        matched = [int(r[0]) for r in rows if r[3] and str(r[3]).upper().endswith(suffix)]
        if matched:
            return matched
    xiaomi = [
        int(r[0])
        for r in rows
        if any(
            k in f"{r[1] or ''} {r[2] or ''} {r[4] or ''}".lower()
            for k in ("xiaomi", "mi band", "smart band", "miwear", "q66")
        )
    ]
    return xiaomi


def import_gadgetbridge_file(
    input_path: Path | str,
    store: HealthRawStore,
    *,
    device_id: str = "miband11-eeff",
    tz: ZoneInfo | None = None,
    mac_suffix: str | None = "EE:FF",
    max_extract_bytes: int = 128 * 1024 * 1024,
    source_label: str = "gadgetbridge_db",
) -> ImportReport:
    """Import a Gadgetbridge .db or .zip export into HealthRawStore."""
    src_path = Path(input_path)
    if not src_path.is_file():
        raise FileNotFoundError(f"Input file not found: {src_path}")

    from .config import load_timezone

    tzinfo = tz or load_timezone("Asia/Shanghai")
    digest = sha256_file(src_path)

    with tempfile.TemporaryDirectory(prefix="gb_import_") as tmp:
        tmp_dir = Path(tmp)
        with src_path.open("rb") as fh:
            magic = fh.read(16)
        if magic == SQLITE_MAGIC:
            # Copy to temp file so we never lock or mutate the user's inbox file (WAL/SHM safe)
            db_path = tmp_dir / "gadgetbridge.db"
            shutil.copy2(src_path, db_path)
            for ext in ("-wal", "-shm"):
                sidecar = src_path.with_name(src_path.name + ext)
                if sidecar.is_file():
                    shutil.copy2(sidecar, db_path.with_name(db_path.name + ext))
        elif zipfile.is_zipfile(src_path):
            db_path = _extract_db_from_zip(src_path, tmp_dir, max_extract_bytes)
        else:
            raise ValueError(f"Unsupported file format (expected SQLite .db or .zip): {src_path.name}")

        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            tables = _existing_tables(conn)
            matched_dev_ids = _select_device_ids(conn, tables, mac_suffix=mac_suffix)
            dev_filter_sql = ""
            dev_filter_params: tuple[Any, ...] = ()
            if matched_dev_ids:
                placeholders = ",".join("?" for _ in matched_dev_ids)
                dev_filter_sql = f' WHERE "DEVICE_ID" IN ({placeholders})'
                dev_filter_params = tuple(matched_dev_ids)

            affected_dates: set[str] = set()
            counts = {
                "sleep_sessions": 0,
                "sleep_stages": 0,
                "activity_minutes": 0,
                "daily_summaries": 0,
                "manual_samples": 0,
            }

            # 1. XIAOMI_SLEEP_TIME_SAMPLE
            if "XIAOMI_SLEEP_TIME_SAMPLE" in tables:
                cols = _table_columns(conn, "XIAOMI_SLEEP_TIME_SAMPLE")
                rows = conn.execute(
                    f'SELECT * FROM "XIAOMI_SLEEP_TIME_SAMPLE"{dev_filter_sql}', dev_filter_params
                ).fetchall()
                out_sleep: list[SleepSessionRow] = []
                for r in rows:
                    start_ms = normalize_ts_ms(r["TIMESTAMP"])
                    if start_ms is None:
                        continue
                    wakeup_ms = normalize_ts_ms(r["WAKEUP_TIME"]) if "WAKEUP_TIME" in cols else None
                    into_bed_ms = normalize_ts_ms(r["INTO_BED_TIME"]) if "INTO_BED_TIME" in cols else None
                    span_ms = (wakeup_ms - start_ms) if (wakeup_ms and wakeup_ms > start_ms) else None
                    raw_total = r["TOTAL_DURATION"] if "TOTAL_DURATION" in cols else None
                    total_min = _normalize_duration_min(raw_total, span_ms, raw_total)
                    deep_min = (
                        _normalize_duration_min(r["DEEP_SLEEP_DURATION"], span_ms, raw_total)
                        if "DEEP_SLEEP_DURATION" in cols
                        else None
                    )
                    light_min = (
                        _normalize_duration_min(r["LIGHT_SLEEP_DURATION"], span_ms, raw_total)
                        if "LIGHT_SLEEP_DURATION" in cols
                        else None
                    )
                    rem_min = (
                        _normalize_duration_min(r["REM_SLEEP_DURATION"], span_ms, raw_total)
                        if "REM_SLEEP_DURATION" in cols
                        else None
                    )
                    awake_min = (
                        _normalize_duration_min(r["AWAKE_DURATION"], span_ms, raw_total)
                        if "AWAKE_DURATION" in cols
                        else None
                    )
                    if total_min is None and any(x is not None for x in (deep_min, light_min, rem_min)):
                        total_min = (deep_min or 0) + (light_min or 0) + (rem_min or 0)
                    is_awake = int(bool(r["IS_AWAKE"])) if ("IS_AWAKE" in cols and r["IS_AWAKE"] is not None) else 0
                    # Attribute sleep session to wake-up date in local timezone
                    attr_ts = wakeup_ms or start_ms
                    wake_date = ts_ms_to_local_date(attr_ts, tzinfo)
                    affected_dates.add(wake_date)
                    out_sleep.append(
                        SleepSessionRow(
                            device_id=device_id,
                            start_ts_ms=start_ms,
                            wakeup_ts_ms=wakeup_ms,
                            into_bed_ts_ms=into_bed_ms,
                            wake_date=wake_date,
                            is_awake=is_awake,
                            total_min=total_min,
                            deep_min=deep_min,
                            light_min=light_min,
                            rem_min=rem_min,
                            awake_min=awake_min,
                            source=source_label,
                        )
                    )
                counts["sleep_sessions"] = store.upsert_sleep_sessions(out_sleep)

            # 2. XIAOMI_SLEEP_STAGE_SAMPLE
            if "XIAOMI_SLEEP_STAGE_SAMPLE" in tables:
                rows = conn.execute(
                    f'SELECT * FROM "XIAOMI_SLEEP_STAGE_SAMPLE"{dev_filter_sql}', dev_filter_params
                ).fetchall()
                out_stages: list[SleepStageRow] = []
                for r in rows:
                    ts_ms = normalize_ts_ms(r["TIMESTAMP"])
                    if ts_ms is None or r["STAGE"] is None:
                        continue
                    code = int(r["STAGE"])
                    out_stages.append(
                        SleepStageRow(
                            device_id=device_id,
                            ts_ms=ts_ms,
                            stage_code=code,
                            stage_name=SLEEP_STAGE_NAMES.get(code, f"stage_{code}"),
                            source=source_label,
                        )
                    )
                counts["sleep_stages"] = store.upsert_sleep_stages(out_stages)

            # 3. XIAOMI_ACTIVITY_SAMPLE (TIMESTAMP is Unix seconds!)
            if "XIAOMI_ACTIVITY_SAMPLE" in tables:
                cols = _table_columns(conn, "XIAOMI_ACTIVITY_SAMPLE")
                rows = conn.execute(
                    f'SELECT * FROM "XIAOMI_ACTIVITY_SAMPLE"{dev_filter_sql}', dev_filter_params
                ).fetchall()
                out_act: list[ActivityMinuteRow] = []
                for r in rows:
                    ts_ms = normalize_ts_ms(r["TIMESTAMP"])
                    if ts_ms is None:
                        continue
                    local_date = ts_ms_to_local_date(ts_ms, tzinfo)
                    affected_dates.add(local_date)
                    out_act.append(
                        ActivityMinuteRow(
                            device_id=device_id,
                            ts_ms=ts_ms,
                            local_date=local_date,
                            steps=_clean_nonneg(r["STEPS"]) if "STEPS" in cols else None,
                            heart_rate=_clean_hr(r["HEART_RATE"]) if "HEART_RATE" in cols else None,
                            spo2=_clean_spo2(r["SPO2"]) if "SPO2" in cols else None,
                            stress=_clean_stress(r["STRESS"]) if "STRESS" in cols else None,
                            distance_cm=_clean_nonneg(r["DISTANCE_CM"]) if "DISTANCE_CM" in cols else None,
                            active_calories=_clean_nonneg(r["ACTIVE_CALORIES"]) if "ACTIVE_CALORIES" in cols else None,
                            energy=_clean_nonneg(r["ENERGY"]) if "ENERGY" in cols else None,
                            raw_intensity=int(r["RAW_INTENSITY"]) if ("RAW_INTENSITY" in cols and r["RAW_INTENSITY"] is not None) else None,
                            raw_kind=int(r["RAW_KIND"]) if ("RAW_KIND" in cols and r["RAW_KIND"] is not None) else None,
                            source=source_label,
                        )
                    )
                counts["activity_minutes"] = store.upsert_activity_minutes(out_act)

            # 4. XIAOMI_DAILY_SUMMARY_SAMPLE
            if "XIAOMI_DAILY_SUMMARY_SAMPLE" in tables:
                cols = _table_columns(conn, "XIAOMI_DAILY_SUMMARY_SAMPLE")
                rows = conn.execute(
                    f'SELECT * FROM "XIAOMI_DAILY_SUMMARY_SAMPLE"{dev_filter_sql}', dev_filter_params
                ).fetchall()
                out_daily: list[DailySummaryRow] = []
                for r in rows:
                    ts_ms = normalize_ts_ms(r["TIMESTAMP"])
                    if ts_ms is None:
                        continue
                    day_date = ts_ms_to_local_date(ts_ms, tzinfo)
                    affected_dates.add(day_date)
                    out_daily.append(
                        DailySummaryRow(
                            device_id=device_id,
                            day_date=day_date,
                            ts_ms=ts_ms,
                            steps=_clean_nonneg(r["STEPS"]) if "STEPS" in cols else None,
                            hr_resting=_clean_hr(r["HR_RESTING"]) if "HR_RESTING" in cols else None,
                            hr_avg=_clean_hr(r["HR_AVG"]) if "HR_AVG" in cols else None,
                            hr_min=_clean_hr(r["HR_MIN"]) if "HR_MIN" in cols else None,
                            hr_max=_clean_hr(r["HR_MAX"]) if "HR_MAX" in cols else None,
                            spo2_avg=_clean_spo2(r["SPO2_AVG"]) if "SPO2_AVG" in cols else None,
                            spo2_min=_clean_spo2(r["SPO2_MIN"]) if "SPO2_MIN" in cols else None,
                            spo2_max=_clean_spo2(r["SPO2_MAX"]) if "SPO2_MAX" in cols else None,
                            stress_avg=_clean_stress(r["STRESS_AVG"]) if "STRESS_AVG" in cols else None,
                            stress_min=_clean_stress(r["STRESS_MIN"]) if "STRESS_MIN" in cols else None,
                            stress_max=_clean_stress(r["STRESS_MAX"]) if "STRESS_MAX" in cols else None,
                            calories=_clean_nonneg(r["CALORIES"]) if "CALORIES" in cols else None,
                            active_calories=_clean_nonneg(r["ACTIVE_CALORIES"]) if "ACTIVE_CALORIES" in cols else None,
                            standing=_clean_nonneg(r["STANDING"]) if "STANDING" in cols else None,
                            recovery_hours=_clean_nonneg(r["RECOVERY_HOURS"]) if "RECOVERY_HOURS" in cols else None,
                            vitality_current=_clean_nonneg(r["VITALITY_CURRENT"]) if "VITALITY_CURRENT" in cols else None,
                            source=source_label,
                        )
                    )
                counts["daily_summaries"] = store.upsert_daily_summaries(out_daily)

            # 5. XIAOMI_MANUAL_SAMPLE
            if "XIAOMI_MANUAL_SAMPLE" in tables:
                cols = _table_columns(conn, "XIAOMI_MANUAL_SAMPLE")
                rows = conn.execute(
                    f'SELECT * FROM "XIAOMI_MANUAL_SAMPLE"{dev_filter_sql}', dev_filter_params
                ).fetchall()
                out_manual: list[ManualSampleRow] = []
                for r in rows:
                    ts_ms = normalize_ts_ms(r["TIMESTAMP"])
                    if ts_ms is None or "TYPE" not in cols or r["TYPE"] is None:
                        continue
                    out_manual.append(
                        ManualSampleRow(
                            device_id=device_id,
                            ts_ms=ts_ms,
                            sample_type=int(r["TYPE"]),
                            value=int(r["VALUE"]) if ("VALUE" in cols and r["VALUE"] is not None) else None,
                            source=source_label,
                        )
                    )
                counts["manual_samples"] = store.upsert_manual_samples(out_manual)

            store.record_ingest_run(
                source=source_label,
                origin_ref=str(src_path.name),
                file_sha256=digest,
                counts=counts,
                status="ok",
            )
            return ImportReport(
                source_path=str(src_path),
                file_sha256=digest,
                matched_device_ids=matched_dev_ids,
                counts=counts,
                affected_dates=sorted(affected_dates),
            )
        finally:
            conn.close()
