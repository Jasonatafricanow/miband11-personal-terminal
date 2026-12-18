"""Generic Streaming Apple Health (`export.zip`) Importer & Multi-Sensor Sleep Cleaner.

Builds a standalone, member-isolated SQLite longitudinal archive (`<member_id>_apple_health.db`)
compatible with `miband_sync.family_vault` (`/family` dashboard) or an owner's personal archive.

Key capabilities (stdlib-only, single streaming pass over multi-hundred-MB `export.xml`):
1. Deduplicates Watch vs iPhone cumulative metrics (steps, distance, calories, flights, exercise).
2. Extracts and summarizes daily vitals (RHR, HRV SDNN, SpO2, respiratory rate, wrist temp, VO2Max),
   workouts, body metrics, health events, and standalone GPX workout routes.
3. Runs multi-sensor sleep cleaning (`sleep_nights_cleaned`) aligning Watch sleep stages with 5-minute
   Watch HR bins and 5-minute StepCount bins:
   - Clusters biological nights across noon without slicing late sleepers
   - Merges biphasic return-to-sleep bouts (<= 180m gap) while isolating afternoon naps
   - Flags mid-night watch-off / battery-dead truncations (`truncated_watch_off`) and computes
     earliest post-sleep movement lower bound
   - Computes apples-to-apples `true_efficiency_pct` unaffected by watchOS 11 `InBed` removal
   - Separates pre-sleep quiet/lying and post-wake lying-in-bed durations
   - Optional timezone shift normalization (`--tz-rule START..END:DELTA_HOURS`)
4. Writes `manifest.sha256` covering the database and all extracted route GPX files.

Example:
    python scripts/import_apple_health.py \\
        --zip /path/to/export.zip \\
        --out-dir /data/family/member_a \\
        --member-id member_a \\
        --label "Member A (Apple Watch)"
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sqlite3
import statistics
import time
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

_FALLBACK_TZ_OFFSETS_H: dict[str, float] = {
    "UTC": 0.0,
    "Etc/UTC": 0.0,
    "Asia/Shanghai": 8.0,
    "Asia/Hong_Kong": 8.0,
    "Asia/Singapore": 8.0,
    "Asia/Tokyo": 9.0,
    "Asia/Qatar": 3.0,
    "Asia/Dubai": 4.0,
    "Europe/Istanbul": 3.0,
    "Europe/London": 0.0,
    "Africa/Maputo": 2.0,
    "Africa/Johannesburg": 2.0,
    "Africa/Mbabane": 2.0,
    "Africa/Addis_Ababa": 3.0,
    "Indian/Antananarivo": 3.0,
}

SLEEP_TYPE = "HKCategoryTypeIdentifierSleepAnalysis"
CUM_MAP = {
    "HKQuantityTypeIdentifierStepCount": "steps",
    "HKQuantityTypeIdentifierDistanceWalkingRunning": "dist_km",
    "HKQuantityTypeIdentifierActiveEnergyBurned": "active_kcal",
    "HKQuantityTypeIdentifierBasalEnergyBurned": "basal_kcal",
    "HKQuantityTypeIdentifierFlightsClimbed": "flights",
    "HKQuantityTypeIdentifierAppleExerciseTime": "exercise_min",
}
BODY_TYPES = {
    "HKQuantityTypeIdentifierBodyMass": "weight_kg",
    "HKQuantityTypeIdentifierHeight": "height_cm",
    "HKQuantityTypeIdentifierBodyMassIndex": "bmi",
    "HKQuantityTypeIdentifierBodyFatPercentage": "body_fat_pct",
    "HKQuantityTypeIdentifierLeanBodyMass": "lean_mass_kg",
    "HKQuantityTypeIdentifierWaistCircumference": "waist_cm",
}
EVENT_TYPES = {
    "HKCategoryTypeIdentifierHighHeartRateEvent",
    "HKCategoryTypeIdentifierLowHeartRateEvent",
    "HKCategoryTypeIdentifierIrregularHeartRhythmEvent",
    "HKCategoryTypeIdentifierHeadphoneAudioExposureEvent",
    "HKCategoryTypeIdentifierEnvironmentalAudioExposureEvent",
    "HKCategoryTypeIdentifierAppleWalkingSteadinessEvent",
    "HKCategoryTypeIdentifierSleepApneaEvent",
    "HKCategoryTypeIdentifierMenstrualFlow",
    "HKCategoryTypeIdentifierOvulationTestResult",
    "HKCategoryTypeIdentifierPregnancy",
    "HKCategoryTypeIdentifierMindfulSession",
}


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * 6371000.0 * math.asin(min(1.0, math.sqrt(max(0.0, a))))


def guess_region(lat: float, lon: float) -> str:
    if 18.0 <= lat <= 54.0 and 73.0 <= lon <= 135.5:
        return "china_mainland"
    if -27.5 <= lat <= -10.0 and 30.0 <= lon <= 41.5:
        return "mozambique"
    if -35.5 <= lat <= -22.0 and 16.0 <= lon <= 33.5:
        return "southern_africa"
    return "other"


def parse_ah_ts(s: str) -> datetime:
    return datetime(
        int(s[0:4]),
        int(s[5:7]),
        int(s[8:10]),
        int(s[11:13]),
        int(s[14:16]),
        int(s[17:19]),
    )


def merge_ivs(ivs: list[tuple[float, float]]) -> list[tuple[float, float]]:
    if not ivs:
        return []
    ivs = sorted(ivs)
    out = [[ivs[0][0], ivs[0][1]]]
    for s, e in ivs[1:]:
        if s <= out[-1][1]:
            if e > out[-1][1]:
                out[-1][1] = e
        else:
            out.append([s, e])
    return [(a, b) for a, b in out]


def ivs_min(ivs: list[tuple[float, float]]) -> float:
    return round(sum(b - a for a, b in merge_ivs(ivs)) / 60.0, 1)


def is_watch_source(src: str, dev: str) -> bool:
    s = (src or "").lower()
    d = (dev or "").lower()
    return ("watch" in s) or ("watch" in d)


def parse_gpx_bytes(raw: bytes, filename: str) -> dict[str, Any]:
    sha = hashlib.sha256(raw).hexdigest()
    root = ET.fromstring(raw)
    pts: list[tuple[str, float, float, float | None]] = []
    for el in root.iter():
        if el.tag.endswith("trkpt"):
            try:
                la = float(el.attrib["lat"])
                lo = float(el.attrib["lon"])
            except Exception:
                continue
            ele = None
            ts = ""
            for ch in el:
                if ch.tag.endswith("ele") and ch.text:
                    try:
                        ele = float(ch.text)
                    except ValueError:
                        pass
                elif ch.tag.endswith("time") and ch.text:
                    ts = ch.text.strip()
            pts.append((ts, la, lo, ele))
    if not pts:
        return {"filename": filename, "sha256": sha, "point_count": 0}
    dist_m = 0.0
    asc_m = 0.0
    prev_ele = pts[0][3]
    for i in range(1, len(pts)):
        dist_m += haversine_m(pts[i - 1][1], pts[i - 1][2], pts[i][1], pts[i][2])
        if pts[i][3] is not None and prev_ele is not None:
            de = pts[i][3] - prev_ele
            if 0.5 < de < 50.0:
                asc_m += de
        if pts[i][3] is not None:
            prev_ele = pts[i][3]
    start_utc, end_utc = pts[0][0], pts[-1][0]
    dur_min = 0.0
    try:
        t0 = datetime.fromisoformat(start_utc.replace("Z", "+00:00"))
        t1 = datetime.fromisoformat(end_utc.replace("Z", "+00:00"))
        dur_min = round(max(0.0, (t1 - t0).total_seconds() / 60.0), 1)
    except Exception:
        pass
    step = max(1, len(pts) // 200)
    poly = [[round(pts[i][1], 5), round(pts[i][2], 5)] for i in range(0, len(pts), step)]
    if poly[-1] != [round(pts[-1][1], 5), round(pts[-1][2], 5)]:
        poly.append([round(pts[-1][1], 5), round(pts[-1][2], 5)])
    pitch_cls = classify_pitch_football_poly(poly, dist_m / 1000.0)
    return {
        "filename": filename,
        "sha256": sha,
        "start_utc": start_utc,
        "end_utc": end_utc,
        "duration_min": dur_min,
        "distance_km": round(dist_m / 1000.0, 3),
        "ascent_m": int(round(asc_m)),
        "point_count": len(pts),
        "start_lat": round(pts[0][1], 6),
        "start_lon": round(pts[0][2], 6),
        "end_lat": round(pts[-1][1], 6),
        "end_lon": round(pts[-1][2], 6),
        "region": guess_region(pts[0][1], pts[0][2]),
        "simplified_polyline_json": json.dumps(poly),
        "detected_sport": "football" if pitch_cls["isFootball"] else "",
        "pitch_metrics_json": json.dumps(pitch_cls, ensure_ascii=False),
    }


def classify_pitch_football_poly(poly: list[list[float]], distance_km: float) -> dict[str, Any]:
    """Detect confined-pitch football matches (filled center + sharp reversals + high tortuosity)."""
    n = len(poly)
    if n < 15 or distance_km < 0.5:
        return {"isFootball": False, "widthM": 0.0, "heightM": 0.0, "centerFillPct": 0.0, "reversalPct": 0.0, "tortuosity": 0.0}
    s_la = sorted(p[0] for p in poly)
    s_lo = sorted(p[1] for p in poly)
    la1, la2 = s_la[int(n * 0.05)], s_la[min(n - 1, int(n * 0.95))]
    lo1, lo2 = s_lo[int(n * 0.05)], s_lo[min(n - 1, int(n * 0.95))]
    la_c, lo_c = (la1 + la2) / 2.0, (lo1 + lo2) / 2.0
    w_m = haversine_m(la_c, lo1, la_c, lo2)
    h_m = haversine_m(la1, lo_c, la2, lo_c)
    diag_m = max(10.0, math.hypot(w_m, h_m))
    tort = (distance_km * 1000.0) / diag_m
    rx = max((lo2 - lo1) / 2.0, 1e-6)
    ry = max((la2 - la1) / 2.0, 1e-6)
    center_pct = round(100.0 * sum(1 for la, lo in poly if ((lo - lo_c) / rx) ** 2 + ((la - la_c) / ry) ** 2 <= 0.36) / n, 1)
    bears: list[float] = []
    for i in range(1, n):
        if haversine_m(poly[i - 1][0], poly[i - 1][1], poly[i][0], poly[i][1]) >= 2.5:
            p1, p2 = math.radians(poly[i - 1][0]), math.radians(poly[i][0])
            dl = math.radians(poly[i][1] - poly[i - 1][1])
            bears.append((math.degrees(math.atan2(math.sin(dl) * math.cos(p2), math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl))) + 360.0) % 360.0)
    revs = sum(1 for i in range(1, len(bears)) if min(abs(bears[i] - bears[i - 1]), 360.0 - abs(bears[i] - bears[i - 1])) >= 100.0)
    rev_pct = round(100.0 * revs / max(1, len(bears) - 1), 1)
    is_fb = (max(w_m, h_m) <= 145.0) and (tort >= 10.0) and (center_pct >= 22.0) and (rev_pct >= 15.0)
    return {
        "isFootball": is_fb,
        "widthM": round(w_m, 1),
        "heightM": round(h_m, 1),
        "centerFillPct": center_pct,
        "reversalPct": rev_pct,
        "tortuosity": round(tort, 1),
    }


def _parse_tz_rules(raw_rules: list[str]) -> list[tuple[str, str, float]]:
    """Parse `--tz-rule YYYY-MM-DD..YYYY-MM-DD:DELTA_H` rules for local-clock normalization."""
    out: list[tuple[str, str, float]] = []
    for r in raw_rules:
        if ".." not in r or ":" not in r:
            continue
        rng, delta_s = r.rsplit(":", 1)
        s_d, e_d = [x.strip() for x in rng.split("..", 1)]
        out.append((s_d, e_d, float(delta_s)))
    return out


def _parse_export_offset_h(ts_str: str) -> float:
    """Parse `+0800` / `-0500` offset suffix from Apple Health `ExportDate` or `startDate`."""
    m = re.search(r"([+-])(\d{2})(\d{2})\s*$", ts_str or "")
    if not m:
        return 8.0
    sign = 1.0 if m.group(1) == "+" else -1.0
    return round(sign * (int(m.group(2)) + int(m.group(3)) / 60.0), 2)


def _resolve_iana_offset_h(tz_name: str, date_str: str) -> float | None:
    if not tz_name:
        return None
    try:
        dt = datetime(int(date_str[:4]), int(date_str[5:7]), int(date_str[8:10]), 12, 0, tzinfo=ZoneInfo(tz_name))
        off = dt.utcoffset()
        if off is not None:
            return round(off.total_seconds() / 3600.0, 2)
    except Exception:
        pass
    return _FALLBACK_TZ_OFFSETS_H.get(tz_name)


def _apply_tz_delta(
    ts_str: str | None,
    sleep_date: str,
    rules: list[tuple[str, str, float]],
    *,
    auto_delta_h: float = 0.0,
) -> tuple[str | None, float]:
    if not ts_str or len(ts_str) < 19:
        return (ts_str, 0.0)
    delta_h = auto_delta_h
    for s_d, e_d, dh in rules:
        if s_d <= sleep_date <= e_d:
            delta_h = dh
            break
    if abs(delta_h) < 1e-6:
        return (ts_str, 0.0)
    dt = parse_ah_ts(ts_str) + timedelta(hours=delta_h)
    return (dt.strftime("%Y-%m-%d %H:%M:%S"), delta_h)


def build_apple_health_vault(
    zip_path: Path,
    out_dir: Path,
    *,
    member_id: str,
    member_label: str = "",
    tz_rules: list[tuple[str, str, float]] | None = None,
) -> dict[str, Any]:
    """Stream-parse an Apple Health export ZIP into a standalone SQLite archive + SHA-256 manifest."""
    t0 = time.time()
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    routes_dir = out_dir / "workout_routes"
    routes_dir.mkdir(parents=True, exist_ok=True)
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "_", member_id.strip() or "member")
    db_path = out_dir / f"{safe_id}_apple_health.db"
    if db_path.exists():
        db_path.unlink()

    rules = tz_rules or []
    profile_meta: dict[str, Any] = {
        "member_id": safe_id,
        "member_label": member_label.strip() or f"{safe_id} (Apple Watch)",
    }
    source_stats: dict[str, dict[str, Any]] = {}
    hw_models: Counter[str] = Counter()
    type_cat: dict[str, dict[str, Any]] = {}

    cum_watch: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    cum_other: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    act_ring: dict[str, dict[str, float | None]] = {}

    hr_day: dict[str, list[float]] = defaultdict(list)
    rhr_day: dict[str, list[float]] = defaultdict(list)
    whr_day: dict[str, list[float]] = defaultdict(list)
    hrv_day: dict[str, list[float]] = defaultdict(list)
    spo2_day: dict[str, list[float]] = defaultdict(list)
    resp_day: dict[str, list[float]] = defaultdict(list)
    wtemp_day: dict[str, list[float]] = defaultdict(list)
    vo2_day: dict[str, list[float]] = defaultdict(list)
    daylight_day: dict[str, float] = defaultdict(float)
    water_day: dict[str, float] = defaultdict(float)
    audio_env_day: dict[str, list[float]] = defaultdict(list)
    audio_hp_day: dict[str, list[float]] = defaultdict(list)

    # Multi-sensor sleep cleaning inputs collected in the SAME single streaming pass
    raw_sleep: list[tuple[datetime, datetime, str, str, bool]] = []
    watch_hr_bins: set[int] = set()
    step_bins: dict[int, float] = defaultdict(float)
    tz_by_night: dict[str, Counter[str]] = defaultdict(Counter)
    export_offset_h = 8.0

    workouts: list[dict[str, Any]] = []
    body_rows: list[tuple[Any, ...]] = []
    event_rows: list[tuple[Any, ...]] = []
    routes_parsed: list[dict[str, Any]] = []
    total_records = 0

    with zipfile.ZipFile(zip_path) as zf:
        for inf in zf.infolist():
            if inf.filename.lower().endswith(".gpx"):
                fn = Path(inf.filename).name
                raw = zf.read(inf)
                (routes_dir / fn).write_bytes(raw)
                routes_parsed.append(parse_gpx_bytes(raw, fn))

        xml_candidates = [
            i for i in zf.infolist() if i.filename.lower().endswith(".xml") and "cda" not in i.filename.lower()
        ]
        if not xml_candidates:
            raise ValueError("No export.xml found inside ZIP")
        xml_info = max(xml_candidates, key=lambda x: x.file_size)

        with zf.open(xml_info) as fh:
            for _, elem in ET.iterparse(fh, events=("end",)):
                tag = elem.tag
                if tag == "ExportDate":
                    ed_val = elem.attrib.get("value", "")
                    profile_meta["export_date"] = ed_val
                    export_offset_h = _parse_export_offset_h(ed_val)
                    elem.clear()
                elif tag == "Me":
                    profile_meta["me"] = dict(elem.attrib)
                    elem.clear()
                elif tag == "ActivitySummary":
                    d = elem.attrib.get("dateComponents", "")
                    if d:
                        def _f(k: str) -> float | None:
                            v = elem.attrib.get(k)
                            try:
                                return float(v) if v not in (None, "") else None
                            except ValueError:
                                return None

                        act_ring[d] = {
                            "active_kcal": _f("activeEnergyBurned"),
                            "move_goal": _f("activeEnergyBurnedGoal"),
                            "exercise_min": _f("appleExerciseTime"),
                            "stand_hrs": _f("appleStandHours"),
                        }
                    elem.clear()
                elif tag == "Workout":
                    a = elem.attrib
                    st = a.get("startDate", "")
                    en = a.get("endDate", "")
                    dur = float(a.get("duration") or 0.0)
                    if a.get("durationUnit", "min") == "s":
                        dur /= 60.0
                    dist_km = kcal = avg_hr = max_hr = None
                    indoor = None
                    for ch in elem:
                        if ch.tag == "WorkoutStatistics":
                            wt = ch.attrib.get("type", "")
                            if "Distance" in wt and ch.attrib.get("sum"):
                                v = float(ch.attrib["sum"])
                                dist_km = v / 1000.0 if ch.attrib.get("unit", "km") == "m" else v
                            elif wt == "HKQuantityTypeIdentifierActiveEnergyBurned" and ch.attrib.get("sum"):
                                v = float(ch.attrib["sum"])
                                kcal = v / 4.184 if ch.attrib.get("unit", "kcal").lower() == "kj" else v
                            elif wt == "HKQuantityTypeIdentifierHeartRate":
                                if ch.attrib.get("average"):
                                    avg_hr = round(float(ch.attrib["average"]), 1)
                                if ch.attrib.get("maximum"):
                                    max_hr = round(float(ch.attrib["maximum"]), 1)
                        elif ch.tag == "MetadataEntry" and ch.attrib.get("key") == "HKIndoorWorkout":
                            indoor = 1 if ch.attrib.get("value") in ("1", "true", "True") else 0
                    if dist_km is None and a.get("totalDistance"):
                        v = float(a["totalDistance"])
                        dist_km = v / 1000.0 if a.get("totalDistanceUnit", "km") == "m" else v
                    if kcal is None and a.get("totalEnergyBurned"):
                        v = float(a["totalEnergyBurned"])
                        kcal = v / 4.184 if a.get("totalEnergyBurnedUnit", "kcal").lower() == "kj" else v
                    workouts.append(
                        {
                            "activity_type": (a.get("workoutActivityType") or "").replace("HKWorkoutActivityType", ""),
                            "start_local": st[:19],
                            "end_local": en[:19],
                            "date": st[:10],
                            "duration_min": round(dur, 1),
                            "distance_km": round(dist_km, 3) if dist_km is not None else None,
                            "energy_kcal": round(kcal, 1) if kcal is not None else None,
                            "avg_hr": avg_hr,
                            "max_hr": max_hr,
                            "source_name": (a.get("sourceName") or "").strip(),
                            "device": (a.get("device") or "")[:120],
                            "indoor": indoor,
                        }
                    )
                    elem.clear()
                elif tag == "Record":
                    total_records += 1
                    a = elem.attrib
                    rtype = a.get("type", "")
                    src = (a.get("sourceName") or "").strip()
                    dev = a.get("device") or ""
                    st_s = a.get("startDate") or ""
                    en_s = a.get("endDate") or ""
                    val_s = a.get("value") or ""
                    unit = a.get("unit") or ""
                    day = st_s[:10]
                    is_w = is_watch_source(src, dev)

                    # Capture official Apple Health per-record IANA timezone metadata (`HKTimeZone`)
                    if len(st_s) >= 13:
                        for ch in elem:
                            if ch.tag == "MetadataEntry" and ch.attrib.get("key") == "HKTimeZone":
                                tzn = (ch.attrib.get("value") or "").strip()
                                if tzn:
                                    hh = int(st_s[11:13])
                                    nd_tz = (
                                        (datetime.strptime(day, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
                                        if hh >= 19
                                        else day
                                    )
                                    tz_by_night[nd_tz][tzn] += 1
                                    tz_by_night[day][tzn] += 1

                    tc = type_cat.get(rtype)
                    if tc is None:
                        type_cat[rtype] = {"count": 1, "first": day, "last": day, "unit": unit, "sources": {src}}
                    else:
                        tc["count"] += 1
                        if day < tc["first"]:
                            tc["first"] = day
                        if day > tc["last"]:
                            tc["last"] = day
                        if len(tc["sources"]) < 8:
                            tc["sources"].add(src)

                    ss = source_stats.get(src)
                    if ss is None:
                        source_stats[src] = {"count": 1, "first": day, "last": day}
                    else:
                        ss["count"] += 1
                        if day < ss["first"]:
                            ss["first"] = day
                        if day > ss["last"]:
                            ss["last"] = day
                    if dev and "hardware:" in dev:
                        m = re.search(r"hardware:([^,>]+)", dev)
                        if m:
                            hw_models[m.group(1).strip()] += 1

                    if rtype in CUM_MAP:
                        try:
                            v = float(val_s)
                        except ValueError:
                            elem.clear()
                            continue
                        k = CUM_MAP[rtype]
                        if k == "dist_km" and unit == "m":
                            v /= 1000.0
                        elif k in ("active_kcal", "basal_kcal") and unit.lower() == "kj":
                            v /= 4.184
                        if is_w:
                            cum_watch[day][k] += v
                        else:
                            cum_other[day][k] += v
                        if rtype == "HKQuantityTypeIdentifierStepCount" and len(st_s) >= 19:
                            step_bins[int(parse_ah_ts(st_s).timestamp()) // 300] += v
                    elif rtype == "HKQuantityTypeIdentifierHeartRate":
                        try:
                            v = float(val_s)
                            if 25 <= v <= 230:
                                hr_day[day].append(v)
                            if is_w and len(st_s) >= 19:
                                watch_hr_bins.add(int(parse_ah_ts(st_s).timestamp()) // 300)
                        except ValueError:
                            pass
                    elif rtype == "HKQuantityTypeIdentifierRestingHeartRate":
                        try:
                            rhr_day[day].append(float(val_s))
                        except ValueError:
                            pass
                    elif rtype == "HKQuantityTypeIdentifierWalkingHeartRateAverage":
                        try:
                            whr_day[day].append(float(val_s))
                        except ValueError:
                            pass
                    elif rtype == "HKQuantityTypeIdentifierHeartRateVariabilitySDNN":
                        try:
                            hrv_day[day].append(float(val_s))
                        except ValueError:
                            pass
                    elif rtype == "HKQuantityTypeIdentifierOxygenSaturation":
                        try:
                            v = float(val_s)
                            spo2_day[day].append(v * 100.0 if v <= 1.05 else v)
                        except ValueError:
                            pass
                    elif rtype == "HKQuantityTypeIdentifierRespiratoryRate":
                        try:
                            resp_day[day].append(float(val_s))
                        except ValueError:
                            pass
                    elif rtype == "HKQuantityTypeIdentifierAppleSleepingWristTemperature":
                        try:
                            wtemp_day[day].append(float(val_s))
                        except ValueError:
                            pass
                    elif rtype == "HKQuantityTypeIdentifierVO2Max":
                        try:
                            vo2_day[day].append(float(val_s))
                        except ValueError:
                            pass
                    elif rtype == "HKQuantityTypeIdentifierTimeInDaylight":
                        try:
                            daylight_day[day] += float(val_s)
                        except ValueError:
                            pass
                    elif rtype == "HKQuantityTypeIdentifierDietaryWater":
                        try:
                            v = float(val_s)
                            water_day[day] += v * 1000.0 if unit.lower() == "l" else v
                        except ValueError:
                            pass
                    elif rtype == "HKQuantityTypeIdentifierEnvironmentalAudioExposure":
                        try:
                            audio_env_day[day].append(float(val_s))
                        except ValueError:
                            pass
                    elif rtype == "HKQuantityTypeIdentifierHeadphoneAudioExposure":
                        try:
                            audio_hp_day[day].append(float(val_s))
                        except ValueError:
                            pass
                    elif rtype == SLEEP_TYPE and len(st_s) >= 19 and len(en_s) >= 19:
                        ds, de = parse_ah_ts(st_s), parse_ah_ts(en_s)
                        if de > ds:
                            val_clean = val_s.replace("HKCategoryValueSleepAnalysis", "")
                            raw_sleep.append((ds, de, val_clean, src, is_w))
                    elif rtype in BODY_TYPES:
                        try:
                            v = float(val_s)
                            mkey = BODY_TYPES[rtype]
                            if mkey == "body_fat_pct" and v <= 1.0:
                                v *= 100.0
                            elif mkey == "height_cm" and unit == "m":
                                v *= 100.0
                            body_rows.append((st_s[:19], day, mkey, round(v, 3), unit, src))
                        except ValueError:
                            pass
                    elif rtype in EVENT_TYPES:
                        event_rows.append(
                            (st_s[:19], en_s[:19], day, rtype.replace("HKCategoryTypeIdentifier", ""), val_s, src)
                        )
                    elem.clear()

    # Multi-sensor sleep cleaning (biological night window: [prev 19:00 .. curr 18:59])
    by_night: dict[str, list[tuple[datetime, datetime, str, str, bool]]] = defaultdict(list)
    for ds, de, val, src, is_w in raw_sleep:
        nd = (ds + timedelta(days=1)).strftime("%Y-%m-%d") if ds.hour >= 19 else ds.strftime("%Y-%m-%d")
        by_night[nd].append((ds, de, val, src, is_w))

    cleaned_sleep_rows: list[tuple[Any, ...]] = []
    for nd in sorted(by_night):
        segs = by_night[nd]
        yr = nd[:4]
        tz_cnt = tz_by_night.get(nd)
        local_tz_name = tz_cnt.most_common(1)[0][0] if tz_cnt else None
        resolved_off = _resolve_iana_offset_h(local_tz_name, nd) if local_tz_name else None
        auto_delta_h = round(resolved_off - export_offset_h, 2) if resolved_off is not None else 0.0
        local_tz_offset_h = resolved_off if resolved_off is not None else export_offset_h

        inbed_ivs = [(s.timestamp(), e.timestamp()) for s, e, v, _, _ in segs if v == "InBed"]
        w_asleep_raw = [(s.timestamp(), e.timestamp(), v) for s, e, v, _, w in segs if w and v.startswith("Asleep")]
        w_awake_raw = [(s.timestamp(), e.timestamp()) for s, e, v, _, w in segs if w and v == "Awake"]
        other_asleep = [(s.timestamp(), e.timestamp()) for s, e, v, _, w in segs if (not w) and v.startswith("Asleep")]
        inbed_raw_m = ivs_min(inbed_ivs)

        if not w_asleep_raw:
            if other_asleep:
                oa = merge_ivs(other_asleep)
                oa_s = datetime.fromtimestamp(oa[0][0]).strftime("%Y-%m-%d %H:%M:%S")
                oa_e = datetime.fromtimestamp(oa[-1][1]).strftime("%Y-%m-%d %H:%M:%S")
                tl_s, _ = _apply_tz_delta(oa_s, nd, rules, auto_delta_h=auto_delta_h)
                tl_e, _ = _apply_tz_delta(oa_e, nd, rules, auto_delta_h=auto_delta_h)
                cleaned_sleep_rows.append(
                    (
                        nd, yr, "non_watch_device", 0, oa_s, oa_e, None, None,
                        inbed_raw_m or None, ivs_min(other_asleep), 0.0, 0.0, 0.0, 0.0, 0.0,
                        None, None, None, None, None, 1, 0.0, 0, None, "Non-Watch sleep record",
                        tl_s, tl_e, local_tz_name, local_tz_offset_h,
                    )
                )
            elif inbed_raw_m >= 60.0:
                ib = merge_ivs(inbed_ivs)
                cleaned_sleep_rows.append(
                    (
                        nd, yr, "inbed_only_no_watch", 0, None, None,
                        datetime.fromtimestamp(ib[0][0]).strftime("%Y-%m-%d %H:%M:%S"),
                        datetime.fromtimestamp(ib[-1][1]).strftime("%Y-%m-%d %H:%M:%S"),
                        inbed_raw_m, None, None, None, None, None, None,
                        None, None, None, None, None, 0, 0.0, 0, None, "iPhone InBed only (Watch off)",
                        None, None, local_tz_name, local_tz_offset_h,
                    )
                )
            continue

        w_all_ivs = merge_ivs([(a, b) for a, b, _ in w_asleep_raw] + w_awake_raw)
        bouts: list[list[tuple[float, float]]] = []
        for iv in w_all_ivs:
            if not bouts or (iv[0] - bouts[-1][-1][1]) / 60.0 > 45.0:
                bouts.append([iv])
            else:
                bouts[-1].append(iv)

        bout_info = []
        for bi in bouts:
            bs, be = bi[0][0], bi[-1][1]
            b_asleep_m = ivs_min([(max(a, bs), min(b, be)) for a, b, _ in w_asleep_raw if b > bs and a < be])
            bout_info.append({"s": bs, "e": be, "asleep_m": b_asleep_m, "dt_s": datetime.fromtimestamp(bs)})

        main_idx = max(range(len(bout_info)), key=lambda i: bout_info[i]["asleep_m"])
        main_b = bout_info[main_idx]
        night_bouts = [main_b]
        nap_min = 0.0
        for i, bi in enumerate(bout_info):
            if i == main_idx:
                continue
            gap_to_main = min(abs(bi["s"] - main_b["e"]), abs(main_b["s"] - bi["e"])) / 60.0
            if gap_to_main <= 180.0 and not (bi["dt_s"].hour >= 14 and gap_to_main > 120.0):
                night_bouts.append(bi)
            else:
                nap_min += bi["asleep_m"]
        night_bouts.sort(key=lambda x: x["s"])

        ep_start, ep_end = night_bouts[0]["s"], night_bouts[-1]["e"]

        def _stage_m(stg_name: str) -> float:
            return ivs_min(
                [(max(a, ep_start), min(b, ep_end)) for a, b, v in w_asleep_raw if v == stg_name and b > ep_start and a < ep_end]
            )

        deep_m = _stage_m("AsleepDeep")
        core_m = _stage_m("AsleepCore")
        rem_m = _stage_m("AsleepREM")
        unspec_m = _stage_m("AsleepUnspecified") + _stage_m("Asleep")
        asleep_tot = ivs_min([(max(a, ep_start), min(b, ep_end)) for a, b, _ in w_asleep_raw if b > ep_start and a < ep_end])
        awake_logged_m = ivs_min([(max(a, ep_start), min(b, ep_end)) for a, b in w_awake_raw if b > ep_start and a < ep_end])
        inter_bout_gap_m = round(
            sum((night_bouts[i]["s"] - night_bouts[i - 1]["e"]) / 60.0 for i in range(1, len(night_bouts))), 1
        )
        waso_tot = round(awake_logged_m + inter_bout_gap_m, 1)
        span_m = round((ep_end - ep_start) / 60.0, 1)

        end_bin = int(ep_end) // 300
        start_bin = int(ep_start) // 300
        hr_after_2h_bins = sum(1 for b in range(end_bin + 1, end_bin + 25) if b in watch_hr_bins)
        first_step_after_m: float | None = None
        first_step_ts: float | None = None
        for db in range(0, 72):
            if step_bins.get(end_bin + db, 0.0) >= 20.0:
                first_step_after_m = round(db * 5.0, 1)
                first_step_ts = (end_bin + db) * 300.0
                break
        pre_quiet_m: float | None = None
        for db in range(1, 49):
            if step_bins.get(start_bin - db, 0.0) >= 15.0:
                pre_quiet_m = round(db * 5.0, 1)
                break

        ib_start_s = ib_end_s = None
        pre_inbed_m: float | None = None
        if inbed_ivs:
            rel_ib = [(a, b) for a, b in merge_ivs(inbed_ivs) if b >= ep_start - 14400 and a <= ep_end + 10800]
            if rel_ib:
                ib_s, ib_e = rel_ib[0][0], rel_ib[-1][1]
                ib_start_s = datetime.fromtimestamp(ib_s).strftime("%Y-%m-%d %H:%M:%S")
                ib_end_s = datetime.fromtimestamp(ib_e).strftime("%Y-%m-%d %H:%M:%S")
                pre_inbed_m = round(max(0.0, (ep_start - ib_s) / 60.0), 1)

        is_truncated = (
            asleep_tot < 360.0
            and hr_after_2h_bins <= 2
            and (first_step_after_m is None or first_step_after_m >= 60.0)
        )
        est_wake_lb_s = None
        if is_truncated:
            qflag = "truncated_watch_off"
            if first_step_ts:
                raw_lb = datetime.fromtimestamp(first_step_ts).strftime("%Y-%m-%d %H:%M:%S")
                est_wake_lb_s, _ = _apply_tz_delta(raw_lb, nd, rules, auto_delta_h=auto_delta_h)
                note = f"手表早停脱表/没电(醒后2h心率仅{hr_after_2h_bins}窗), 首次步数在+{first_step_after_m:.0f}m"
            else:
                note = f"手表早停脱表/没电(醒后2h心率仅{hr_after_2h_bins}窗)"
            post_lying_m = None
        elif asleep_tot < 180.0:
            qflag = "short_fragment"
            post_lying_m = first_step_after_m if (hr_after_2h_bins >= 3 and first_step_after_m is not None) else None
            note = "不足3小时零散片段"
        elif asleep_tot < 300.0 and hr_after_2h_bins >= 3 and (first_step_after_m is not None and first_step_after_m <= 60.0):
            qflag = "true_short_sleep"
            post_lying_m = first_step_after_m
            note = f"全程在腕核实真实短睡(醒后{first_step_after_m:.0f}m即走动)"
        elif len(night_bouts) >= 2:
            qflag = "clean_biphasic"
            post_lying_m = first_step_after_m if (hr_after_2h_bins >= 3 and first_step_after_m is not None) else None
            note = f"两段式睡眠(合并回笼觉, 段间清醒{inter_bout_gap_m:.0f}m)"
        else:
            qflag = "clean_monophasic"
            post_lying_m = first_step_after_m if (hr_after_2h_bins >= 3 and first_step_after_m is not None) else None
            note = "全程在腕完整夜"

        true_eff = round(min(100.0, 100.0 * asleep_tot / max(asleep_tot + waso_tot, 1.0)), 1)
        pre_bed_best = pre_inbed_m if pre_inbed_m is not None else pre_quiet_m
        est_bed_tot = (
            round(min(14 * 60.0, pre_bed_best + span_m + (post_lying_m or 0.0)), 1)
            if (not is_truncated and pre_bed_best is not None)
            else None
        )
        w_start_s = datetime.fromtimestamp(ep_start).strftime("%Y-%m-%d %H:%M:%S")
        w_end_s = datetime.fromtimestamp(ep_end).strftime("%Y-%m-%d %H:%M:%S")
        tl_onset, _ = _apply_tz_delta(w_start_s, nd, rules, auto_delta_h=auto_delta_h)
        tl_wakeup, _ = _apply_tz_delta(w_end_s, nd, rules, auto_delta_h=auto_delta_h)

        cleaned_sleep_rows.append(
            (
                nd, yr, qflag, 1 if (deep_m + core_m + rem_m > 0) else 0,
                w_start_s, w_end_s, ib_start_s, ib_end_s,
                inbed_raw_m or None, asleep_tot, deep_m, core_m, rem_m, unspec_m, waso_tot,
                true_eff, pre_inbed_m, pre_quiet_m, post_lying_m, est_bed_tot,
                len(night_bouts), round(nap_min, 1), hr_after_2h_bins, est_wake_lb_s, note,
                tl_onset, tl_wakeup, local_tz_name, local_tz_offset_h,
            )
        )

    # Persist SQLite vault
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE profile_meta (key TEXT PRIMARY KEY, value_json TEXT NOT NULL);
            CREATE TABLE record_type_catalog (
                record_type TEXT PRIMARY KEY, record_count INTEGER NOT NULL,
                first_date TEXT, last_date TEXT, unit TEXT, sources_json TEXT
            );
            CREATE TABLE daily_summary (
                date TEXT PRIMARY KEY, year INTEGER, steps INTEGER, steps_source TEXT,
                distance_km REAL, active_kcal REAL, basal_kcal REAL, flights_climbed REAL,
                exercise_min REAL, stand_hours REAL, move_goal_kcal REAL,
                resting_hr REAL, walking_hr_avg REAL, hr_min REAL, hr_mean REAL, hr_max REAL,
                hr_samples INTEGER, hrv_sdnn_median_ms REAL, hrv_sdnn_mean_ms REAL, hrv_samples INTEGER,
                spo2_mean_pct REAL, spo2_min_pct REAL, resp_rate_mean REAL, wrist_temp_c REAL,
                vo2max REAL, daylight_min REAL, water_ml REAL, env_audio_db REAL, headphone_audio_db REAL
            );
            CREATE TABLE sleep_nights_cleaned (
                sleep_date TEXT PRIMARY KEY, year TEXT NOT NULL, quality_flag TEXT NOT NULL,
                has_stages INTEGER NOT NULL, watch_onset_local TEXT, watch_wakeup_local TEXT,
                inbed_start_local TEXT, inbed_end_local TEXT, inbed_raw_min REAL,
                true_asleep_min REAL, deep_min REAL, core_min REAL, rem_min REAL,
                unspecified_min REAL, intra_sleep_waso_min REAL, true_efficiency_pct REAL,
                pre_sleep_inbed_min REAL, pre_sleep_quiet_min REAL, post_wake_bed_rest_min REAL,
                est_total_bed_min REAL, sleep_bout_count INTEGER, separate_nap_min REAL,
                hr_after_2h_bins INTEGER, est_wake_lower_bound_local TEXT, audit_note TEXT,
                true_local_onset TEXT, true_local_wakeup TEXT,
                local_tz_name TEXT, local_tz_offset_h REAL
            );
            CREATE TABLE workouts (
                id INTEGER PRIMARY KEY AUTOINCREMENT, activity_type TEXT, date TEXT,
                start_local TEXT, end_local TEXT, duration_min REAL, distance_km REAL,
                energy_kcal REAL, avg_hr REAL, max_hr REAL, source_name TEXT, device TEXT, indoor INTEGER
            );
            CREATE TABLE workout_routes (
                filename TEXT PRIMARY KEY, sha256 TEXT NOT NULL, start_utc TEXT, end_utc TEXT,
                duration_min REAL, distance_km REAL, ascent_m INTEGER, point_count INTEGER,
                start_lat REAL, start_lon REAL, end_lat REAL, end_lon REAL, region TEXT,
                simplified_polyline_json TEXT, detected_sport TEXT, pitch_metrics_json TEXT
            );
            CREATE TABLE body_metrics (
                id INTEGER PRIMARY KEY AUTOINCREMENT, recorded_at TEXT, date TEXT,
                metric TEXT, value REAL, unit TEXT, source_name TEXT
            );
            CREATE TABLE health_events_and_cycle (
                id INTEGER PRIMARY KEY AUTOINCREMENT, start_local TEXT, end_local TEXT,
                date TEXT, event_type TEXT, value TEXT, source_name TEXT
            );
            """
        )

        profile_meta["total_xml_records"] = total_records
        profile_meta["hardware_models"] = dict(hw_models.most_common(12))
        profile_meta["sources"] = {k: v for k, v in sorted(source_stats.items(), key=lambda x: -x[1]["count"])[:20]}
        for k, v in profile_meta.items():
            conn.execute("INSERT INTO profile_meta VALUES (?,?)", (k, json.dumps(v, ensure_ascii=False)))

        for rt, info in sorted(type_cat.items(), key=lambda x: -x[1]["count"]):
            conn.execute(
                "INSERT INTO record_type_catalog VALUES (?,?,?,?,?,?)",
                (rt, info["count"], info["first"], info["last"], info["unit"], json.dumps(sorted(info["sources"]), ensure_ascii=False)),
            )

        all_days = sorted(
            set(cum_watch) | set(cum_other) | set(act_ring) | set(hr_day) | set(rhr_day) | set(hrv_day) | set(spo2_day) | set(vo2_day)
        )
        for d in all_days:
            if len(d) != 10 or not d[:4].isdigit():
                continue
            cw, co, ring = cum_watch.get(d, {}), cum_other.get(d, {}), act_ring.get(d, {})
            if cw.get("steps", 0) > 0:
                steps, steps_src = int(round(cw["steps"])), "watch"
            elif co.get("steps", 0) > 0:
                steps, steps_src = int(round(co["steps"])), "iphone_or_other"
            else:
                steps, steps_src = None, None
            dist_km = round(cw["dist_km"], 3) if cw.get("dist_km", 0) > 0 else (round(co["dist_km"], 3) if co.get("dist_km", 0) > 0 else None)
            active_kcal = ring.get("active_kcal") if ring.get("active_kcal") is not None else (round(cw["active_kcal"], 1) if cw.get("active_kcal", 0) > 0 else None)
            basal_kcal = round(cw["basal_kcal"], 1) if cw.get("basal_kcal", 0) > 0 else (round(co["basal_kcal"], 1) if co.get("basal_kcal", 0) > 0 else None)
            flights = round(cw["flights"], 1) if cw.get("flights", 0) > 0 else (round(co["flights"], 1) if co.get("flights", 0) > 0 else None)
            ex_min = ring.get("exercise_min") if ring.get("exercise_min") is not None else (round(cw["exercise_min"], 1) if cw.get("exercise_min", 0) > 0 else None)
            hrs, rhrs, whrs, hrvs = hr_day.get(d, []), rhr_day.get(d, []), whr_day.get(d, []), hrv_day.get(d, [])
            sp2, rsp, wt, vo2 = spo2_day.get(d, []), resp_day.get(d, []), wtemp_day.get(d, []), vo2_day.get(d, [])
            aenv, ahp = audio_env_day.get(d, []), audio_hp_day.get(d, [])
            conn.execute(
                "INSERT INTO daily_summary VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    d, int(d[:4]), steps, steps_src, dist_km, active_kcal, basal_kcal, flights, ex_min,
                    ring.get("stand_hrs"), ring.get("move_goal"),
                    round(sum(rhrs) / len(rhrs), 1) if rhrs else None,
                    round(sum(whrs) / len(whrs), 1) if whrs else None,
                    round(min(hrs), 1) if hrs else None,
                    round(sum(hrs) / len(hrs), 1) if hrs else None,
                    round(max(hrs), 1) if hrs else None,
                    len(hrs),
                    round(statistics.median(hrvs), 1) if hrvs else None,
                    round(sum(hrvs) / len(hrvs), 1) if hrvs else None,
                    len(hrvs),
                    round(sum(sp2) / len(sp2), 1) if sp2 else None,
                    round(min(sp2), 1) if sp2 else None,
                    round(sum(rsp) / len(rsp), 1) if rsp else None,
                    round(sum(wt) / len(wt), 2) if wt else None,
                    round(sum(vo2) / len(vo2), 1) if vo2 else None,
                    round(daylight_day[d], 1) if d in daylight_day else None,
                    round(water_day[d], 1) if d in water_day else None,
                    round(sum(aenv) / len(aenv), 1) if aenv else None,
                    round(sum(ahp) / len(ahp), 1) if ahp else None,
                ),
            )

        conn.executemany(
            "INSERT INTO sleep_nights_cleaned VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            cleaned_sleep_rows,
        )
        # Auto-reclassify Running/Walking/Other workouts whose matched GPX route is a confined football pitch
        fb_route_ts: list[float] = []
        for rt in routes_parsed:
            if rt.get("detected_sport") == "football" and rt.get("start_utc"):
                try:
                    fb_route_ts.append(datetime.fromisoformat(rt["start_utc"].replace("Z", "+00:00")).timestamp())
                except Exception:
                    pass
        if fb_route_ts:
            tz_sign = "+" if export_offset_h >= 0 else "-"
            tz_hh = int(abs(export_offset_h))
            tz_mm = int(round((abs(export_offset_h) - tz_hh) * 60))
            tz_sfx = f"{tz_sign}{tz_hh:02d}:{tz_mm:02d}"
            for w in workouts:
                if w.get("activity_type") in ("Running", "Walking", "Other", ""):
                    try:
                        wts = datetime.fromisoformat(w["start_local"] + tz_sfx).timestamp()
                        if any(abs(wts - fts) <= 900.0 for fts in fb_route_ts):
                            w["activity_type"] = "Football (Auto-Detected)"
                    except Exception:
                        pass

        conn.executemany(
            "INSERT INTO workouts (activity_type,date,start_local,end_local,duration_min,distance_km,energy_kcal,avg_hr,max_hr,source_name,device,indoor) "
            "VALUES (:activity_type,:date,:start_local,:end_local,:duration_min,:distance_km,:energy_kcal,:avg_hr,:max_hr,:source_name,:device,:indoor)",
            workouts,
        )
        for rt in routes_parsed:
            if rt.get("point_count", 0) <= 0:
                continue
            conn.execute(
                "INSERT INTO workout_routes VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    rt["filename"], rt["sha256"], rt["start_utc"], rt["end_utc"], rt["duration_min"],
                    rt["distance_km"], rt["ascent_m"], rt["point_count"], rt["start_lat"], rt["start_lon"],
                    rt["end_lat"], rt["end_lon"], rt["region"], rt["simplified_polyline_json"],
                    rt.get("detected_sport") or "", rt.get("pitch_metrics_json") or "{}",
                ),
            )
        conn.executemany("INSERT INTO body_metrics (recorded_at,date,metric,value,unit,source_name) VALUES (?,?,?,?,?,?)", body_rows)
        conn.executemany(
            "INSERT INTO health_events_and_cycle (start_local,end_local,date,event_type,value,source_name) VALUES (?,?,?,?,?,?)",
            event_rows,
        )
        conn.commit()
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        conn.close()

    # Write SHA-256 manifest
    manifest_lines: list[str] = []
    for fpath in sorted(out_dir.rglob("*")):
        if fpath.is_file() and fpath.name != "manifest.sha256":
            h = hashlib.sha256(fpath.read_bytes()).hexdigest()
            manifest_lines.append(f"{h}  {fpath.relative_to(out_dir).as_posix()}")
    (out_dir / "manifest.sha256").write_text("\n".join(manifest_lines) + "\n", encoding="utf-8")

    return {
        "ok": integrity == "ok",
        "integrity": integrity,
        "dbPath": str(db_path),
        "totalXmlRecords": total_records,
        "dailySummaryDays": len(all_days),
        "cleanedSleepNights": len(cleaned_sleep_rows),
        "workouts": len(workouts),
        "routes": sum(1 for r in routes_parsed if r.get("point_count", 0) > 0),
        "elapsedSec": round(time.time() - t0, 1),
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Stream-parse Apple Health export.zip into an isolated SQLite vault.")
    ap.add_argument("--zip", required=True, help="Path to Apple Health export.zip / 导出.zip")
    ap.add_argument("--out-dir", required=True, help="Isolated target directory for this member's vault")
    ap.add_argument("--member-id", required=True, help="Short alphanumeric member ID (e.g. owner, member_a)")
    ap.add_argument("--label", default="", help="Display label shown in dashboard")
    ap.add_argument(
        "--tz-rule",
        action="append",
        default=[],
        help="Optional local-clock shift rule YYYY-MM-DD..YYYY-MM-DD:DELTA_HOURS (repeatable)",
    )
    args = ap.parse_args()
    res = build_apple_health_vault(
        Path(args.zip),
        Path(args.out_dir),
        member_id=args.member_id,
        member_label=args.label,
        tz_rules=_parse_tz_rules(args.tz_rule),
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
