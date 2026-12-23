"""Lossless, idempotent multi-device health archive merger (`vault_merger.py`).

Unifies historical Garmin Connect (`garmin_longitudinal.db`), Garmin FR935 raw FIT catalog
(`garmin_history.db`), and Apple Health (`owner_apple_health.db`) archives into the single
sovereign `health_raw.db` timeline alongside live Mi Band 11 & Garmin FR935 streams:

1. Never overwrites or modifies live wearable rows (`source NOT LIKE 'archive_%'`).
2. Never modifies or deletes raw source archive files or legacy `.db` files (strictly read-only inputs).
3. Applies objective, physically grounded deduplication rules across overlapping periods:
   - Drops secondary Garmin-synced copies inside Apple Health (`source_name == 'Connect'`,
     `quality_flag == 'non_watch_device'`, `inbed_only_no_watch`, empty shell days).
   - Resolves genuine dual-wear transition days (e.g. 2023-05-18..2023-09-22) by primary wear
     completeness (RHR + HR + step completeness), recording every overlap decision in an
     auditable reconciliation report.
   - Merges Garmin FR935 individual FIT metrics (HRR-60s/120s, beat-to-beat HRV RMSSD, HRM chest
     strap flag) into matching Garmin Connect workouts (±180 s) instead of duplicating them.
   - Deduplicates workouts within ±10 minutes across vendors, keeping the richest GPS/HR record.
   - Unifies weight, height, VO2max, LTHR, and FTP into `health_raw.db:body_metrics`.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .config import load_timezone
from .raw_store import (
    BodyMetricRow,
    DailySummaryRow,
    HealthRawStore,
    SleepSessionRow,
    SportWorkoutRow,
)

_DEFAULT_TZ = load_timezone("Asia/Shanghai")

# Normalized sport slug map for Garmin Connect & Apple Health workouts
_GARMIN_SPORT_MAP: dict[str, tuple[str, str]] = {
    "running": ("running", "户外跑步"),
    "treadmill_running": ("treadmill", "跑步机"),
    "indoor_running": ("running", "室内跑"),
    "track_running": ("running", "操场跑"),
    "trail_running": ("running", "越野跑"),
    "cycling": ("biking", "户外骑行"),
    "road_biking": ("biking", "公路骑行"),
    "indoor_cycling": ("biking_stationary", "室内单车"),
    "walking": ("walking", "户外健走"),
    "hiking": ("hiking", "徒步"),
    "lap_swimming": ("swimming_pool", "泳池游泳"),
    "open_water_swimming": ("swimming_open_water", "公开水域游泳"),
    "swimming": ("swimming_pool", "游泳"),
    "indoor_rowing": ("rowing_machine", "划船机"),
    "rowing": ("rowing_machine", "划船"),
    "elliptical": ("elliptical", "椭圆机"),
    "stair_climbing": ("stair_climbing", "爬楼梯"),
    "strength_training": ("strength_training", "力量训练"),
    "soccer": ("soccer", "足球"),
    "football": ("soccer", "足球"),
    "basketball": ("basketball", "篮球"),
    "tennis": ("tennis", "网球"),
    "badminton": ("badminton", "羽毛球"),
    "hiit": ("hiit", "HIIT"),
    "tactical": ("exercise_other", "户外越野/行军"),
}

_APPLE_SPORT_MAP: dict[str, tuple[str, str]] = {
    "running": ("running", "户外跑步"),
    "walking": ("walking", "户外健走"),
    "hiking": ("hiking", "徒步"),
    "cycling": ("biking", "骑行"),
    "swimming": ("swimming_pool", "游泳"),
    "soccer": ("soccer", "足球"),
    "football": ("soccer", "足球"),
    "basketball": ("basketball", "篮球"),
    "tennis": ("tennis", "网球"),
    "badminton": ("badminton", "羽毛球"),
    "rowing": ("rowing_machine", "划船机"),
    "elliptical": ("elliptical", "椭圆机"),
    "stairclimbing": ("stair_climbing", "爬楼梯"),
    "traditionalstrengthtraining": ("strength_training", "力量训练"),
    "functionalstrengthtraining": ("strength_training", "功能性力量"),
    "highintensityintervaltraining": ("hiit", "HIIT"),
    "coretraining": ("strength_training", "核心训练"),
    "yoga": ("yoga", "瑜伽"),
}


def _open_ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _file_sha256_short(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(262144)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()[:16]


def _parse_iso_to_ms(raw: str | None, *, fallback_tz: ZoneInfo | None = None, offset_h: float | None = None) -> int | None:
    if not raw or not str(raw).strip():
        return None
    s = str(raw).strip().replace(" ", "T")
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        if offset_h is not None:
            dt = dt.replace(tzinfo=timezone(timedelta(hours=float(offset_h))))
        elif fallback_tz is not None:
            dt = dt.replace(tzinfo=fallback_tz)
        else:
            dt = dt.replace(tzinfo=timezone.utc)
    return int(round(dt.timestamp() * 1000))


def _day_noon_ms(day_date: str, tz: ZoneInfo) -> int:
    dt = datetime.strptime(day_date[:10], "%Y-%m-%d").replace(hour=12, minute=0, tzinfo=tz)
    return int(round(dt.timestamp() * 1000))


def _safe_int(val: Any, lo: int | None = None, hi: int | None = None) -> int | None:
    if val is None:
        return None
    try:
        iv = int(round(float(val)))
    except (TypeError, ValueError):
        return None
    if lo is not None and iv < lo:
        return None
    if hi is not None and iv > hi:
        return None
    return iv


def _safe_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        fv = float(val)
    except (TypeError, ValueError):
        return None
    return fv if (fv == fv and abs(fv) != float("inf")) else None


def _norm_garmin_sport(raw: str | None) -> tuple[str, str]:
    k = str(raw or "").strip().lower().replace(" ", "_")
    return _GARMIN_SPORT_MAP.get(k, ("exercise_other", str(raw or "运动训练").strip() or "运动训练"))


def _norm_apple_sport(raw: str | None) -> tuple[str, str]:
    k = str(raw or "").strip().lower().replace("hkworkoutactivitytype", "").replace("_", "").replace(" ", "")
    return _APPLE_SPORT_MAP.get(k, ("exercise_other", str(raw or "运动训练").strip() or "运动训练"))


def _wear_score_daily(steps: int | None, rhr: int | None, hr_avg: int | None, is_watch: bool) -> float:
    score = 0.0
    if is_watch:
        score += 4.0
    if rhr is not None and 35 <= rhr <= 120:
        score += 3.0
    if hr_avg is not None and 35 <= hr_avg <= 220:
        score += 2.0
    if steps is not None and steps > 0:
        score += min(3.0, steps / 1500.0)
    return score


def merge_historical_archives_into_master(
    master_db_path: Path | str,
    *,
    device_id: str,
    garmin_longitudinal_db: Path | str | None = None,
    garmin_fr935_db: Path | str | None = None,
    apple_health_db: Path | str | None = None,
    tz: ZoneInfo = _DEFAULT_TZ,
    dry_run: bool = False,
    run_tag: str = "unified_v1",
) -> dict[str, Any]:
    """Merge Garmin + Apple Health legacy SQLite archives into `health_raw.db` with full deduplication.

    Live wearable rows already inside `master_db_path` (`source NOT LIKE 'archive_%'`) are treated
    as strictly authoritative and are never overwritten.
    """
    master_path = Path(master_db_path)
    store = HealthRawStore(master_path)

    g_long_p = Path(garmin_longitudinal_db) if garmin_longitudinal_db else None
    g_fr_p = Path(garmin_fr935_db) if garmin_fr935_db else None
    a_hlth_p = Path(apple_health_db) if apple_health_db else None

    sources_meta: dict[str, Any] = {}
    for key, p in (("garmin_longitudinal", g_long_p), ("garmin_fr935", g_fr_p), ("apple_health", a_hlth_p)):
        if p and p.is_file():
            sources_meta[key] = {"path": p.name, "sizeBytes": p.stat().st_size, "sha256_16": _file_sha256_short(p)}

    # Snapshot existing LIVE (non-archive) keys in master so we NEVER touch them
    with store.connect() as conn:
        live_daily_dates = {
            str(r[0])
            for r in conn.execute(
                "SELECT day_date FROM daily_summaries WHERE device_id = ? AND source NOT LIKE 'archive_%'",
                (device_id,),
            ).fetchall()
        }
        live_sleep_dates = {
            str(r[0])
            for r in conn.execute(
                "SELECT wake_date FROM sleep_sessions WHERE device_id = ? AND source NOT LIKE 'archive_%'",
                (device_id,),
            ).fetchall()
        }
        live_workouts = [
            (int(r[0]), int(r[1]))
            for r in conn.execute(
                "SELECT start_ts_ms, end_ts_ms FROM sport_workouts WHERE device_id = ? AND source NOT LIKE 'archive_%'",
                (device_id,),
            ).fetchall()
        ]

    # ------------------------------------------------------------------
    # 1. DAILY SUMMARIES (Garmin daily_uds + Apple Health daily_summary)
    # ------------------------------------------------------------------
    g_daily: dict[str, dict[str, Any]] = {}
    if g_long_p and g_long_p.is_file():
        with _open_ro(g_long_p) as gc:
            for r in gc.execute("SELECT * FROM daily_uds ORDER BY calendar_date ASC"):
                d = str(r["calendar_date"] or "")[:10]
                if not d:
                    continue
                g_daily[d] = dict(r)

    a_daily: dict[str, dict[str, Any]] = {}
    apple_empty_days_dropped = 0
    if a_hlth_p and a_hlth_p.is_file():
        with _open_ro(a_hlth_p) as ac:
            for r in ac.execute("SELECT * FROM daily_summary ORDER BY date ASC"):
                d = str(r["date"] or "")[:10]
                if not d:
                    continue
                rd = dict(r)
                # Drop empty / phantom iCloud-broken shell rows (no steps AND no HR/RHR)
                steps_v = _safe_int(rd.get("steps"), 1, 200_000)
                if steps_v is None and rd.get("resting_hr") is None and rd.get("hr_mean") is None:
                    apple_empty_days_dropped += 1
                    continue
                a_daily[d] = rd

    merged_daily_rows: list[DailySummaryRow] = []
    daily_overlap_decisions: list[dict[str, Any]] = []
    daily_counts = {
        "garmin_only": 0,
        "apple_only": 0,
        "overlap_kept_garmin": 0,
        "overlap_kept_apple": 0,
        "skipped_live_protected": 0,
        "apple_empty_dropped": apple_empty_days_dropped,
    }

    all_daily_dates = sorted(set(g_daily) | set(a_daily))
    for d in all_daily_dates:
        if d in live_daily_dates:
            daily_counts["skipped_live_protected"] += 1
            continue
        gd = g_daily.get(d)
        ad = a_daily.get(d)

        chosen = ""
        reason = ""
        if gd and not ad:
            chosen = "garmin"
            daily_counts["garmin_only"] += 1
        elif ad and not gd:
            chosen = "apple"
            daily_counts["apple_only"] += 1
        elif gd and ad:
            a_src = str(ad.get("steps_source") or "")
            g_steps = _safe_int(gd.get("total_steps"), 0, 200_000)
            g_rhr = _safe_int(gd.get("rhr"), 35, 130)
            a_steps = _safe_int(ad.get("steps"), 0, 200_000)
            a_rhr = _safe_int(ad.get("resting_hr"), 35, 130)
            a_hrm = _safe_int(ad.get("hr_mean"), 35, 220)

            if a_src != "watch":
                # Secondary Connect/iPhone copy in Apple Health -> primary Garmin wins
                chosen = "garmin"
                reason = f"apple_non_watch_copy({a_src or 'none'})"
                daily_counts["overlap_kept_garmin"] += 1
            else:
                # Genuine dual-wear transition day: pick higher wear completeness
                g_worn = (g_steps or 0) >= 100 or (g_rhr is not None)
                g_score = _wear_score_daily(g_steps, g_rhr, None, is_watch=g_worn)
                a_score = _wear_score_daily(a_steps, a_rhr, a_hrm, is_watch=True)
                # On tie or near-tie where Garmin has substantial steps (>1500), prefer Garmin if Garmin steps > Apple steps
                if g_worn and (g_steps or 0) > (a_steps or 0) and g_rhr is not None:
                    chosen = "garmin"
                    reason = f"dual_wear_garmin_more_complete(g_steps={g_steps},a_steps={a_steps})"
                    daily_counts["overlap_kept_garmin"] += 1
                elif a_score >= g_score:
                    chosen = "apple"
                    reason = f"dual_wear_apple_watch_primary(a_steps={a_steps},g_steps={g_steps})"
                    daily_counts["overlap_kept_apple"] += 1
                else:
                    chosen = "garmin"
                    reason = f"dual_wear_garmin_score(g={g_score:.1f},a={a_score:.1f})"
                    daily_counts["overlap_kept_garmin"] += 1

            daily_overlap_decisions.append(
                {
                    "date": d,
                    "winner": chosen,
                    "reason": reason,
                    "garmin": {"steps": g_steps, "rhr": g_rhr},
                    "apple": {"steps": a_steps, "rhr": a_rhr, "stepsSource": a_src},
                }
            )

        if chosen == "garmin" and gd:
            merged_daily_rows.append(
                DailySummaryRow(
                    device_id=device_id,
                    day_date=d,
                    ts_ms=_day_noon_ms(d, tz),
                    steps=_safe_int(gd.get("total_steps"), 0, 200_000),
                    hr_resting=_safe_int(gd.get("rhr"), 35, 130),
                    hr_avg=None,
                    hr_min=_safe_int(gd.get("min_hr"), 30, 220),
                    hr_max=_safe_int(gd.get("max_hr"), 30, 230),
                    spo2_avg=None,
                    spo2_min=None,
                    spo2_max=None,
                    stress_avg=_safe_int(gd.get("stress_avg"), 1, 100),
                    stress_min=None,
                    stress_max=_safe_int(gd.get("stress_max"), 1, 100),
                    calories=_safe_int(gd.get("total_kcal"), 0, 15_000),
                    active_calories=_safe_int(gd.get("active_kcal"), 0, 10_000),
                    standing=None,
                    recovery_hours=None,
                    vitality_current=None,
                    source="archive_garmin_connect",
                )
            )
        elif chosen == "apple" and ad:
            a_src = str(ad.get("steps_source") or "")
            act_k = _safe_int(ad.get("active_kcal"), 0, 10_000)
            bas_k = _safe_int(ad.get("basal_kcal"), 0, 10_000)
            tot_k = (act_k + bas_k) if (act_k is not None and bas_k is not None) else (act_k or bas_k)
            merged_daily_rows.append(
                DailySummaryRow(
                    device_id=device_id,
                    day_date=d,
                    ts_ms=_day_noon_ms(d, tz),
                    steps=_safe_int(ad.get("steps"), 0, 200_000),
                    hr_resting=_safe_int(ad.get("resting_hr"), 35, 130),
                    hr_avg=_safe_int(ad.get("hr_mean"), 30, 220),
                    hr_min=_safe_int(ad.get("hr_min"), 30, 220),
                    hr_max=_safe_int(ad.get("hr_max"), 30, 230),
                    spo2_avg=_safe_int(ad.get("spo2_mean_pct"), 50, 100),
                    spo2_min=_safe_int(ad.get("spo2_min_pct"), 50, 100),
                    spo2_max=None,
                    stress_avg=None,
                    stress_min=None,
                    stress_max=None,
                    calories=tot_k,
                    active_calories=act_k,
                    standing=_safe_int(ad.get("stand_hours"), 0, 24),
                    recovery_hours=None,
                    vitality_current=None,
                    source="archive_apple_watch" if a_src == "watch" else "archive_apple_iphone",
                )
            )

    # ------------------------------------------------------------------
    # 2. SLEEP SESSIONS (Garmin sleep_nights + Apple sleep_nights_cleaned)
    # ------------------------------------------------------------------
    g_sleep: dict[str, dict[str, Any]] = {}
    garmin_sleep_dropped = 0
    if g_long_p and g_long_p.is_file():
        with _open_ro(g_long_p) as gc:
            for r in gc.execute("SELECT * FROM sleep_nights ORDER BY calendar_date ASC"):
                d = str(r["calendar_date"] or "")[:10]
                net = _safe_int(r["net_sleep_min"], 1, 1440)
                ctype = str(r["confirmation_type"] or "")
                if not d or net is None or net < 20 or ctype == "OFF_WRIST":
                    garmin_sleep_dropped += 1
                    continue
                # Keep the longest valid night per calendar_date
                prev = g_sleep.get(d)
                if prev is None or net > int(prev.get("net_sleep_min") or 0):
                    g_sleep[d] = dict(r)

    a_sleep: dict[str, dict[str, Any]] = {}
    apple_sleep_dropped_non_watch = 0
    if a_hlth_p and a_hlth_p.is_file():
        with _open_ro(a_hlth_p) as ac:
            for r in ac.execute("SELECT * FROM sleep_nights_cleaned ORDER BY sleep_date ASC"):
                d = str(r["sleep_date"] or "")[:10]
                qflag = str(r["quality_flag"] or "")
                # Drop Garmin-synced copies ('non_watch_device') and empty in-bed shells ('inbed_only_no_watch')
                if not d or qflag in ("non_watch_device", "inbed_only_no_watch"):
                    apple_sleep_dropped_non_watch += 1
                    continue
                eff_min = _safe_int(r["detruncated_asleep_min"], 20, 1440) or _safe_int(r["true_asleep_min"], 20, 1440)
                if eff_min is None:
                    apple_sleep_dropped_non_watch += 1
                    continue
                a_sleep[d] = dict(r)

    merged_sleep_rows: list[SleepSessionRow] = []
    sleep_overlap_decisions: list[dict[str, Any]] = []
    sleep_counts = {
        "garmin_only": 0,
        "apple_only": 0,
        "overlap_kept_garmin": 0,
        "overlap_kept_apple": 0,
        "skipped_live_protected": 0,
        "garmin_invalid_dropped": garmin_sleep_dropped,
        "apple_non_watch_or_empty_dropped": apple_sleep_dropped_non_watch,
    }

    for d in sorted(set(g_sleep) | set(a_sleep)):
        if d in live_sleep_dates:
            sleep_counts["skipped_live_protected"] += 1
            continue
        gs = g_sleep.get(d)
        aslp = a_sleep.get(d)
        chosen = ""
        if gs and not aslp:
            chosen = "garmin"
            sleep_counts["garmin_only"] += 1
        elif aslp and not gs:
            chosen = "apple"
            sleep_counts["apple_only"] += 1
        elif gs and aslp:
            # Prefer detruncated Watch sleep when Watch actually recorded full night (>=180m)
            a_min = _safe_int(aslp.get("detruncated_asleep_min")) or _safe_int(aslp.get("true_asleep_min")) or 0
            g_min = _safe_int(gs.get("net_sleep_min")) or 0
            if a_min >= 180:
                chosen = "apple"
                sleep_counts["overlap_kept_apple"] += 1
            else:
                chosen = "garmin"
                sleep_counts["overlap_kept_garmin"] += 1
            sleep_overlap_decisions.append({"date": d, "winner": chosen, "garminMin": g_min, "appleMin": a_min})

        if chosen == "garmin" and gs:
            st_ms = _parse_iso_to_ms(gs.get("sleep_start_gmt"))
            wk_ms = _parse_iso_to_ms(gs.get("sleep_end_gmt"))
            net = _safe_int(gs.get("net_sleep_min"), 1, 1440) or 0
            if st_ms is None:
                wk_ms = wk_ms or (_day_noon_ms(d, tz) - 5 * 3600_000)
                st_ms = wk_ms - net * 60_000
            if wk_ms is None or wk_ms <= st_ms:
                wk_ms = st_ms + net * 60_000
            merged_sleep_rows.append(
                SleepSessionRow(
                    device_id=device_id,
                    start_ts_ms=st_ms,
                    wakeup_ts_ms=wk_ms,
                    into_bed_ts_ms=st_ms,
                    wake_date=d,
                    is_awake=0,
                    total_min=net,
                    deep_min=_safe_int(gs.get("deep_min"), 0, 1440),
                    light_min=_safe_int(gs.get("light_min"), 0, 1440),
                    rem_min=_safe_int(gs.get("rem_min"), 0, 1440),
                    awake_min=_safe_int(gs.get("awake_min"), 0, 1440),
                    source="archive_garmin_connect",
                )
            )
        elif chosen == "apple" and aslp:
            off_h = _safe_float(aslp.get("local_tz_offset_h"))
            eff_min = _safe_int(aslp.get("detruncated_asleep_min"), 20, 1440) or _safe_int(aslp.get("true_asleep_min"), 20, 1440) or 0
            st_s = aslp.get("detruncated_onset_local") or aslp.get("true_local_onset") or aslp.get("watch_onset_local")
            wk_s = aslp.get("detruncated_wakeup_local") or aslp.get("true_local_wakeup") or aslp.get("watch_wakeup_local")
            st_ms = _parse_iso_to_ms(st_s, offset_h=off_h, fallback_tz=tz)
            wk_ms = _parse_iso_to_ms(wk_s, offset_h=off_h, fallback_tz=tz)
            if st_ms is None:
                wk_ms = wk_ms or (_day_noon_ms(d, tz) - 5 * 3600_000)
                st_ms = wk_ms - eff_min * 60_000
            if wk_ms is None or wk_ms <= st_ms:
                wk_ms = st_ms + eff_min * 60_000
            merged_sleep_rows.append(
                SleepSessionRow(
                    device_id=device_id,
                    start_ts_ms=st_ms,
                    wakeup_ts_ms=wk_ms,
                    into_bed_ts_ms=st_ms,
                    wake_date=d,
                    is_awake=0,
                    total_min=eff_min,
                    deep_min=_safe_int(aslp.get("deep_min"), 0, 1440),
                    light_min=_safe_int(aslp.get("core_min"), 0, 1440),
                    rem_min=_safe_int(aslp.get("rem_min"), 0, 1440),
                    awake_min=_safe_int(aslp.get("intra_sleep_waso_min"), 0, 1440),
                    source="archive_apple_watch",
                )
            )

    # ------------------------------------------------------------------
    # 3. SPORT WORKOUTS (Garmin Connect + FR935 enrich + Apple Health dedup)
    # ------------------------------------------------------------------
    fr935_list: list[tuple[int, dict[str, Any]]] = []
    if g_fr_p and g_fr_p.is_file():
        with _open_ro(g_fr_p) as fc:
            for r in fc.execute("SELECT * FROM garmin_activities ORDER BY start_utc ASC"):
                ts_ms = _parse_iso_to_ms(r["start_utc"])
                if ts_ms is not None:
                    fr935_list.append((ts_ms, dict(r)))

    used_fr_idx: set[int] = set()
    workout_pool: list[SportWorkoutRow] = []
    workout_counts = {
        "garmin_connect_imported": 0,
        "garmin_fr935_enriched_into_connect": 0,
        "garmin_fr935_only_imported": 0,
        "garmin_fr935_empty_dropped": 0,
        "apple_connect_copies_dropped": 0,
        "apple_watch_imported": 0,
        "apple_overlap_deduped": 0,
        "skipped_live_protected": 0,
    }

    def _overlaps_live(st: int, en: int) -> bool:
        return any(st <= b + 600_000 and en >= a - 600_000 for a, b in live_workouts)

    if g_long_p and g_long_p.is_file():
        with _open_ro(g_long_p) as gc:
            for r in gc.execute("SELECT * FROM activities_summary ORDER BY start_utc ASC"):
                st_ms = _safe_int(r["start_gmt_ms"]) or _parse_iso_to_ms(r["start_utc"])
                if not st_ms:
                    continue
                dur_sec = max(1, int(round((_safe_float(r["duration_min"]) or 0.0) * 60.0)))
                en_ms = st_ms + dur_sec * 1000
                if _overlaps_live(st_ms, en_ms):
                    workout_counts["skipped_live_protected"] += 1
                    continue

                # Find matching FR935 raw FIT record (+-180s) to enrich HRR/HRV/chest-strap metadata
                fr_match: dict[str, Any] | None = None
                for idx, (ft_ms, fr) in enumerate(fr935_list):
                    if idx not in used_fr_idx and abs(ft_ms - st_ms) <= 180_000:
                        used_fr_idx.add(idx)
                        fr_match = fr
                        workout_counts["garmin_fr935_enriched_into_connect"] += 1
                        break

                ex_type, title_cn = _norm_garmin_sport(r["activity_type"])
                raw_name = str(r["name"] or "").strip()
                title = raw_name if raw_name and raw_name.lower() != "untitled" else title_cn
                dist_km = _safe_float(r["distance_km"])
                dist_m = int(round(dist_km * 1000.0)) if dist_km is not None and dist_km > 0 else None
                hr_avg = _safe_int(r["avg_hr"], 35, 225)
                hr_max = _safe_int(r["max_hr"], 40, 230)
                hr_min = _safe_int(fr_match.get("min_hr"), 30, 220) if fr_match else None
                meta: dict[str, Any] = {"garminActivityId": r["activity_id"], "activityType": r["activity_type"]}
                if fr_match:
                    meta.update(
                        {
                            "fr935File": fr_match.get("file_name"),
                            "hrr60s": fr_match.get("hrr_60s"),
                            "hrr120s": fr_match.get("hrr_120s"),
                            "rrRmssdMs": fr_match.get("rr_rmssd_ms"),
                            "hrmStrap": bool(fr_match.get("hrm_strap")),
                        }
                    )
                workout_pool.append(
                    SportWorkoutRow(
                        device_id=device_id,
                        start_ts_ms=st_ms,
                        end_ts_ms=en_ms,
                        duration_sec=dur_sec,
                        exercise_type=ex_type,
                        title=title[:80],
                        calories=_safe_int(r["calories"], 0, 10_000),
                        distance_m=dist_m,
                        hr_avg=hr_avg,
                        hr_min=hr_min,
                        hr_max=hr_max,
                        speed_max_kmh=_safe_float(r["max_speed_kmh"]),
                        training_effect_aerobic=_safe_float(r["aerobic_te"]),
                        training_effect_anaerobic=_safe_float(r["anaerobic_te"]),
                        vo2max=_safe_int(r["vo2max"], 15, 95),
                        hr_zones_json=json.dumps(meta, ensure_ascii=False),
                        has_gps=1 if (fr_match and int(fr_match.get("n_gps") or 0) > 5) else 0,
                        source="archive_garmin_fr935" if fr_match else "archive_garmin_connect",
                    )
                )
                workout_counts["garmin_connect_imported"] += 1

    # Add any unmatched non-empty FR935-only workouts
    for idx, (ft_ms, fr) in enumerate(fr935_list):
        if idx in used_fr_idx:
            continue
        dur_sec = int(round((_safe_float(fr.get("elapsed_min")) or 0.0) * 60.0))
        if dur_sec < 10:
            workout_counts["garmin_fr935_empty_dropped"] += 1
            continue
        en_ms = ft_ms + dur_sec * 1000
        if _overlaps_live(ft_ms, en_ms):
            workout_counts["skipped_live_protected"] += 1
            continue
        ex_type, title_cn = _norm_garmin_sport(fr.get("sport") or fr.get("sport_name"))
        dist_km = _safe_float(fr.get("dist_km"))
        workout_pool.append(
            SportWorkoutRow(
                device_id=device_id,
                start_ts_ms=ft_ms,
                end_ts_ms=en_ms,
                duration_sec=dur_sec,
                exercise_type=ex_type,
                title=str(fr.get("sport_name") or title_cn)[:80],
                calories=_safe_int(fr.get("kcal"), 0, 10_000),
                distance_m=int(round(dist_km * 1000.0)) if dist_km and dist_km > 0 else None,
                hr_avg=_safe_int(fr.get("avg_hr"), 35, 225),
                hr_min=_safe_int(fr.get("min_hr"), 30, 220),
                hr_max=_safe_int(fr.get("max_hr"), 40, 230),
                speed_max_kmh=_safe_float(fr.get("max_kmh")),
                training_effect_aerobic=_safe_float(fr.get("te_aero")),
                training_effect_anaerobic=_safe_float(fr.get("te_anaero")),
                hr_zones_json=json.dumps({"fr935File": fr.get("file_name")}, ensure_ascii=False),
                has_gps=1 if int(fr.get("n_gps") or 0) > 5 else 0,
                source="archive_garmin_fr935",
            )
        )
        workout_counts["garmin_fr935_only_imported"] += 1

    # Merge Apple Health workouts (dropping Garmin Connect copies & overlapping duplicates)
    garmin_ranges = [(w.start_ts_ms, w.end_ts_ms) for w in workout_pool]
    apple_routes: list[tuple[int, dict[str, Any]]] = []
    if a_hlth_p and a_hlth_p.is_file():
        with _open_ro(a_hlth_p) as ac:
            for rr in ac.execute("SELECT * FROM workout_routes ORDER BY start_utc ASC"):
                rts = _parse_iso_to_ms(rr["start_utc"])
                if rts is not None:
                    apple_routes.append((rts, dict(rr)))

            for r in ac.execute("SELECT * FROM workouts ORDER BY start_local ASC"):
                src_name = str(r["source_name"] or "").strip()
                if src_name.lower() == "connect" or "garmin" in src_name.lower():
                    workout_counts["apple_connect_copies_dropped"] += 1
                    continue
                st_ms = _parse_iso_to_ms(r["start_local"], fallback_tz=tz)
                en_ms = _parse_iso_to_ms(r["end_local"], fallback_tz=tz)
                dur_sec = max(1, int(round((_safe_float(r["duration_min"]) or 0.0) * 60.0)))
                if st_ms is None:
                    continue
                if en_ms is None or en_ms <= st_ms:
                    en_ms = st_ms + dur_sec * 1000
                if _overlaps_live(st_ms, en_ms):
                    workout_counts["skipped_live_protected"] += 1
                    continue
                if any(st_ms <= b + 600_000 and en_ms >= a - 600_000 for a, b in garmin_ranges):
                    workout_counts["apple_overlap_deduped"] += 1
                    continue

                ex_type, title_cn = _norm_apple_sport(r["activity_type"])
                # Link matching GPX route (and apply geometric football reclassification if detected!)
                matched_route: dict[str, Any] | None = None
                for rts, rr in apple_routes:
                    if abs(rts - st_ms) <= 900_000:
                        matched_route = rr
                        break
                if matched_route and str(matched_route.get("detected_sport") or "").lower() == "football":
                    ex_type = "soccer"
                    title_cn = "足球 (几何识别)"
                dist_km = _safe_float(r["distance_km"])
                meta = {"appleSource": src_name, "appleDevice": r["device"]}
                if matched_route:
                    meta["routeFile"] = matched_route.get("filename")
                    meta["routeRegion"] = matched_route.get("region")
                workout_pool.append(
                    SportWorkoutRow(
                        device_id=device_id,
                        start_ts_ms=st_ms,
                        end_ts_ms=en_ms,
                        duration_sec=dur_sec,
                        exercise_type=ex_type,
                        title=title_cn,
                        calories=_safe_int(r["energy_kcal"], 0, 10_000),
                        distance_m=int(round(dist_km * 1000.0)) if dist_km and dist_km > 0 else None,
                        hr_avg=_safe_int(r["avg_hr"], 35, 225),
                        hr_max=_safe_int(r["max_hr"], 40, 230),
                        hr_zones_json=json.dumps(meta, ensure_ascii=False),
                        has_gps=1 if matched_route else 0,
                        gpx_path=str(matched_route["filename"]) if matched_route else None,
                        source="archive_apple_watch",
                    )
                )
                workout_counts["apple_watch_imported"] += 1

    # Deduplicate any identical start_ts_ms inside pool
    dedup_workouts_by_start: dict[int, SportWorkoutRow] = {}
    for w in workout_pool:
        prev = dedup_workouts_by_start.get(w.start_ts_ms)
        if prev is None or (w.distance_m or 0) > (prev.distance_m or 0):
            dedup_workouts_by_start[w.start_ts_ms] = w
    merged_workout_rows = sorted(dedup_workouts_by_start.values(), key=lambda x: x.start_ts_ms)

    # ------------------------------------------------------------------
    # 4. BODY METRICS & VO2MAX (Garmin biometrics + vo2max + Apple body_metrics)
    # ------------------------------------------------------------------
    bm_map: dict[tuple[str, str], BodyMetricRow] = {}
    if g_long_p and g_long_p.is_file():
        with _open_ro(g_long_p) as gc:
            for r in gc.execute("SELECT * FROM biometrics_history ORDER BY calendar_date ASC"):
                d = str(r["calendar_date"] or "")[:10]
                if not d:
                    continue
                for col, mname, unit in (
                    ("weight_kg", "weight_kg", "kg"),
                    ("height_cm", "height_cm", "cm"),
                    ("vo2max", "vo2max", "ml/kg/min"),
                    ("vo2max_cycling", "vo2max_cycling", "ml/kg/min"),
                    ("lthr", "lthr_bpm", "bpm"),
                    ("ftp_w", "ftp_w", "W"),
                ):
                    v = _safe_float(r[col])
                    if v is not None and v > 0:
                        bm_map[(d, mname)] = BodyMetricRow(
                            device_id=device_id,
                            day_date=d,
                            metric=mname,
                            value=round(v, 2),
                            unit=unit,
                            source="archive_garmin_connect",
                            recorded_at=str(r["calendar_date"]),
                        )
            for r in gc.execute("SELECT * FROM vo2max_metrics ORDER BY calendar_date ASC"):
                d = str(r["calendar_date"] or "")[:10]
                v = _safe_float(r["vo2max"])
                if d and v is not None and 15.0 <= v <= 95.0:
                    sport = str(r["sport"] or "").lower()
                    mname = "vo2max_cycling" if "cycl" in sport else "vo2max"
                    bm_map[(d, mname)] = BodyMetricRow(
                        device_id=device_id,
                        day_date=d,
                        metric=mname,
                        value=round(v, 2),
                        unit="ml/kg/min",
                        source="archive_garmin_connect",
                        recorded_at=str(r["update_ts"] or d),
                    )

    if a_hlth_p and a_hlth_p.is_file():
        with _open_ro(a_hlth_p) as ac:
            for r in ac.execute("SELECT * FROM body_metrics ORDER BY date ASC"):
                d = str(r["date"] or "")[:10]
                mname = str(r["metric"] or "").strip()
                v = _safe_float(r["value"])
                if not d or not mname or v is None or v <= 0:
                    continue
                # Apple weight/height fills gaps or overrides if date is after Garmin era
                if (d, mname) not in bm_map or d >= "2023-05-18":
                    bm_map[(d, mname)] = BodyMetricRow(
                        device_id=device_id,
                        day_date=d,
                        metric=mname,
                        value=round(v, 2),
                        unit=str(r["unit"] or ""),
                        source="archive_apple_health",
                        recorded_at=str(r["recorded_at"] or d),
                    )

    merged_bm_rows = list(bm_map.values())

    # ------------------------------------------------------------------
    # 5. COMMIT (unless dry_run)
    # ------------------------------------------------------------------
    written = {"daily_summaries": 0, "sleep_sessions": 0, "sport_workouts": 0, "body_metrics": 0}
    if not dry_run:
        written["daily_summaries"] = store.upsert_daily_summaries(merged_daily_rows)
        written["sleep_sessions"] = store.upsert_sleep_sessions(merged_sleep_rows)
        written["sport_workouts"] = store.upsert_sport_workouts(merged_workout_rows)
        written["body_metrics"] = store.upsert_body_metrics(merged_bm_rows)

    summary = {
        "dryRun": dry_run,
        "deviceId": device_id,
        "daily": {
            **daily_counts,
            "toWrite": len(merged_daily_rows),
            "written": written["daily_summaries"],
            "span": [merged_daily_rows[0].day_date, merged_daily_rows[-1].day_date] if merged_daily_rows else [],
            "dualWearDecisions": [x for x in daily_overlap_decisions if x["apple"]["stepsSource"] == "watch"],
            "totalOverlapDays": len(daily_overlap_decisions),
        },
        "sleep": {
            **sleep_counts,
            "toWrite": len(merged_sleep_rows),
            "written": written["sleep_sessions"],
            "span": [merged_sleep_rows[0].wake_date, merged_sleep_rows[-1].wake_date] if merged_sleep_rows else [],
            "overlapDecisions": sleep_overlap_decisions,
        },
        "workouts": {
            **workout_counts,
            "toWrite": len(merged_workout_rows),
            "written": written["sport_workouts"],
            "maxObservedHr": max((w.hr_max for w in merged_workout_rows if w.hr_max), default=None),
        },
        "bodyMetrics": {
            "toWrite": len(merged_bm_rows),
            "written": written["body_metrics"],
        },
    }
    if not dry_run:
        store.record_vault_merge_audit(run_tag, sources_meta, summary)
    return summary
