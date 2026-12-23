"""Strictly Member-Isolated Family Health Archive Reader (read-only SQLite access).

Reads standalone family health vaults located under `<family_dir>/<member_id>/*.db`
(e.g., Apple Health / Apple Watch longitudinal exports) WITHOUT ever mixing into or
writing to the primary owner's `health_raw.db`, `tracks.db`, or personal memory stores.
"""

from __future__ import annotations

import json
import os
import sqlite3
import statistics
from pathlib import Path
from typing import Any


def resolve_family_dir(data_dir: Path) -> Path:
    """Resolve isolated family archive root (separate sibling of owner's `data_dir`)."""
    env_dir = (os.getenv("MIBAND_FAMILY_DATA_DIR") or "").strip()
    if env_dir:
        return Path(env_dir)
    return Path(data_dir).parent / "family"


def _open_readonly(db_path: Path) -> sqlite3.Connection:
    uri = f"file:{db_path.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def list_family_members(data_dir: Path) -> list[dict[str, Any]]:
    """Discover standalone family member SQLite vaults under the isolated family directory."""
    fam_root = resolve_family_dir(data_dir)
    if not fam_root.is_dir():
        return []
    members: list[dict[str, Any]] = []
    for sub in sorted(fam_root.iterdir()):
        if not sub.is_dir():
            continue
        dbs = sorted(sub.glob("*.db"))
        if not dbs:
            continue
        db_path = dbs[0]
        label = sub.name
        export_date = ""
        total_records = 0
        try:
            conn = _open_readonly(db_path)
            try:
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "profile_meta" in tables:
                    meta = {r["key"]: json.loads(r["value_json"]) for r in conn.execute("SELECT key, value_json FROM profile_meta")}
                    label = str(meta.get("member_label") or sub.name)
                    export_date = str(meta.get("export_date") or "")
                    total_records = int(meta.get("total_xml_records") or 0)
            finally:
                conn.close()
        except (sqlite3.Error, OSError, ValueError, TypeError):
            continue
        members.append(
            {
                "memberId": sub.name,
                "label": label,
                "dbFile": db_path.name,
                "exportDate": export_date,
                "totalRecords": total_records,
                "isolatedDir": str(sub),
            }
        )
    return members


def _find_member_db(data_dir: Path, member_id: str) -> Path | None:
    safe_id = Path(member_id or "").name
    if not safe_id or safe_id in (".", ".."):
        return None
    sub = resolve_family_dir(data_dir) / safe_id
    if not sub.is_dir():
        return None
    dbs = sorted(sub.glob("*.db"))
    return dbs[0] if dbs else None


def _median_hhmm(ts_list: list[str], *, is_bedtime: bool) -> str | None:
    mins: list[int] = []
    for s in ts_list:
        if not s or len(s) < 16:
            continue
        try:
            h, m = int(s[11:13]), int(s[14:16])
        except ValueError:
            continue
        if is_bedtime:
            mins.append((h if h >= 16 else h + 24) * 60 + m)
        else:
            mins.append(h * 60 + m)
    if not mins:
        return None
    med = int(statistics.median(mins))
    return f"{(med // 60) % 24:02d}:{med % 60:02d}"


def build_family_member_overview(
    data_dir: Path,
    member_id: str = "",
    *,
    days: int = 45,
) -> dict[str, Any]:
    """Read a standalone family member's cleaned sleep, vitals, workouts, routes, and life-phase baseline."""
    members = list_family_members(data_dir)
    if not members:
        return {"ok": False, "error": "no_family_vaults_found", "members": []}

    eff_id = member_id.strip() or members[0]["memberId"]
    db_path = _find_member_db(data_dir, eff_id)
    if db_path is None:
        return {"ok": False, "error": "member_not_found", "memberId": eff_id, "members": members}

    conn = _open_readonly(db_path)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        meta = (
            {r["key"]: json.loads(r["value_json"]) for r in conn.execute("SELECT key, value_json FROM profile_meta")}
            if "profile_meta" in tables
            else {}
        )
        life_phases = (meta.get("life_phase_annotations") or {}).get("phases") or []

        # Dynamic phase-window KPI summaries computed strictly from member's own `life_phase_annotations`
        phase_summaries: list[dict[str, Any]] = []
        s_cols_check = (
            {r[1] for r in conn.execute("PRAGMA table_info(sleep_nights_cleaned)")}
            if "sleep_nights_cleaned" in tables
            else set()
        )
        onset_expr = (
            "COALESCE(true_local_onset, watch_onset_local)"
            if "true_local_onset" in s_cols_check
            else "watch_onset_local"
        )
        wake_expr = (
            "COALESCE(true_local_wakeup, watch_wakeup_local)"
            if "true_local_wakeup" in s_cols_check
            else "watch_wakeup_local"
        )
        canonical_range_label = "近两年常态基线（已剔除脱表截断）"
        for ph in life_phases:
            rng = str(ph.get("range") or "")
            if ".." not in rng:
                continue
            start_ym, end_ym = [x.strip() for x in rng.split("..", 1)]
            start_d = f"{start_ym}-01" if len(start_ym) == 7 else start_ym
            end_d = f"{end_ym}-31" if len(end_ym) == 7 else end_ym
            ph_vitals: dict[str, Any] = {}
            if "daily_summary" in tables:
                pv = conn.execute(
                    """
                    SELECT COUNT(*) AS days, ROUND(AVG(steps)) AS steps, ROUND(AVG(resting_hr),1) AS rhr,
                           ROUND(AVG(hrv_sdnn_median_ms),1) AS hrv, ROUND(AVG(spo2_mean_pct),1) AS spo2,
                           ROUND(AVG(resp_rate_mean),1) AS resp, ROUND(AVG(wrist_temp_c),2) AS wtemp,
                           ROUND(AVG(vo2max),1) AS vo2
                    FROM daily_summary WHERE date >= ? AND date <= ?
                    """,
                    (start_d, end_d),
                ).fetchone()
                if pv and int(pv["days"] or 0) > 0:
                    ph_vitals = {
                        "days": int(pv["days"]),
                        "avgSteps": int(pv["steps"]) if pv["steps"] is not None else None,
                        "avgRhr": pv["rhr"],
                        "avgHrv": pv["hrv"],
                        "avgSpo2": pv["spo2"],
                        "avgResp": pv["resp"],
                        "avgWristTemp": pv["wtemp"],
                        "avgVo2max": pv["vo2"],
                    }
            ph_sleep: dict[str, Any] = {}
            if "sleep_nights_cleaned" in tables:
                ps_rows = conn.execute(
                    f"""
                    SELECT {onset_expr} AS onset_l, {wake_expr} AS wake_l,
                           true_asleep_min, deep_min, rem_min, intra_sleep_waso_min,
                           true_efficiency_pct, pre_sleep_quiet_min, post_wake_bed_rest_min
                    FROM sleep_nights_cleaned
                    WHERE sleep_date >= ? AND sleep_date <= ?
                      AND quality_flag IN ('clean_monophasic', 'clean_biphasic', 'true_short_sleep')
                    """,
                    (start_d, end_d),
                ).fetchall()
                if ps_rows:
                    pa = [float(r["true_asleep_min"]) for r in ps_rows if r["true_asleep_min"] is not None]
                    pe = [float(r["true_efficiency_pct"]) for r in ps_rows if r["true_efficiency_pct"] is not None]
                    pd = [float(r["deep_min"]) for r in ps_rows if r["deep_min"] is not None]
                    pr = [float(r["rem_min"]) for r in ps_rows if r["rem_min"] is not None]
                    pw = [float(r["intra_sleep_waso_min"]) for r in ps_rows if r["intra_sleep_waso_min"] is not None]
                    pq = [float(r["pre_sleep_quiet_min"]) for r in ps_rows if r["pre_sleep_quiet_min"] is not None]
                    pp = [float(r["post_wake_bed_rest_min"]) for r in ps_rows if r["post_wake_bed_rest_min"] is not None]
                    ph_sleep = {
                        "cleanNights": len(ps_rows),
                        "asleepMeanH": round(statistics.mean(pa) / 60.0, 2) if pa else None,
                        "asleepMedianH": round(statistics.median(pa) / 60.0, 2) if pa else None,
                        "trueEfficiencyPct": round(statistics.mean(pe), 1) if pe else None,
                        "deepMeanM": round(statistics.mean(pd), 1) if pd else None,
                        "remMeanM": round(statistics.mean(pr), 1) if pr else None,
                        "wasoMedianM": round(statistics.median(pw), 1) if pw else None,
                        "preQuietMedianM": round(statistics.median(pq), 1) if pq else None,
                        "postLyingMedianM": round(statistics.median(pp), 1) if pp else None,
                        "medianBedtime": _median_hhmm([str(r["onset_l"] or "") for r in ps_rows], is_bedtime=True),
                        "medianWakeup": _median_hhmm([str(r["wake_l"] or "") for r in ps_rows], is_bedtime=False),
                    }
            is_canon = "baseline" in str(ph.get("id") or "").lower() or "canonical" in str(ph.get("id") or "").lower()
            if is_canon:
                canonical_range_label = f"{rng} · {ph.get('label') or '常态基线'}"
            phase_summaries.append(
                {
                    "id": str(ph.get("id") or rng),
                    "range": rng,
                    "label": str(ph.get("label") or rng),
                    "signals": str(ph.get("signals") or ""),
                    "isCanonical": is_canon,
                    "vitals": ph_vitals,
                    "sleep": ph_sleep,
                }
            )

        # Yearly vitals + HighHR event counts
        high_hr_by_yr: dict[int, int] = {}
        if "health_events_and_cycle" in tables:
            for r in conn.execute(
                "SELECT CAST(substr(date,1,4) AS INT) AS yr, COUNT(*) AS cnt FROM health_events_and_cycle "
                "WHERE event_type='HighHeartRateEvent' GROUP BY yr"
            ):
                high_hr_by_yr[int(r["yr"])] = int(r["cnt"])

        yearly_vitals = []
        if "daily_summary" in tables:
            for r in conn.execute(
                """
                SELECT year, COUNT(*) AS days, ROUND(AVG(steps)) AS avg_steps,
                       ROUND(AVG(resting_hr), 1) AS avg_rhr,
                       ROUND(AVG(hrv_sdnn_median_ms), 1) AS avg_hrv,
                       ROUND(AVG(spo2_mean_pct), 1) AS avg_spo2,
                       ROUND(AVG(resp_rate_mean), 1) AS avg_resp,
                       ROUND(AVG(wrist_temp_c), 2) AS avg_wtemp,
                       ROUND(AVG(vo2max), 1) AS avg_vo2max
                FROM daily_summary
                GROUP BY year ORDER BY year
                """
            ):
                yr = int(r["year"])
                yearly_vitals.append(
                    {
                        "year": yr,
                        "days": int(r["days"]),
                        "avgSteps": int(r["avg_steps"]) if r["avg_steps"] is not None else None,
                        "avgRhr": r["avg_rhr"],
                        "avgHrv": r["avg_hrv"],
                        "avgSpo2": r["avg_spo2"],
                        "avgResp": r["avg_resp"],
                        "avgWristTemp": r["avg_wtemp"],
                        "avgVo2max": r["avg_vo2max"],
                        "highHrEvents": high_hr_by_yr.get(yr, 0),
                    }
                )

        # Cleaned multi-sensor sleep summary by year
        has_cleaned = "sleep_nights_cleaned" in tables
        yearly_sleep = []
        recent_sleep = []
        canonical_sleep: dict[str, Any] = {}
        if has_cleaned:
            s_cols = {r[1] for r in conn.execute("PRAGMA table_info(sleep_nights_cleaned)")}
            onset_col = "COALESCE(true_local_onset, watch_onset_local)" if "true_local_onset" in s_cols else "watch_onset_local"
            wake_col = "COALESCE(true_local_wakeup, watch_wakeup_local)" if "true_local_wakeup" in s_cols else "watch_wakeup_local"

            for (yr_s,) in conn.execute("SELECT DISTINCT year FROM sleep_nights_cleaned WHERE year >= '2023' ORDER BY year"):
                q_counts = {
                    r["quality_flag"]: int(r["cnt"])
                    for r in conn.execute(
                        "SELECT quality_flag, COUNT(*) AS cnt FROM sleep_nights_cleaned WHERE year=? GROUP BY quality_flag",
                        (yr_s,),
                    )
                }
                clean_rows = conn.execute(
                    f"""
                    SELECT {onset_col} AS onset_l, {wake_col} AS wake_l,
                           true_asleep_min, deep_min, rem_min, intra_sleep_waso_min,
                           true_efficiency_pct, pre_sleep_inbed_min, pre_sleep_quiet_min,
                           post_wake_bed_rest_min, est_total_bed_min
                    FROM sleep_nights_cleaned
                    WHERE year = ? AND quality_flag IN ('clean_monophasic', 'clean_biphasic', 'true_short_sleep')
                    """,
                    (yr_s,),
                ).fetchall()
                if not clean_rows:
                    continue
                asleep_l = [float(r["true_asleep_min"]) for r in clean_rows if r["true_asleep_min"] is not None]
                eff_l = [float(r["true_efficiency_pct"]) for r in clean_rows if r["true_efficiency_pct"] is not None]
                waso_l = [float(r["intra_sleep_waso_min"]) for r in clean_rows if r["intra_sleep_waso_min"] is not None]
                deep_l = [float(r["deep_min"]) for r in clean_rows if r["deep_min"] is not None]
                rem_l = [float(r["rem_min"]) for r in clean_rows if r["rem_min"] is not None]
                pre_ib = [float(r["pre_sleep_inbed_min"]) for r in clean_rows if r["pre_sleep_inbed_min"] is not None]
                pre_q = [float(r["pre_sleep_quiet_min"]) for r in clean_rows if r["pre_sleep_quiet_min"] is not None]
                post_l = [float(r["post_wake_bed_rest_min"]) for r in clean_rows if r["post_wake_bed_rest_min"] is not None]
                bed_l = [float(r["est_total_bed_min"]) for r in clean_rows if r["est_total_bed_min"] is not None]

                yearly_sleep.append(
                    {
                        "year": int(yr_s),
                        "cleanNights": len(clean_rows),
                        "truncatedNights": q_counts.get("truncated_watch_off", 0),
                        "biphasicNights": q_counts.get("clean_biphasic", 0),
                        "trueShortNights": q_counts.get("true_short_sleep", 0),
                        "inbedOnlyNights": q_counts.get("inbed_only_no_watch", 0),
                        "asleepMeanH": round(statistics.mean(asleep_l) / 60.0, 2) if asleep_l else None,
                        "asleepMedianH": round(statistics.median(asleep_l) / 60.0, 2) if asleep_l else None,
                        "trueEfficiencyPct": round(statistics.mean(eff_l), 1) if eff_l else None,
                        "wasoMedianM": round(statistics.median(waso_l), 1) if waso_l else None,
                        "deepMeanM": round(statistics.mean(deep_l), 1) if deep_l else None,
                        "remMeanM": round(statistics.mean(rem_l), 1) if rem_l else None,
                        "preInBedMedianM": round(statistics.median(pre_ib), 1) if pre_ib else None,
                        "preQuietMedianM": round(statistics.median(pre_q), 1) if pre_q else None,
                        "postLyingMedianM": round(statistics.median(post_l), 1) if post_l else None,
                        "estTotalBedMedianH": round(statistics.median(bed_l) / 60.0, 2) if bed_l else None,
                        "medianBedtime": _median_hhmm([str(r["onset_l"] or "") for r in clean_rows], is_bedtime=True),
                        "medianWakeup": _median_hhmm([str(r["wake_l"] or "") for r in clean_rows], is_bedtime=False),
                    }
                )

            # Canonical non-pregnant/postpartum baseline (2025-2026)
            can_rows = conn.execute(
                f"""
                SELECT {onset_col} AS onset_l, {wake_col} AS wake_l,
                       true_asleep_min, deep_min, rem_min, intra_sleep_waso_min,
                       true_efficiency_pct, pre_sleep_quiet_min, post_wake_bed_rest_min, est_total_bed_min
                FROM sleep_nights_cleaned
                WHERE year >= '2025' AND quality_flag IN ('clean_monophasic', 'clean_biphasic', 'true_short_sleep')
                """
            ).fetchall()
            if can_rows:
                ca = [float(r["true_asleep_min"]) for r in can_rows if r["true_asleep_min"] is not None]
                ce = [float(r["true_efficiency_pct"]) for r in can_rows if r["true_efficiency_pct"] is not None]
                cd = [float(r["deep_min"]) for r in can_rows if r["deep_min"] is not None]
                cr = [float(r["rem_min"]) for r in can_rows if r["rem_min"] is not None]
                cw = [float(r["intra_sleep_waso_min"]) for r in can_rows if r["intra_sleep_waso_min"] is not None]
                cq = [float(r["pre_sleep_quiet_min"]) for r in can_rows if r["pre_sleep_quiet_min"] is not None]
                cp = [float(r["post_wake_bed_rest_min"]) for r in can_rows if r["post_wake_bed_rest_min"] is not None]
                canonical_sleep = {
                    "window": canonical_range_label,
                    "cleanNights": len(can_rows),
                    "asleepMeanH": round(statistics.mean(ca) / 60.0, 2) if ca else None,
                    "asleepMedianH": round(statistics.median(ca) / 60.0, 2) if ca else None,
                    "trueEfficiencyPct": round(statistics.mean(ce), 1) if ce else None,
                    "deepMeanM": round(statistics.mean(cd), 1) if cd else None,
                    "remMeanM": round(statistics.mean(cr), 1) if cr else None,
                    "wasoMedianM": round(statistics.median(cw), 1) if cw else None,
                    "preQuietMedianM": round(statistics.median(cq), 1) if cq else None,
                    "postLyingMedianM": round(statistics.median(cp), 1) if cp else None,
                    "medianBedtime": _median_hhmm([str(r["onset_l"] or "") for r in can_rows], is_bedtime=True),
                    "medianWakeup": _median_hhmm([str(r["wake_l"] or "") for r in can_rows], is_bedtime=False),
                }

            lim = max(7, min(180, int(days)))
            for r in conn.execute(
                f"""
                SELECT sleep_date, quality_flag, {onset_col} AS onset_l, {wake_col} AS wake_l,
                       true_asleep_min, deep_min, core_min, rem_min, intra_sleep_waso_min,
                       true_efficiency_pct, pre_sleep_inbed_min, pre_sleep_quiet_min,
                       post_wake_bed_rest_min, est_total_bed_min, sleep_bout_count,
                       separate_nap_min, est_wake_lower_bound_local, audit_note
                FROM sleep_nights_cleaned
                WHERE quality_flag != 'inbed_only_no_watch'
                ORDER BY sleep_date DESC
                LIMIT ?
                """,
                (lim,),
            ):
                recent_sleep.append(
                    {
                        "date": r["sleep_date"],
                        "flag": r["quality_flag"],
                        "onset": str(r["onset_l"] or "")[11:16],
                        "wakeup": str(r["wake_l"] or "")[11:16],
                        "asleepH": round(float(r["true_asleep_min"]) / 60.0, 2) if r["true_asleep_min"] is not None else None,
                        "deepM": r["deep_min"],
                        "coreM": r["core_min"],
                        "remM": r["rem_min"],
                        "wasoM": r["intra_sleep_waso_min"],
                        "effPct": r["true_efficiency_pct"],
                        "preQuietM": r["pre_sleep_quiet_min"],
                        "postLyingM": r["post_wake_bed_rest_min"],
                        "estBedH": round(float(r["est_total_bed_min"]) / 60.0, 2) if r["est_total_bed_min"] is not None else None,
                        "bouts": r["sleep_bout_count"],
                        "napM": r["separate_nap_min"],
                        "estWakeLowerBound": str(r["est_wake_lower_bound_local"] or "")[11:16],
                        "note": r["audit_note"] or "",
                    }
                )

        # Canonical 2025-2026 vitals baseline
        canonical_vitals = {}
        if "daily_summary" in tables:
            cv = conn.execute(
                """
                SELECT COUNT(*) AS days, ROUND(AVG(steps)) AS steps, ROUND(AVG(resting_hr),1) AS rhr,
                       ROUND(AVG(hrv_sdnn_median_ms),1) AS hrv, ROUND(AVG(spo2_mean_pct),1) AS spo2,
                       ROUND(AVG(resp_rate_mean),1) AS resp, ROUND(AVG(vo2max),1) AS vo2
                FROM daily_summary WHERE year >= 2025
                """
            ).fetchone()
            if cv:
                canonical_vitals = {
                    "days": int(cv["days"]),
                    "avgSteps": int(cv["steps"]) if cv["steps"] is not None else None,
                    "avgRhr": cv["rhr"],
                    "avgHrv": cv["hrv"],
                    "avgSpo2": cv["spo2"],
                    "avgResp": cv["resp"],
                    "avgVo2max": cv["vo2"],
                }

        # Recent 30-day vitals
        recent_30d = {}
        if "daily_summary" in tables:
            max_d = conn.execute("SELECT MAX(date) FROM daily_summary").fetchone()[0]
            if max_d:
                r30 = conn.execute(
                    """
                    SELECT COUNT(*) AS days, ROUND(AVG(steps)) AS steps, ROUND(AVG(resting_hr),1) AS rhr,
                           ROUND(AVG(hrv_sdnn_median_ms),1) AS hrv, ROUND(AVG(spo2_mean_pct),1) AS spo2,
                           ROUND(AVG(resp_rate_mean),1) AS resp, ROUND(AVG(vo2max),1) AS vo2
                    FROM daily_summary WHERE date >= date(?, '-30 days')
                    """,
                    (max_d,),
                ).fetchone()
                recent_30d = {
                    "asOfDate": max_d,
                    "days": int(r30["days"]),
                    "avgSteps": int(r30["steps"]) if r30["steps"] is not None else None,
                    "avgRhr": r30["rhr"],
                    "avgHrv": r30["hrv"],
                    "avgSpo2": r30["spo2"],
                    "avgResp": r30["resp"],
                    "avgVo2max": r30["vo2"],
                }

        workouts_by_type = []
        if "workouts" in tables:
            for r in conn.execute(
                """
                SELECT activity_type, COUNT(*) AS cnt, ROUND(SUM(duration_min)/60.0, 1) AS hrs,
                       ROUND(SUM(COALESCE(distance_km,0)), 1) AS km, ROUND(AVG(avg_hr), 1) AS avg_hr
                FROM workouts GROUP BY activity_type ORDER BY cnt DESC LIMIT 12
                """
            ):
                workouts_by_type.append(
                    {
                        "type": r["activity_type"],
                        "count": int(r["cnt"]),
                        "hours": r["hrs"],
                        "distanceKm": r["km"],
                        "avgHr": r["avg_hr"],
                    }
                )

        weight_series = []
        if "body_metrics" in tables:
            for r in conn.execute(
                "SELECT date, ROUND(AVG(value), 1) AS kg FROM body_metrics WHERE metric='weight_kg' GROUP BY date ORDER BY date"
            ):
                weight_series.append({"date": r["date"], "kg": r["kg"]})

        routes_out = []
        if "workout_routes" in tables:
            for r in conn.execute(
                "SELECT filename, start_utc, duration_min, distance_km, region, start_lat, start_lon, simplified_polyline_json "
                "FROM workout_routes ORDER BY start_utc DESC LIMIT 80"
            ):
                routes_out.append(
                    {
                        "filename": r["filename"],
                        "date": str(r["start_utc"] or "")[:10],
                        "durationMin": r["duration_min"],
                        "distanceKm": r["distance_km"],
                        "region": r["region"],
                        "startLat": r["start_lat"],
                        "startLon": r["start_lon"],
                        "polyline": json.loads(r["simplified_polyline_json"] or "[]"),
                    }
                )

        return {
            "ok": True,
            "member": {
                "memberId": eff_id,
                "label": str(meta.get("member_label") or eff_id),
                "exportDate": str(meta.get("export_date") or ""),
                "totalXmlRecords": int(meta.get("total_xml_records") or 0),
                "hardwareModels": meta.get("hardware_models") or {},
                "isolatedVault": True,
            },
            "members": members,
            "lifePhases": life_phases,
            "phaseSummaries": phase_summaries,
            "canonicalVitals": canonical_vitals,
            "canonicalSleep": canonical_sleep,
            "recent30d": recent_30d,
            "yearlyVitals": yearly_vitals,
            "yearlySleep": yearly_sleep,
            "recentSleep": recent_sleep,
            "workoutsByType": workouts_by_type,
            "weightSeries": weight_series,
            "routes": routes_out,
        }
    finally:
        conn.close()
