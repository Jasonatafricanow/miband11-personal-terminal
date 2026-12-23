"""Unified Geo-Calibration Engine for GPS Trajectory Vault & Field Exploration Sites.

Capabilities (stdlib-only, zero external runtime deps):
1. WGS-84 <-> GCJ-02 coordinate transforms (`is_china_mainland`, `wgs84_to_gcj02`, `gcj02_to_wgs84`)
2. Off-road-aware OSRM geometric map-matching (`snap_track_osrm`) that snaps road segments cleanly
   while preserving raw WGS-84 coordinates on unmapped field/exploration dirt tracks (>60m offset)
3. Semantic place & POI grounding via Gemini API `Grounding with Google Maps` (`tools: [{"google_maps": {}}]`)
   with automatic free OSM Nominatim fallback when `GEMINI_API_KEY` is not yet configured
4. Multi-format field exploration / mine-site importer (`.kml`, `.kmz`, `.gpx`, `.csv`, `.geojson`)
   with automatic DMS/decimal coordinate parsing and spatial cross-matching against all archived GPS tracks
"""

from __future__ import annotations

import csv
import hashlib
import http.client
import io
import json
import logging
import math
import os
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger("miband_sync.geo_calibration")

_PI = math.pi
_A = 6378245.0
_EE = 0.00669342162296594323

DEFAULT_OSRM_BASE_URL = "https://router.project-osrm.org"
DEFAULT_GEMINI_MAPS_MODEL = "gemini-3.5-flash-lite"

_SITE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
MAX_ZIP_ENTRIES = 512
MAX_ZIP_ENTRY_BYTES = 64 * 1024 * 1024
MAX_ZIP_TOTAL_BYTES = 256 * 1024 * 1024
_ZIP_READ_CHUNK_BYTES = 1024 * 1024


def _read_zip_entries_bounded(
    raw_bytes: bytes,
    *,
    suffix: str,
    max_entries: int = MAX_ZIP_ENTRIES,
    max_entry_bytes: int = MAX_ZIP_ENTRY_BYTES,
    max_total_bytes: int = MAX_ZIP_TOTAL_BYTES,
) -> list[tuple[str, bytes]]:
    """Stream-read matching ZIP entries while enforcing strict entry-count and uncompressed-byte caps."""
    entries: list[tuple[str, bytes]] = []
    total_read = 0
    with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
        infos = zf.infolist()
        if len(infos) > max_entries:
            raise ValueError(f"zip_entry_count_exceeded: {len(infos)} entries > max {max_entries}")
        for info in infos:
            if info.is_dir() or not info.filename.lower().endswith(suffix):
                continue
            if info.file_size > max_entry_bytes:
                raise ValueError(f"zip_entry_too_large: {info.filename} exceeds {max_entry_bytes} bytes")
            if total_read + info.file_size > max_total_bytes:
                raise ValueError(f"zip_total_size_exceeded: archive exceeds {max_total_bytes} bytes")
            buf = bytearray()
            entry_read = 0
            with zf.open(info, "r") as src:
                while True:
                    chunk = src.read(_ZIP_READ_CHUNK_BYTES)
                    if not chunk:
                        break
                    entry_read += len(chunk)
                    total_read += len(chunk)
                    if entry_read > max_entry_bytes:
                        raise ValueError(f"zip_entry_too_large: {info.filename} exceeds {max_entry_bytes} bytes")
                    if total_read > max_total_bytes:
                        raise ValueError(f"zip_total_size_exceeded: archive exceeds {max_total_bytes} bytes")
                    buf.extend(chunk)
            entries.append((info.filename, bytes(buf)))
    return entries


# ---------------------------------------------------------------------------
# 1. Geodesy & Coordinate Transforms (WGS-84 <-> GCJ-02)
# ---------------------------------------------------------------------------


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r * math.asin(min(1.0, math.sqrt(max(0.0, a))))


def is_china_mainland(lat: float, lon: float) -> bool:
    """Rough bounding box for China mainland GCJ-02 obfuscation zone."""
    return 18.0 <= lat <= 54.0 and 73.0 <= lon <= 135.5


def guess_region(lat: float, lon: float) -> str:
    if is_china_mainland(lat, lon):
        return "china_mainland"
    if -27.5 <= lat <= -10.0 and 30.0 <= lon <= 41.5:
        return "mozambique"
    if -35.0 <= lat <= -22.0 and 16.0 <= lon <= 33.0:
        return "southern_africa"
    return "other"


def _transform_lat(x: float, y: float) -> float:
    ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * _PI) + 20.0 * math.sin(2.0 * x * _PI)) * 2.0 / 3.0
    ret += (20.0 * math.sin(y * _PI) + 40.0 * math.sin(y / 3.0 * _PI)) * 2.0 / 3.0
    ret += (160.0 * math.sin(y / 12.0 * _PI) + 320.0 * math.sin(y * _PI / 30.0)) * 2.0 / 3.0
    return ret


def _transform_lon(x: float, y: float) -> float:
    ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * _PI) + 20.0 * math.sin(2.0 * x * _PI)) * 2.0 / 3.0
    ret += (20.0 * math.sin(x * _PI) + 40.0 * math.sin(x / 3.0 * _PI)) * 2.0 / 3.0
    ret += (150.0 * math.sin(x / 12.0 * _PI) + 300.0 * math.sin(x / 30.0 * _PI)) * 2.0 / 3.0
    return ret


def wgs84_to_gcj02(lat: float, lon: float) -> tuple[float, float]:
    """Convert WGS-84 to GCJ-02 (no-op outside China mainland)."""
    if not is_china_mainland(lat, lon):
        return (lat, lon)
    dlat = _transform_lat(lon - 105.0, lat - 35.0)
    dlon = _transform_lon(lon - 105.0, lat - 35.0)
    rad_lat = lat / 180.0 * _PI
    magic = math.sin(rad_lat)
    magic = 1.0 - _EE * magic * magic
    sqrt_magic = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((_A * (1.0 - _EE)) / (magic * sqrt_magic) * _PI)
    dlon = (dlon * 180.0) / (_A / sqrt_magic * math.cos(rad_lat) * _PI)
    return (round(lat + dlat, 6), round(lon + dlon, 6))


def gcj02_to_wgs84(lat: float, lon: float) -> tuple[float, float]:
    """Iterative inverse conversion GCJ-02 -> WGS-84 (accurate to <0.5m)."""
    if not is_china_mainland(lat, lon):
        return (lat, lon)
    w_lat, w_lon = lat, lon
    for _ in range(4):
        g_lat, g_lon = wgs84_to_gcj02(w_lat, w_lon)
        w_lat += lat - g_lat
        w_lon += lon - g_lon
    return (round(w_lat, 6), round(w_lon, 6))


def parse_coord_value(raw: Any) -> float | None:
    """Parse decimal degrees (`-15.0000`) OR DMS (`15°00'00.0"S`, `S15 00.0`, `35d00'00"E`)."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        v = float(raw)
        return v if math.isfinite(v) else None
    s = str(raw).strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        pass
    upper = s.upper()
    sign = -1.0 if any(c in upper for c in ("S", "W", "南", "西")) or s.startswith("-") else 1.0
    nums = re.findall(r"\d+(?:\.\d+)?", s)
    if not nums:
        return None
    deg = float(nums[0])
    mins = float(nums[1]) if len(nums) >= 2 else 0.0
    secs = float(nums[2]) if len(nums) >= 3 else 0.0
    val = sign * (deg + mins / 60.0 + secs / 3600.0)
    return round(val, 6) if -180.0 <= val <= 180.0 else None


# ---------------------------------------------------------------------------
# 2. Vault SQLite Schema & Query Helpers
# ---------------------------------------------------------------------------


def resolve_vault_dir(archive_dir: Path) -> Path:
    return Path(archive_dir) / "gps_tracks_vault"


def ensure_vault_schema(vault_dir: Path) -> Path:
    """Create/migrate `tracks.db` schema safely without losing archived tracks."""
    vault_dir = Path(vault_dir)
    vault_dir.mkdir(parents=True, exist_ok=True)
    db_path = vault_dir / "tracks.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS tracks (
                track_id TEXT PRIMARY KEY,
                sha256 TEXT NOT NULL UNIQUE,
                source TEXT NOT NULL,
                orig_filename TEXT NOT NULL,
                start_utc TEXT,
                end_utc TEXT,
                year INTEGER,
                sport TEXT,
                category TEXT,
                duration_min REAL,
                distance_km REAL,
                ascent_m INTEGER,
                avg_hr INTEGER,
                max_hr INTEGER,
                point_count INTEGER,
                start_lat REAL,
                start_lon REAL,
                end_lat REAL,
                end_lon REAL,
                min_lat REAL,
                max_lat REAL,
                min_lon REAL,
                max_lon REAL,
                region TEXT,
                needs_gcj02 INTEGER,
                gpx_rel_path TEXT,
                simplified_polyline_json TEXT,
                place_calibration_json TEXT
            );
            CREATE TABLE IF NOT EXISTS stay_point_clusters (
                cluster_id INTEGER PRIMARY KEY AUTOINCREMENT,
                center_lat REAL NOT NULL,
                center_lon REAL NOT NULL,
                region TEXT NOT NULL,
                needs_gcj02 INTEGER NOT NULL,
                visit_count INTEGER NOT NULL,
                first_seen_utc TEXT,
                last_seen_utc TEXT,
                sample_track_ids_json TEXT,
                gemini_place_name TEXT,
                gemini_place_type TEXT,
                gemini_maps_uri TEXT,
                calibrated_at_utc TEXT
            );
            CREATE TABLE IF NOT EXISTS mine_sites (
                site_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                region TEXT NOT NULL,
                lat REAL NOT NULL,
                lon REAL NOT NULL,
                mineral_type TEXT,
                license_no TEXT,
                grade_notes TEXT,
                source_file TEXT,
                status TEXT NOT NULL DEFAULT 'prospect',
                matched_track_count INTEGER NOT NULL DEFAULT 0,
                matched_visits_json TEXT,
                gemini_context_json TEXT,
                created_at_utc TEXT NOT NULL,
                updated_at_utc TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_mine_region ON mine_sites(region);
            """
        )
        # Idempotent column migrations on existing tables
        track_cols = {r[1] for r in conn.execute("PRAGMA table_info(tracks)")}
        for col_def in (
            ("osrm_snapped_json", "TEXT"),
            ("osrm_stats_json", "TEXT"),
            ("matched_mine_sites_json", "TEXT"),
        ):
            if col_def[0] not in track_cols:
                conn.execute(f"ALTER TABLE tracks ADD COLUMN {col_def[0]} {col_def[1]}")

        cluster_cols = {r[1] for r in conn.execute("PRAGMA table_info(stay_point_clusters)")}
        for col_def in (
            ("custom_label", "TEXT"),
            ("site_category", "TEXT"),
            ("notes", "TEXT"),
            ("osm_address", "TEXT"),
            ("calibration_provider", "TEXT"),
        ):
            if col_def[0] not in cluster_cols:
                conn.execute(f"ALTER TABLE stay_point_clusters ADD COLUMN {col_def[0]} {col_def[1]}")

        mine_cols = {r[1] for r in conn.execute("PRAGMA table_info(mine_sites)")}
        if "polygon_json" not in mine_cols:
            conn.execute("ALTER TABLE mine_sites ADD COLUMN polygon_json TEXT")
        conn.commit()
    finally:
        conn.close()
    return db_path


# ---------------------------------------------------------------------------
# 3. Off-Road-Aware OSRM Geometric Map-Matching
# ---------------------------------------------------------------------------


def _read_gpx_points(gpx_path: Path) -> list[tuple[int, float, float]]:
    """Read `(ts_unix, lat, lon)` tuples from a GPX file."""
    root = ET.parse(gpx_path).getroot()
    pts: list[tuple[int, float, float]] = []
    for elem in root.iter():
        if elem.tag.endswith("trkpt"):
            try:
                lat = float(elem.attrib["lat"])
                lon = float(elem.attrib["lon"])
            except (KeyError, ValueError):
                continue
            ts_u = 0
            for ch in elem:
                if ch.tag.endswith("time") and ch.text:
                    try:
                        ts_u = int(datetime.fromisoformat(ch.text.strip().replace("Z", "+00:00")).timestamp())
                    except ValueError:
                        pass
                    break
            pts.append((ts_u, lat, lon))
    return pts


def _downsample_for_osrm(pts: list[tuple[int, float, float]], min_step_m: float = 20.0, max_pts: int = 320) -> list[tuple[int, float, float]]:
    if len(pts) <= 2:
        return list(pts)
    kept = [pts[0]]
    for p in pts[1:-1]:
        if haversine_m(kept[-1][1], kept[-1][2], p[1], p[2]) >= min_step_m:
            kept.append(p)
    kept.append(pts[-1])
    if len(kept) > max_pts:
        step = len(kept) / float(max_pts)
        kept = [kept[int(i * step)] for i in range(max_pts - 1)] + [kept[-1]]
    return kept


def snap_points_osrm(
    pts: list[tuple[int, float, float]],
    *,
    profile: str = "driving",
    osrm_base_url: str = DEFAULT_OSRM_BASE_URL,
    off_road_threshold_m: float = 60.0,
    timeout_sec: float = 12.0,
    http_get_fn: Any = None,
) -> dict[str, Any]:
    """Snap GPS points onto OSM road topology via OSRM `/match`, preserving raw GPS on off-road segments.

    Crucial for field/mineral prospecting tracks: unmapped dirt roads / mine-site approaches
    (OSRM unmatched or snap distance > `off_road_threshold_m`) are NEVER snapped onto a distant
    highway; instead they stay at raw WGS-84 coordinates and are surfaced in `offRoadSegments`.
    """
    sampled = _downsample_for_osrm(pts, min_step_m=20.0, max_pts=240)
    if len(sampled) < 2:
        return {"ok": False, "error": "too_few_points"}

    prof = profile if profile in ("driving", "cycling", "foot") else "driving"
    base = osrm_base_url.rstrip("/")

    # Chunk into overlapping slices <= 75 points (OSRM public limit = 100)
    chunk_size = 75
    fused_coords: list[list[float]] = []
    off_road_segments: list[list[list[float]]] = []
    cur_off_road: list[list[float]] = []
    matched_pts = 0
    off_road_pts = 0
    total_pts = 0
    snap_distances: list[float] = []

    idx = 0
    while idx < len(sampled):
        chunk = sampled[idx : idx + chunk_size]
        if len(chunk) < 2:
            break
        coord_str = ";".join(f"{lon:.6f},{lat:.6f}" for _, lat, lon in chunk)
        params = "overview=full&geometries=geojson&gaps=split&tidy=false"
        # Only attach timestamps if strictly increasing
        ts_list = [t for t, _, _ in chunk]
        if all(t > 0 for t in ts_list) and all(ts_list[i] > ts_list[i - 1] for i in range(1, len(ts_list))):
            params += "&timestamps=" + ";".join(str(t) for t in ts_list)
        url = f"{base}/match/v1/{prof}/{coord_str}?{params}"

        if http_get_fn is not None:
            data = http_get_fn(url)
        else:
            req = urllib.request.Request(url, headers={"User-Agent": "miband11-personal-terminal/2.2"})
            try:
                with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                # OSRM returns HTTP 400 with code=NoMatch/NoSegment when a chunk lies entirely
                # off the OSM road network (e.g. remote field/mine dirt tracks) -> preserve raw GPS!
                err_body = ""
                try:
                    err_body = exc.read().decode("utf-8", errors="ignore")
                except (OSError, UnicodeDecodeError):
                    pass
                if exc.code == 400 and any(k in err_body for k in ("NoMatch", "NoSegment", "InvalidValue", "TooBig")):
                    data = {"code": "NoMatch", "tracepoints": None}
                else:
                    raise

        tracepoints = data.get("tracepoints") if isinstance(data, dict) else None
        if not isinstance(tracepoints, list) or len(tracepoints) != len(chunk):
            # Fallback: preserve raw chunk as off-road
            for _, lat, lon in chunk:
                pt_ll = [round(lat, 6), round(lon, 6)]
                fused_coords.append(pt_ll)
                cur_off_road.append(pt_ll)
                off_road_pts += 1
                total_pts += 1
        else:
            for (_raw_ts, raw_lat, raw_lon), tp in zip(chunk, tracepoints, strict=False):
                total_pts += 1
                if tp is None or not isinstance(tp, dict) or not tp.get("location"):
                    # Unmapped off-road segment -> keep exact raw WGS-84!
                    pt_ll = [round(raw_lat, 6), round(raw_lon, 6)]
                    fused_coords.append(pt_ll)
                    cur_off_road.append(pt_ll)
                    off_road_pts += 1
                else:
                    snapped_lon, snapped_lat = float(tp["location"][0]), float(tp["location"][1])
                    dist_m = float(tp.get("distance") if tp.get("distance") is not None else haversine_m(raw_lat, raw_lon, snapped_lat, snapped_lon))
                    if dist_m > off_road_threshold_m:
                        pt_ll = [round(raw_lat, 6), round(raw_lon, 6)]
                        fused_coords.append(pt_ll)
                        cur_off_road.append(pt_ll)
                        off_road_pts += 1
                    else:
                        if len(cur_off_road) >= 2:
                            off_road_segments.append(cur_off_road)
                        cur_off_road = []
                        fused_coords.append([round(snapped_lat, 6), round(snapped_lon, 6)])
                        matched_pts += 1
                        snap_distances.append(dist_m)
        idx += chunk_size - 1
        if idx + 1 >= len(sampled):
            break

    if len(cur_off_road) >= 2:
        off_road_segments.append(cur_off_road)

    raw_km = sum(haversine_m(sampled[i - 1][1], sampled[i - 1][2], sampled[i][1], sampled[i][2]) for i in range(1, len(sampled))) / 1000.0
    snapped_km = sum(haversine_m(fused_coords[i - 1][0], fused_coords[i - 1][1], fused_coords[i][0], fused_coords[i][1]) for i in range(1, len(fused_coords))) / 1000.0
    matched_ratio = round(100.0 * matched_pts / max(1, total_pts), 1)
    off_road_ratio = round(100.0 * off_road_pts / max(1, total_pts), 1)
    median_offset = round(sorted(snap_distances)[len(snap_distances) // 2], 1) if snap_distances else None

    return {
        "ok": True,
        "profile": prof,
        "totalSampledPts": total_pts,
        "matchedPts": matched_pts,
        "offRoadPts": off_road_pts,
        "matchedPct": matched_ratio,
        "offRoadPct": off_road_ratio,
        "medianSnapOffsetM": median_offset,
        "rawKm": round(raw_km, 3),
        "snappedKm": round(snapped_km, 3),
        "snappedPolyline": fused_coords,
        "offRoadSegments": off_road_segments,
        "offRoadThresholdM": off_road_threshold_m,
    }


def snap_vault_track_osrm(
    vault_dir: Path,
    track_id: str,
    *,
    osrm_base_url: str = DEFAULT_OSRM_BASE_URL,
    off_road_threshold_m: float = 60.0,
    http_get_fn: Any = None,
) -> dict[str, Any]:
    """Run off-road-aware OSRM map-matching for a track in `tracks.db` and persist the result."""
    db_path = ensure_vault_schema(vault_dir)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM tracks WHERE track_id = ?", (track_id,)).fetchone()
        if row is None:
            return {"ok": False, "error": "track_not_found", "trackId": track_id}
        gpx_rel = str(row["gpx_rel_path"] or "")
        gpx_abs = Path(vault_dir) / gpx_rel
        if not gpx_abs.is_file():
            return {"ok": False, "error": "gpx_missing", "trackId": track_id}
        pts = _read_gpx_points(gpx_abs)
        sport = str(row["sport"] or "").lower()
        cat = str(row["category"] or "").lower()
        if cat == "travel_drive":
            prof = "driving"
        elif sport in ("cycling",):
            prof = "cycling"
        elif sport in ("walking", "running", "hiking"):
            prof = "foot"
        else:
            prof = "driving"
        res = snap_points_osrm(
            pts,
            profile=prof,
            osrm_base_url=osrm_base_url,
            off_road_threshold_m=off_road_threshold_m,
            http_get_fn=http_get_fn,
        )
        if not res.get("ok"):
            return res
        stats = {k: v for k, v in res.items() if k not in ("snappedPolyline", "offRoadSegments")}
        payload = {
            "snappedPolyline": res["snappedPolyline"],
            "offRoadSegments": res["offRoadSegments"],
        }
        conn.execute(
            "UPDATE tracks SET osrm_snapped_json = ?, osrm_stats_json = ? WHERE track_id = ?",
            (json.dumps(payload), json.dumps(stats, ensure_ascii=False), track_id),
        )
        conn.commit()
        return {"ok": True, "trackId": track_id, "stats": stats, **payload}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 4. Semantic Place Grounding (Gemini API Google Maps + OSM Nominatim Fallback)
# ---------------------------------------------------------------------------


def calibrate_coord_gemini_maps(
    lat: float,
    lon: float,
    *,
    api_key: str,
    model: str = DEFAULT_GEMINI_MAPS_MODEL,
    context_hint: str = "",
    timeout_sec: float = 20.0,
    http_post_fn: Any = None,
) -> dict[str, Any]:
    """Ground a `(lat, lon)` point via Gemini API `Grounding with Google Maps` tool."""
    key = (api_key or "").strip()
    if not key:
        return {"ok": False, "error": "gemini_api_key_missing"}
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{urllib.parse.quote(model)}:generateContent?key={urllib.parse.quote(key)}"
    prompt = (
        f"请利用 Google Maps 查询坐标 ({lat:.6f}, {lon:.6f}) 所在位置或最近 500 米内的真实地点、城镇、行政区、道路或矿区/地标。"
        + (f"背景线索：{context_hint}。" if context_hint else "")
        + "请严格返回简洁 JSON（不要 markdown 代码块）："
        '{"place_name":"最贴切中文/当地地名","place_type":"residence|work|mine_field|town|restaurant|sports|transit|landmark|other","province_city":"省/市或莫桑比克省份城镇","summary":"不超过40字的位置与周边道路/地形说明"}'
    )
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "tools": [{"googleMaps": {}}],
        "toolConfig": {
            "retrievalConfig": {
                "latLng": {"latitude": float(lat), "longitude": float(lon)},
            }
        },
    }
    if http_post_fn is not None:
        raw_resp = http_post_fn(url, body)
    else:
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            raw_resp = json.loads(resp.read().decode("utf-8"))

    cand = ((raw_resp.get("candidates") or [{}])[0]) if isinstance(raw_resp, dict) else {}
    parts = ((cand.get("content") or {}).get("parts") or [])
    text = "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict)).strip()
    clean = text
    if clean.startswith("```"):
        clean = re.sub(r"^```(?:json)?\s*|\s*```$", "", clean, flags=re.IGNORECASE).strip()
    parsed: dict[str, Any] = {}
    try:
        obj = json.loads(clean)
        if isinstance(obj, dict):
            parsed = obj
    except (json.JSONDecodeError, TypeError):
        parsed = {"place_name": clean[:60], "place_type": "other", "summary": clean[:120]}

    # Extract Google Maps grounding chunks (URI + official title)
    gmeta = cand.get("groundingMetadata") or {}
    chunks = gmeta.get("groundingChunks") or []
    maps_refs: list[dict[str, str]] = []
    for ch in chunks:
        if isinstance(ch, dict) and isinstance(ch.get("maps"), dict):
            m = ch["maps"]
            maps_refs.append(
                {
                    "title": str(m.get("title") or ""),
                    "uri": str(m.get("uri") or ""),
                    "placeId": str(m.get("placeId") or ""),
                }
            )
    best_name = str(parsed.get("place_name") or (maps_refs[0]["title"] if maps_refs else "") or f"{lat:.4f},{lon:.4f}")
    best_uri = maps_refs[0]["uri"] if maps_refs else f"https://www.google.com/maps/search/?api=1&query={lat:.6f},{lon:.6f}"
    return {
        "ok": True,
        "provider": "gemini_google_maps",
        "model": model,
        "placeName": best_name[:80],
        "placeType": str(parsed.get("place_type") or "other")[:32],
        "provinceCity": str(parsed.get("province_city") or "")[:80],
        "summary": str(parsed.get("summary") or "")[:180],
        "mapsUri": best_uri,
        "groundingMaps": maps_refs[:5],
    }


def calibrate_coord_osm_nominatim(
    lat: float,
    lon: float,
    *,
    timeout_sec: float = 10.0,
    http_get_fn: Any = None,
) -> dict[str, Any]:
    """Zero-key OpenStreetMap Nominatim reverse geocoding (polite 1 req/sec rate limit)."""
    url = (
        f"https://nominatim.openstreetmap.org/reverse?format=jsonv2"
        f"&lat={lat:.6f}&lon={lon:.6f}&zoom=16&accept-language=zh-CN,en"
    )
    if http_get_fn is not None:
        data = http_get_fn(url)
    else:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "miband11-personal-terminal/2.2 (personal-health-vault)"},
        )
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            data = json.loads(resp.read().decode("utf-8"))

    addr = data.get("address") if isinstance(data, dict) else {}
    if not isinstance(addr, dict):
        addr = {}
    name = str(data.get("name") or "").strip() if isinstance(data, dict) else ""
    road = str(addr.get("road") or addr.get("suburb") or addr.get("neighbourhood") or "").strip()
    town = str(addr.get("city") or addr.get("town") or addr.get("village") or addr.get("county") or addr.get("state_district") or "").strip()
    state = str(addr.get("state") or addr.get("province") or "").strip()
    country = str(addr.get("country") or "").strip()

    parts = [p for p in dict.fromkeys([state, town, name or road]) if p]
    place_name = " · ".join(parts[:3]) if parts else str(data.get("display_name") or f"{lat:.4f},{lon:.4f}")[:64]
    category = str(data.get("category") or data.get("type") or "place") if isinstance(data, dict) else "place"
    return {
        "ok": True,
        "provider": "osm_nominatim",
        "placeName": place_name[:80],
        "placeType": category[:32],
        "provinceCity": " / ".join(p for p in [country, state, town] if p)[:80],
        "summary": str(data.get("display_name") or "")[:180],
        "mapsUri": f"https://www.google.com/maps/search/?api=1&query={lat:.6f},{lon:.6f}",
    }


def enrich_grounded_place_with_gemini(
    lat: float,
    lon: float,
    *,
    osm_result: dict[str, Any],
    nearby_mines: list[dict[str, Any]],
    api_key: str,
    model: str = DEFAULT_GEMINI_MAPS_MODEL,
    context_hint: str = "",
    timeout_sec: float = 20.0,
    http_post_fn: Any = None,
) -> dict[str, Any]:
    """Synthesize a concise, grounded Chinese place label & mineral-belt context using free-tier Gemini.

    NEVER asks Gemini to guess coordinates from scratch; strictly feeds verified OSM Nominatim
    addresses plus spatially matched public/custom `mine_sites` so output stays zero-hallucination.
    """
    key = (api_key or "").strip()
    if not key:
        return {"ok": False, "error": "gemini_api_key_missing"}
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{urllib.parse.quote(model)}:generateContent?key={urllib.parse.quote(key)}"
    mines_brief = "; ".join(
        f"{m['name']}({m.get('mineral') or '矿点'}, 距{m['distKm']:.1f}km)"
        for m in nearby_mines[:3]
    ) or "15km内无已知公开矿点"
    prompt = (
        "你是严谨的野外地理与矿产轨迹标定助手。禁止编造任何未提供的地名或坐标。\n"
        f"核实坐标: ({lat:.5f}, {lon:.5f})\n"
        f"OSM 逆地理核实地址: {osm_result.get('summary') or osm_result.get('placeName')}\n"
        f"空间匹配最近公开/自定义矿点: {mines_brief}\n"
        + (f"轨迹驻留信息: {context_hint}\n" if context_hint else "")
        + "请严格基于上述已核实信息返回简洁 JSON（无 markdown 代码块）："
        '{"place_name":"简明中文地名(如 省·城镇/矿区，<=24字)","place_type":"mine_field|town|city_hub|port|border|camp|coastal|other","summary":"一句话说明城镇方位与周边矿带关系(<=45字)"}'
    )
    body = {"contents": [{"parts": [{"text": prompt}]}]}
    if http_post_fn is not None:
        raw_resp = http_post_fn(url, body)
    else:
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            raw_resp = json.loads(resp.read().decode("utf-8"))

    cand = ((raw_resp.get("candidates") or [{}])[0]) if isinstance(raw_resp, dict) else {}
    parts = ((cand.get("content") or {}).get("parts") or [])
    text = "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict)).strip()
    clean = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE).strip() if text.startswith("```") else text
    parsed: dict[str, Any] = {}
    try:
        obj = json.loads(clean)
        if isinstance(obj, dict):
            parsed = obj
    except (json.JSONDecodeError, TypeError):
        parsed = {}
    place_name = str(parsed.get("place_name") or osm_result.get("placeName") or f"{lat:.4f},{lon:.4f}")[:80]
    place_type = str(parsed.get("place_type") or osm_result.get("placeType") or "place")[:32]
    summary = str(parsed.get("summary") or osm_result.get("summary") or "")[:180]
    return {
        "ok": True,
        "provider": "osm+gemini_free",
        "model": model,
        "placeName": place_name,
        "placeType": place_type,
        "provinceCity": str(osm_result.get("provinceCity") or "")[:80],
        "summary": summary,
        "osmAddress": str(osm_result.get("summary") or "")[:180],
        "mapsUri": str(osm_result.get("mapsUri") or f"https://www.google.com/maps/search/?api=1&query={lat:.6f},{lon:.6f}"),
    }


def batch_calibrate_clusters(
    vault_dir: Path,
    *,
    cluster_ids: list[int] | None = None,
    min_visits: int = 3,
    region: str = "",
    provider: str = "auto",
    gemini_api_key: str = "",
    gemini_model: str = "",
    max_items: int = 40,
    force: bool = False,
    sleep_sec: float = 1.05,
    http_get_fn: Any = None,
    http_post_fn: Any = None,
) -> dict[str, Any]:
    """Calibrate stay-point clusters with Gemini Google Maps (paid), OSM+Gemini Free hybrid, or OSM."""
    db_path = ensure_vault_schema(vault_dir)
    key = (gemini_api_key or os.getenv("MIBAND_GEMINI_API_KEY") or os.getenv("GEMINI_API_KEY") or "").strip()
    eff_model = (gemini_model or os.getenv("MIBAND_GEMINI_MODEL") or DEFAULT_GEMINI_MAPS_MODEL).strip()
    eff_provider = "gemini" if (provider == "gemini" or (provider == "auto" and bool(key))) else "osm"
    if eff_provider == "gemini" and not key:
        return {"ok": False, "error": "gemini_api_key_missing", "hint": "请在 NAS .env 中设置 GEMINI_API_KEY 后重试，或使用 provider=osm"}

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    updated: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    maps_grounding_blocked = False
    try:
        all_mines = [
            {"name": r["name"], "mineral": r["mineral_type"] or "", "lat": float(r["lat"]), "lon": float(r["lon"])}
            for r in conn.execute("SELECT name, mineral_type, lat, lon FROM mine_sites")
        ]
        if cluster_ids:
            qmarks = ",".join("?" for _ in cluster_ids)
            rows = conn.execute(
                f"SELECT * FROM stay_point_clusters WHERE cluster_id IN ({qmarks}) ORDER BY visit_count DESC",
                tuple(int(i) for i in cluster_ids),
            ).fetchall()
        else:
            clauses = ["visit_count >= ?"]
            args: list[Any] = [int(min_visits)]
            if region:
                clauses.append("region = ?")
                args.append(region)
            if not force:
                if eff_provider == "gemini":
                    clauses.append(
                        "(calibration_provider IS NULL OR calibration_provider NOT IN ('gemini_google_maps', 'osm+gemini_free'))"
                    )
                else:
                    clauses.append("(gemini_place_name IS NULL OR gemini_place_name = '')")
            rows = conn.execute(
                f"SELECT * FROM stay_point_clusters WHERE {' AND '.join(clauses)} ORDER BY visit_count DESC LIMIT ?",
                tuple(args + [int(max_items)]),
            ).fetchall()

        for idx, r in enumerate(rows):
            cid = int(r["cluster_id"])
            lat, lon = float(r["center_lat"]), float(r["center_lon"])
            reg = str(r["region"] or "")
            hint = f"区域:{reg}, 历史驻留{r['visit_count']}次({str(r['first_seen_utc'] or '')[:10]}..{str(r['last_seen_utc'] or '')[:10]})"
            nearby_mines = sorted(
                (
                    {"name": m["name"], "mineral": m["mineral"], "distKm": haversine_m(lat, lon, m["lat"], m["lon"]) / 1000.0}
                    for m in all_mines
                ),
                key=lambda x: x["distKm"],
            )
            nearby_mines = [m for m in nearby_mines if m["distKm"] <= 20.0][:3]
            try:
                res: dict[str, Any] | None = None
                if eff_provider == "gemini" and not maps_grounding_blocked:
                    try:
                        res = calibrate_coord_gemini_maps(
                            lat, lon, api_key=key, model=eff_model, context_hint=hint, http_post_fn=http_post_fn
                        )
                    except urllib.error.HTTPError as he:
                        if he.code in (400, 403, 404, 429):
                            # Free-tier key lacks Google Maps Grounding quota -> switch to grounded OSM + Gemini Free!
                            maps_grounding_blocked = True
                            logger.info("Gemini googleMaps tool returned HTTP %s; switching to OSM + Gemini Free hybrid", he.code)
                        else:
                            raise
                if res is None:
                    # Ground first via OSM Nominatim (reuse cached osm_address if already fetched!)
                    cached_osm_addr = str(r["osm_address"] or "").strip()
                    cached_name = str(r["gemini_place_name"] or "").strip()
                    if cached_osm_addr and eff_provider == "gemini":
                        osm_res = {
                            "ok": True,
                            "provider": "osm_nominatim",
                            "placeName": cached_name or cached_osm_addr[:64],
                            "placeType": str(r["gemini_place_type"] or "place"),
                            "provinceCity": "",
                            "summary": cached_osm_addr,
                            "mapsUri": str(r["gemini_maps_uri"] or f"https://www.google.com/maps/search/?api=1&query={lat:.6f},{lon:.6f}"),
                        }
                    else:
                        osm_res = calibrate_coord_osm_nominatim(lat, lon, http_get_fn=http_get_fn)
                    if eff_provider == "gemini" and key:
                        try:
                            res = enrich_grounded_place_with_gemini(
                                lat,
                                lon,
                                osm_result=osm_res,
                                nearby_mines=nearby_mines,
                                api_key=key,
                                model=eff_model,
                                context_hint=hint,
                                http_post_fn=http_post_fn,
                            )
                        except (
                            OSError,
                            http.client.HTTPException,
                            urllib.error.URLError,
                            json.JSONDecodeError,
                            ValueError,
                            KeyError,
                            TypeError,
                            RuntimeError,
                        ) as gexc:
                            logger.warning("Gemini free enrichment fallback to OSM for cluster %s: %s", cid, gexc)
                            res = osm_res
                    else:
                        res = osm_res

                if res and res.get("ok"):
                    osm_addr_to_save = res.get("osmAddress") or (res.get("summary") if res.get("provider") == "osm_nominatim" else None)
                    note_to_save = res.get("summary") if res.get("provider") in ("gemini_google_maps", "osm+gemini_free") else None
                    conn.execute(
                        """
                        UPDATE stay_point_clusters
                        SET gemini_place_name = ?, gemini_place_type = ?, gemini_maps_uri = ?,
                            osm_address = COALESCE(?, osm_address),
                            notes = CASE WHEN (notes IS NULL OR notes = '') AND ? IS NOT NULL THEN ? ELSE notes END,
                            calibration_provider = ?, calibrated_at_utc = ?
                        WHERE cluster_id = ?
                        """,
                        (
                            res["placeName"],
                            res["placeType"],
                            res["mapsUri"],
                            osm_addr_to_save,
                            note_to_save,
                            note_to_save,
                            res["provider"],
                            now_utc,
                            cid,
                        ),
                    )
                    conn.commit()
                    updated.append({"clusterId": cid, "region": reg, "visits": r["visit_count"], **res})
                else:
                    errors.append({"clusterId": cid, "error": (res or {}).get("error")})
            except (
                OSError,
                sqlite3.Error,
                http.client.HTTPException,
                urllib.error.URLError,
                json.JSONDecodeError,
                ValueError,
                KeyError,
                TypeError,
                RuntimeError,
            ) as exc:
                errors.append({"clusterId": cid, "error": str(exc)})
            if idx + 1 < len(rows) and sleep_sec > 0:
                time.sleep(sleep_sec)
    finally:
        conn.close()

    return {
        "ok": True,
        "provider": "osm+gemini_free" if (eff_provider == "gemini" and maps_grounding_blocked) else eff_provider,
        "updatedCount": len(updated),
        "errorCount": len(errors),
        "updated": updated,
        "errors": errors[:10],
    }


# ---------------------------------------------------------------------------
# 5. Mozambique & Field Mine-Site Importer + Spatial Cross-Matcher
# ---------------------------------------------------------------------------


def _parse_kml_sites(xml_bytes: bytes, source_file: str) -> list[dict[str, Any]]:
    root = ET.fromstring(xml_bytes)
    sites: list[dict[str, Any]] = []
    for pm in root.iter():
        if not pm.tag.endswith("Placemark"):
            continue
        name = ""
        desc = ""
        coords_text = ""
        is_polygon = False
        for ch in pm.iter():
            if ch.tag.endswith("name") and ch.text and not name:
                name = ch.text.strip()
            elif ch.tag.endswith("description") and ch.text and not desc:
                desc = re.sub(r"<[^>]+>", " ", ch.text).strip()
            elif ch.tag.endswith("Polygon"):
                is_polygon = True
            elif ch.tag.endswith("coordinates") and ch.text and not coords_text:
                coords_text = ch.text.strip()
        if not coords_text:
            continue
        ring: list[list[float]] = []
        for tok in coords_text.split():
            parts = tok.split(",")
            if len(parts) < 2:
                continue
            lo = parse_coord_value(parts[0])
            la = parse_coord_value(parts[1])
            if la is not None and lo is not None:
                ring.append([round(la, 6), round(lo, 6)])
        if not ring:
            continue
        if is_polygon and len(ring) >= 3:
            pts_u = ring[:-1] if ring[0] == ring[-1] and len(ring) > 3 else ring
            lat = round(sum(p[0] for p in pts_u) / len(pts_u), 6)
            lon = round(sum(p[1] for p in pts_u) / len(pts_u), 6)
            poly_out: list[list[float]] | None = ring
        else:
            lat, lon = ring[0][0], ring[0][1]
            poly_out = None
        sites.append(
            {
                "name": name or f"矿点 {lat:.4f},{lon:.4f}",
                "lat": lat,
                "lon": lon,
                "mineral_type": "",
                "license_no": "",
                "grade_notes": desc[:300],
                "source_file": source_file,
                "polygon": poly_out,
            }
        )
    return sites


def _parse_gpx_waypoints(xml_bytes: bytes, source_file: str) -> list[dict[str, Any]]:
    root = ET.fromstring(xml_bytes)
    sites: list[dict[str, Any]] = []
    for elem in root.iter():
        if not elem.tag.endswith("wpt"):
            continue
        lat = parse_coord_value(elem.attrib.get("lat"))
        lon = parse_coord_value(elem.attrib.get("lon"))
        if lat is None or lon is None:
            continue
        name = ""
        desc = ""
        for ch in elem:
            if ch.tag.endswith("name") and ch.text:
                name = ch.text.strip()
            elif (ch.tag.endswith("desc") or ch.tag.endswith("cmt")) and ch.text:
                desc = ch.text.strip()
        sites.append(
            {
                "name": name or f"航点 {lat:.4f},{lon:.4f}",
                "lat": lat,
                "lon": lon,
                "mineral_type": "",
                "license_no": "",
                "grade_notes": desc[:300],
                "source_file": source_file,
            }
        )
    return sites


def _parse_csv_sites(raw_bytes: bytes, source_file: str) -> list[dict[str, Any]]:
    text = None
    for enc in ("utf-8-sig", "utf-8", "gb18030", "latin-1"):
        try:
            text = raw_bytes.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if not text:
        return []
    dialect = csv.Sniffer().sniff(text[:2048], delimiters=",\t;") if "\n" in text else csv.excel
    reader = csv.DictReader(io.StringIO(text), dialect=dialect)
    sites: list[dict[str, Any]] = []

    def _pick(row: dict[str, Any], aliases: tuple[str, ...]) -> str:
        for k, v in row.items():
            if not k:
                continue
            kl = k.strip().lower()
            if any(a in kl for a in aliases) and v is not None and str(v).strip():
                return str(v).strip()
        return ""

    for row in reader:
        lat = parse_coord_value(_pick(row, ("lat", "纬度", "latitude", "y_coord")))
        lon = parse_coord_value(_pick(row, ("lon", "lng", "经度", "longitude", "x_coord")))
        if lat is None or lon is None:
            continue
        name = _pick(row, ("name", "矿点", "名称", "地点", "site", "title", "编号", "id")) or f"矿点 {lat:.4f},{lon:.4f}"
        mineral = _pick(row, ("mineral", "矿种", "金属", "type", "元素"))
        lic = _pick(row, ("license", "证号", "矿权", "concession", "permit"))
        notes = _pick(row, ("grade", "品位", "备注", "note", "desc", "采样", "样本", "comment"))
        sites.append(
            {
                "name": name[:80],
                "lat": lat,
                "lon": lon,
                "mineral_type": mineral[:60],
                "license_no": lic[:60],
                "grade_notes": notes[:300],
                "source_file": source_file,
            }
        )
    return sites


def _parse_geojson_sites(raw_bytes: bytes, source_file: str) -> list[dict[str, Any]]:
    obj = json.loads(raw_bytes.decode("utf-8-sig"))
    feats = obj.get("features") if isinstance(obj, dict) else (obj if isinstance(obj, list) else [])
    sites: list[dict[str, Any]] = []
    for f in feats or []:
        if not isinstance(f, dict):
            continue
        geom = f.get("geometry") or {}
        props = f.get("properties") or {}
        coords = geom.get("coordinates")
        poly_out: list[list[float]] | None = None
        if geom.get("type") == "Point" and isinstance(coords, list) and len(coords) >= 2:
            lon, lat = parse_coord_value(coords[0]), parse_coord_value(coords[1])
        elif geom.get("type") == "Polygon" and isinstance(coords, list) and coords and isinstance(coords[0], list):
            ring = []
            for pt in coords[0]:
                if isinstance(pt, list) and len(pt) >= 2:
                    lo, la = parse_coord_value(pt[0]), parse_coord_value(pt[1])
                    if la is not None and lo is not None:
                        ring.append([round(la, 6), round(lo, 6)])
            if len(ring) >= 3:
                pts_u = ring[:-1] if ring[0] == ring[-1] and len(ring) > 3 else ring
                lat = round(sum(p[0] for p in pts_u) / len(pts_u), 6)
                lon = round(sum(p[1] for p in pts_u) / len(pts_u), 6)
                poly_out = ring
            else:
                lat, lon = None, None
        else:
            lat = parse_coord_value(props.get("lat") or props.get("latitude") or f.get("lat"))
            lon = parse_coord_value(props.get("lon") or props.get("longitude") or f.get("lon"))
        if lat is None or lon is None:
            continue
        sites.append(
            {
                "name": str(props.get("name") or props.get("title") or f.get("name") or f"矿点 {lat:.4f},{lon:.4f}")[:80],
                "lat": lat,
                "lon": lon,
                "mineral_type": str(props.get("mineral") or props.get("mineral_type") or "")[:60],
                "license_no": str(props.get("license") or props.get("license_no") or "")[:60],
                "grade_notes": str(props.get("notes") or props.get("description") or props.get("grade_notes") or "")[:300],
                "source_file": source_file,
                "polygon": poly_out,
            }
        )
    return sites


def import_mine_sites_bytes(
    vault_dir: Path,
    filename: str,
    raw_bytes: bytes,
    *,
    status: str = "prospect",
    cross_match_radius_m: float = 1500.0,
    max_zip_entries: int = MAX_ZIP_ENTRIES,
    max_zip_entry_bytes: int = MAX_ZIP_ENTRY_BYTES,
    max_zip_total_bytes: int = MAX_ZIP_TOTAL_BYTES,
) -> dict[str, Any]:
    """Import prospecting / mine-site points from `.kml`, `.kmz`, `.gpx`, `.csv`, `.geojson`."""
    low = (filename or "").lower()
    if low.endswith(".kmz"):
        try:
            kml_entries = _read_zip_entries_bounded(
                raw_bytes,
                suffix=".kml",
                max_entries=max_zip_entries,
                max_entry_bytes=max_zip_entry_bytes,
                max_total_bytes=max_zip_total_bytes,
            )
        except (zipfile.BadZipFile, ValueError) as exc:
            return {"ok": False, "error": str(exc)}
        parsed: list[dict[str, Any]] = []
        for _kn, kml_bytes in kml_entries:
            parsed.extend(_parse_kml_sites(kml_bytes, filename))
    elif low.endswith(".kml"):
        parsed = _parse_kml_sites(raw_bytes, filename)
    elif low.endswith(".gpx"):
        parsed = _parse_gpx_waypoints(raw_bytes, filename)
    elif low.endswith((".geojson", ".json")):
        parsed = _parse_geojson_sites(raw_bytes, filename)
    elif low.endswith((".csv", ".tsv", ".txt")):
        parsed = _parse_csv_sites(raw_bytes, filename)
    else:
        return {"ok": False, "error": "unsupported_format", "supported": [".kml", ".kmz", ".gpx", ".csv", ".geojson"]}

    if not parsed:
        return {"ok": False, "error": "no_valid_coordinates_found"}

    eff_status = status if status in ("public_ref", "prospect", "sampled", "active", "archived") else "prospect"
    db_path = ensure_vault_schema(vault_dir)
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = sqlite3.connect(db_path)
    inserted = 0
    try:
        for s in parsed:
            lat, lon = float(s["lat"]), float(s["lon"])
            reg = guess_region(lat, lon)
            sid = hashlib.sha256(f"{s['name']}:{lat:.5f}:{lon:.5f}".encode()).hexdigest()[:12]
            poly_json = json.dumps(s["polygon"]) if s.get("polygon") else None
            conn.execute(
                """
                INSERT INTO mine_sites (
                    site_id, name, region, lat, lon, mineral_type, license_no,
                    grade_notes, source_file, status, polygon_json, created_at_utc, updated_at_utc
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(site_id) DO UPDATE SET
                    name = excluded.name,
                    mineral_type = CASE WHEN excluded.mineral_type != '' THEN excluded.mineral_type ELSE mine_sites.mineral_type END,
                    license_no = CASE WHEN excluded.license_no != '' THEN excluded.license_no ELSE mine_sites.license_no END,
                    grade_notes = CASE WHEN excluded.grade_notes != '' THEN excluded.grade_notes ELSE mine_sites.grade_notes END,
                    polygon_json = COALESCE(excluded.polygon_json, mine_sites.polygon_json),
                    updated_at_utc = excluded.updated_at_utc
                """,
                (
                    sid,
                    s["name"],
                    reg,
                    round(lat, 6),
                    round(lon, 6),
                    s.get("mineral_type") or "",
                    s.get("license_no") or "",
                    s.get("grade_notes") or "",
                    s.get("source_file") or filename,
                    eff_status,
                    poly_json,
                    now_utc,
                    now_utc,
                ),
            )
            inserted += 1
        conn.commit()
    finally:
        conn.close()

    match_res = cross_match_mine_sites(vault_dir, radius_m=cross_match_radius_m)
    return {
        "ok": True,
        "imported": inserted,
        "filename": filename,
        "crossMatch": match_res,
    }


def upsert_mine_site(
    vault_dir: Path,
    *,
    name: str,
    lat: float,
    lon: float,
    mineral_type: str = "",
    license_no: str = "",
    grade_notes: str = "",
    status: str = "prospect",
    site_id: str | None = None,
    cross_match_radius_m: float = 1500.0,
) -> dict[str, Any]:
    """Create or update a single mine/exploration site (e.g. promoted from a Mozambique stay-point cluster)."""
    db_path = ensure_vault_schema(vault_dir)
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    reg = guess_region(lat, lon)
    raw_sid = (site_id or "").strip()
    if raw_sid:
        if not _SITE_ID_RE.fullmatch(raw_sid):
            return {"ok": False, "error": "invalid_site_id"}
        sid = raw_sid
    else:
        sid = hashlib.sha256(f"{name}:{lat:.5f}:{lon:.5f}".encode()).hexdigest()[:12]
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            INSERT INTO mine_sites (
                site_id, name, region, lat, lon, mineral_type, license_no,
                grade_notes, source_file, status, created_at_utc, updated_at_utc
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(site_id) DO UPDATE SET
                name = excluded.name,
                lat = excluded.lat,
                lon = excluded.lon,
                region = excluded.region,
                mineral_type = excluded.mineral_type,
                license_no = excluded.license_no,
                grade_notes = excluded.grade_notes,
                status = excluded.status,
                updated_at_utc = excluded.updated_at_utc
            """,
            (
                sid,
                name.strip()[:80],
                reg,
                round(float(lat), 6),
                round(float(lon), 6),
                mineral_type.strip()[:60],
                license_no.strip()[:60],
                grade_notes.strip()[:300],
                "manual_map_ui",
                status if status in ("public_ref", "prospect", "sampled", "active", "archived") else "prospect",
                now_utc,
                now_utc,
            ),
        )
        conn.commit()
    finally:
        conn.close()
    cm = cross_match_mine_sites(vault_dir, radius_m=cross_match_radius_m)
    return {"ok": True, "siteId": sid, "region": reg, "crossMatch": cm}


def delete_mine_site(vault_dir: Path, site_id: str, *, cross_match_radius_m: float = 3500.0) -> dict[str, Any]:
    """Delete a mine site by `site_id` and recompute track cross-matches."""
    sid = (site_id or "").strip()
    if not sid:
        return {"ok": False, "error": "site_id_required"}
    if not _SITE_ID_RE.fullmatch(sid):
        return {"ok": False, "error": "invalid_site_id"}
    db_path = ensure_vault_schema(vault_dir)
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.execute("DELETE FROM mine_sites WHERE site_id = ?", (sid,))
        deleted = cur.rowcount
        conn.commit()
    finally:
        conn.close()
    cm = cross_match_mine_sites(vault_dir, radius_m=cross_match_radius_m)
    return {"ok": deleted > 0, "deleted": deleted, "siteId": sid, "crossMatch": cm}


def cross_match_mine_sites(vault_dir: Path, *, radius_m: float = 1500.0) -> dict[str, Any]:
    """Spatially cross-match all mine sites against every archived GPS track & stay-point cluster."""
    db_path = ensure_vault_schema(vault_dir)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    deg_pad = max(0.01, radius_m / 111000.0 + 0.005)
    linked_pairs = 0
    try:
        sites = [dict(r) for r in conn.execute("SELECT * FROM mine_sites")]
        tracks = [
            dict(r)
            for r in conn.execute(
                "SELECT track_id, start_utc, sport, category, distance_km, avg_hr, max_hr, min_lat, max_lat, min_lon, max_lon, simplified_polyline_json FROM tracks"
            )
        ]
        track_site_map: dict[str, list[dict[str, Any]]] = {}

        for s in sites:
            slat, slon = float(s["lat"]), float(s["lon"])
            visits: list[dict[str, Any]] = []
            for t in tracks:
                if (
                    t["max_lat"] is None
                    or slat < float(t["min_lat"]) - deg_pad
                    or slat > float(t["max_lat"]) + deg_pad
                    or slon < float(t["min_lon"]) - deg_pad
                    or slon > float(t["max_lon"]) + deg_pad
                ):
                    continue
                poly = json.loads(t["simplified_polyline_json"] or "[]")
                min_d = min((haversine_m(slat, slon, float(p[0]), float(p[1])) for p in poly), default=1e9)
                if min_d <= radius_m:
                    visits.append(
                        {
                            "trackId": t["track_id"],
                            "date": str(t["start_utc"] or "")[:10],
                            "sport": t["sport"],
                            "minDistM": round(min_d, 1),
                            "avgHr": t["avg_hr"],
                            "maxHr": t["max_hr"],
                        }
                    )
                    track_site_map.setdefault(t["track_id"], []).append(
                        {"siteId": s["site_id"], "name": s["name"], "mineral": s["mineral_type"], "minDistM": round(min_d, 1)}
                    )
                    linked_pairs += 1
            visits.sort(key=lambda v: v["date"])
            conn.execute(
                "UPDATE mine_sites SET matched_track_count = ?, matched_visits_json = ? WHERE site_id = ?",
                (len(visits), json.dumps(visits, ensure_ascii=False), s["site_id"]),
            )

        # Write back matched mine sites on tracks
        conn.execute("UPDATE tracks SET matched_mine_sites_json = NULL")
        for tid, s_list in track_site_map.items():
            conn.execute(
                "UPDATE tracks SET matched_mine_sites_json = ? WHERE track_id = ?",
                (json.dumps(s_list, ensure_ascii=False), tid),
            )
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "sites": len(sites), "linkedTrackPairs": linked_pairs, "radiusM": radius_m}


# ---------------------------------------------------------------------------
# 6. Dashboard Query & Live Outing Place Lookup
# ---------------------------------------------------------------------------


def build_tracks_overview(
    vault_dir: Path,
    *,
    region: str = "",
    year: int | None = None,
    category: str = "",
    limit: int = 1000,
) -> dict[str, Any]:
    """Build lightweight JSON overview for the interactive NAS map dashboard (`/tracks`)."""
    db_path = ensure_vault_schema(vault_dir)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        clauses: list[str] = []
        args: list[Any] = []
        if region:
            clauses.append("region = ?")
            args.append(region)
        if year:
            clauses.append("year = ?")
            args.append(int(year))
        if category:
            clauses.append("category = ?")
            args.append(category)
        where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        t_rows = conn.execute(
            f"""
            SELECT track_id, source, orig_filename, start_utc, end_utc, year, sport, category,
                   duration_min, distance_km, ascent_m, avg_hr, max_hr, point_count,
                   start_lat, start_lon, end_lat, end_lon, region, needs_gcj02,
                   simplified_polyline_json, osrm_stats_json, matched_mine_sites_json,
                   place_calibration_json
            FROM tracks {where_sql}
            ORDER BY start_utc DESC
            LIMIT ?
            """,
            tuple(args + [int(limit)]),
        ).fetchall()

        tracks_out = []
        for r in t_rows:
            pcal = json.loads(r["place_calibration_json"]) if r["place_calibration_json"] else None
            route_lbl = ""
            if isinstance(pcal, dict):
                sp, ep = str(pcal.get("startPoi") or "").strip(), str(pcal.get("endPoi") or "").strip()
                if sp and ep:
                    route_lbl = f"{sp} → {ep}" if sp != ep else sp
                elif sp or ep:
                    route_lbl = sp or ep
            tracks_out.append(
                {
                    "trackId": r["track_id"],
                    "source": r["source"],
                    "startUtc": r["start_utc"],
                    "year": r["year"],
                    "sport": r["sport"],
                    "category": r["category"],
                    "durationMin": r["duration_min"],
                    "distanceKm": r["distance_km"],
                    "ascentM": r["ascent_m"],
                    "avgHr": r["avg_hr"],
                    "maxHr": r["max_hr"],
                    "pointCount": r["point_count"],
                    "startLat": r["start_lat"],
                    "startLon": r["start_lon"],
                    "region": r["region"],
                    "needsGcj02": bool(r["needs_gcj02"]),
                    "routeLabel": route_lbl,
                    "polyline": json.loads(r["simplified_polyline_json"] or "[]"),
                    "osrmStats": json.loads(r["osrm_stats_json"]) if r["osrm_stats_json"] else None,
                    "matchedMineSites": json.loads(r["matched_mine_sites_json"]) if r["matched_mine_sites_json"] else [],
                }
            )

        c_where = " WHERE region = ?" if region else ""
        c_args = (region,) if region else ()
        clusters_out = [
            {
                "clusterId": r["cluster_id"],
                "lat": r["center_lat"],
                "lon": r["center_lon"],
                "region": r["region"],
                "needsGcj02": bool(r["needs_gcj02"]),
                "visitCount": r["visit_count"],
                "firstSeenUtc": r["first_seen_utc"],
                "lastSeenUtc": r["last_seen_utc"],
                "placeName": r["custom_label"] or r["gemini_place_name"] or "",
                "customLabel": r["custom_label"] or "",
                "geminiPlaceName": r["gemini_place_name"] or "",
                "placeType": r["site_category"] or r["gemini_place_type"] or "",
                "notes": r["notes"] or "",
                "mapsUri": r["gemini_maps_uri"] or f"https://www.google.com/maps/search/?api=1&query={r['center_lat']:.6f},{r['center_lon']:.6f}",
                "provider": r["calibration_provider"] or "",
            }
            for r in conn.execute(
                f"SELECT * FROM stay_point_clusters {c_where} ORDER BY visit_count DESC LIMIT 200",
                c_args,
            ).fetchall()
        ]

        m_where = " WHERE region = ?" if region else ""
        mines_out = [
            {
                "siteId": r["site_id"],
                "name": r["name"],
                "region": r["region"],
                "lat": r["lat"],
                "lon": r["lon"],
                "mineralType": r["mineral_type"] or "",
                "licenseNo": r["license_no"] or "",
                "gradeNotes": r["grade_notes"] or "",
                "sourceFile": r["source_file"] or "",
                "status": r["status"],
                "matchedTrackCount": r["matched_track_count"],
                "matchedVisits": json.loads(r["matched_visits_json"] or "[]"),
                "polygon": json.loads(r["polygon_json"]) if r["polygon_json"] else None,
            }
            for r in conn.execute(
                f"SELECT * FROM mine_sites {m_where} ORDER BY matched_track_count DESC, name ASC",
                c_args,
            ).fetchall()
        ]

        summary_row = conn.execute(
            "SELECT count(*), coalesce(sum(distance_km),0), coalesce(sum(point_count),0) FROM tracks"
        ).fetchone()
        years = [r[0] for r in conn.execute("SELECT DISTINCT year FROM tracks WHERE year IS NOT NULL ORDER BY year DESC")]
        regions = dict(conn.execute("SELECT region, count(*) FROM tracks GROUP BY region").fetchall())
        gemini_ready = bool((os.getenv("MIBAND_GEMINI_API_KEY") or os.getenv("GEMINI_API_KEY") or "").strip())

        return {
            "ok": True,
            "summary": {
                "totalTracks": int(summary_row[0]),
                "totalKm": round(float(summary_row[1]), 1),
                "totalPoints": int(summary_row[2]),
                "years": years,
                "regions": regions,
                "mineSiteCount": len(mines_out),
                "clusterCount": len(clusters_out),
                "geminiMapsReady": gemini_ready,
            },
            "tracks": tracks_out,
            "clusters": clusters_out,
            "mineSites": mines_out,
        }
    finally:
        conn.close()


def update_cluster_label(
    vault_dir: Path,
    *,
    cluster_id: int,
    custom_label: str,
    site_category: str = "",
    notes: str = "",
    promote_to_mine_site: bool = False,
    mineral_type: str = "",
) -> dict[str, Any]:
    """Manually label a stay-point cluster (and optionally promote it into `mine_sites`)."""
    db_path = ensure_vault_schema(vault_dir)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM stay_point_clusters WHERE cluster_id = ?", (int(cluster_id),)).fetchone()
        if row is None:
            return {"ok": False, "error": "cluster_not_found"}
        conn.execute(
            "UPDATE stay_point_clusters SET custom_label = ?, site_category = ?, notes = ? WHERE cluster_id = ?",
            (custom_label.strip()[:80], site_category.strip()[:32], notes.strip()[:300], int(cluster_id)),
        )
        conn.commit()
        lat, lon = float(row["center_lat"]), float(row["center_lon"])
    finally:
        conn.close()
    promoted = None
    if promote_to_mine_site:
        promoted = upsert_mine_site(
            vault_dir,
            name=custom_label.strip() or f"矿点 #{cluster_id}",
            lat=lat,
            lon=lon,
            mineral_type=mineral_type,
            grade_notes=notes,
            status="prospect",
        )
    return {"ok": True, "clusterId": int(cluster_id), "promotedMineSite": promoted}


def lookup_calibrated_place(archive_dir: Path, lat: float, lon: float, *, radius_m: float = 250.0) -> dict[str, Any] | None:
    """Resolve a live coordinate against user's calibrated `mine_sites` and `stay_point_clusters`."""
    db_path = resolve_vault_dir(archive_dir) / "tracks.db"
    if not db_path.is_file():
        return None
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        best: tuple[float, dict[str, Any]] | None = None
        for r in conn.execute("SELECT site_id, name, mineral_type, lat, lon FROM mine_sites"):
            d = haversine_m(lat, lon, float(r["lat"]), float(r["lon"]))
            if d <= max(radius_m, 500.0) and (best is None or d < best[0]):
                best = (d, {"name": r["name"], "kind": "mine_site", "mineral": r["mineral_type"] or "", "distM": round(d, 1)})
        for r in conn.execute(
            "SELECT cluster_id, center_lat, center_lon, custom_label, gemini_place_name, site_category, gemini_place_type FROM stay_point_clusters"
        ):
            lbl = (r["custom_label"] or r["gemini_place_name"] or "").strip()
            if not lbl:
                continue
            d = haversine_m(lat, lon, float(r["center_lat"]), float(r["center_lon"]))
            if d <= radius_m and (best is None or d < best[0]):
                best = (d, {"name": lbl, "kind": r["site_category"] or r["gemini_place_type"] or "place", "distM": round(d, 1)})
        return best[1] if best is not None else None
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return None
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 7. Google Maps Timeline Importer (Modern On-Device Timeline.json + Legacy Takeout)
# ---------------------------------------------------------------------------


def _parse_timeline_latlng(val: Any) -> tuple[float, float] | None:
    """Parse modern `Timeline.json` strings (`30.2741°, 120.1551°`, `geo:-25.9,32.5`) or E7 dicts."""
    if val is None:
        return None
    if isinstance(val, dict):
        if "latLng" in val:
            return _parse_timeline_latlng(val.get("latLng"))
        if "latitudeE7" in val and "longitudeE7" in val:
            try:
                la = float(val["latitudeE7"]) / 1e7
                lo = float(val["longitudeE7"]) / 1e7
                if -90.0 <= la <= 90.0 and -180.0 <= lo <= 180.0 and (abs(la) > 1e-4 or abs(lo) > 1e-4):
                    return (round(la, 6), round(lo, 6))
            except (TypeError, ValueError):
                return None
        if "latE7" in val and "lngE7" in val:
            try:
                la = float(val["latE7"]) / 1e7
                lo = float(val["lngE7"]) / 1e7
                if -90.0 <= la <= 90.0 and -180.0 <= lo <= 180.0 and (abs(la) > 1e-4 or abs(lo) > 1e-4):
                    return (round(la, 6), round(lo, 6))
            except (TypeError, ValueError):
                return None
        if "latitude" in val and "longitude" in val:
            la = parse_coord_value(val.get("latitude"))
            lo = parse_coord_value(val.get("longitude"))
            if la is not None and lo is not None and -90.0 <= la <= 90.0 and -180.0 <= lo <= 180.0:
                return (round(la, 6), round(lo, 6))
        return None
    s = str(val).strip()
    if not s:
        return None
    if s.lower().startswith("geo:"):
        s = s[4:].split(";", 1)[0].strip()
    parts = [p.strip().replace("°", "") for p in s.split(",")]
    if len(parts) < 2:
        return None
    la = parse_coord_value(parts[0])
    lo = parse_coord_value(parts[1])
    if la is None or lo is None:
        return None
    if not (-90.0 <= la <= 90.0 and -180.0 <= lo <= 180.0):
        return None
    if abs(la) < 1e-4 and abs(lo) < 1e-4:
        return None
    return (round(la, 6), round(lo, 6))


def _norm_iso_utc(raw: Any) -> tuple[str, datetime | None]:
    if raw is None:
        return ("", None)
    if isinstance(raw, (int, float)):
        ts = float(raw) / 1000.0 if float(raw) > 1e11 else float(raw)
        dt = datetime.fromtimestamp(ts, tz=timezone.utc)
        return (dt.strftime("%Y-%m-%dT%H:%M:%SZ"), dt)
    s = str(raw).strip()
    if not s:
        return ("", None)
    if s.isdigit():
        ts = float(s) / 1000.0 if len(s) >= 12 else float(s)
        dt = datetime.fromtimestamp(ts, tz=timezone.utc)
        return (dt.strftime("%Y-%m-%dT%H:%M:%SZ"), dt)
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        return (dt.strftime("%Y-%m-%dT%H:%M:%SZ"), dt)
    except ValueError:
        return (s[:19] + "Z" if len(s) >= 19 else s, None)


def _map_google_activity(act_type: str) -> tuple[str, str]:
    t = (act_type or "").upper()
    if any(k in t for k in ("WALK", "HIK", "FOOT")):
        return ("walking", "athletic")
    if "RUN" in t:
        return ("running", "athletic")
    if "CYCL" in t or "BIK" in t:
        return ("cycling", "athletic")
    if any(k in t for k in ("FLY", "FLIGHT", "AIR")):
        return ("flying", "travel_drive")
    if any(k in t for k in ("VEHICLE", "DRIV", "CAR", "MOTO", "TAXI")):
        return ("driving", "travel_drive")
    if any(k in t for k in ("BUS", "TRAIN", "SUBWAY", "RAIL", "TRANSIT", "FERRY", "BOAT")):
        return ("transit", "travel_drive")
    return ("google_timeline", "travel_drive")


def _downsample_poly(pts: list[list[float]], max_pts: int = 220) -> list[list[float]]:
    if len(pts) <= max_pts:
        return pts
    step = max(1, len(pts) // max_pts)
    out = pts[::step]
    if out[-1] != pts[-1]:
        out.append(pts[-1])
    return out


def _extract_google_timeline_records(obj: Any, source_name: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract normalized (tracks, visits) from modern Timeline.json or legacy Takeout JSON."""
    tracks: list[dict[str, Any]] = []
    visits: list[dict[str, Any]] = []
    if not isinstance(obj, dict):
        return (tracks, visits)

    # 1. Modern on-device Timeline.json (`semanticSegments`)
    segs = obj.get("semanticSegments")
    if isinstance(segs, list):
        for seg in segs:
            if not isinstance(seg, dict):
                continue
            st_iso, dt_s = _norm_iso_utc(seg.get("startTime"))
            en_iso, dt_e = _norm_iso_utc(seg.get("endTime"))
            dur_min = round(max(0.0, (dt_e - dt_s).total_seconds() / 60.0), 1) if (dt_s and dt_e) else 0.0

            # Visit
            vis = seg.get("visit")
            if isinstance(vis, dict):
                tc = vis.get("topCandidate") or {}
                coord = _parse_timeline_latlng(tc.get("placeLocation") or tc.get("latLng") or vis.get("location"))
                if coord is not None:
                    visits.append(
                        {
                            "lat": coord[0],
                            "lon": coord[1],
                            "startUtc": st_iso,
                            "endUtc": en_iso,
                            "name": str(tc.get("placeName") or tc.get("semanticType") or "").strip(),
                            "placeId": str(tc.get("placeId") or "").strip(),
                        }
                    )

            # Movement path (`timelinePath` and/or `activity`)
            pts: list[list[float]] = []
            tpath = seg.get("timelinePath")
            if isinstance(tpath, list):
                for item in tpath:
                    if not isinstance(item, dict):
                        continue
                    c = _parse_timeline_latlng(item.get("point") or item.get("latLng"))
                    if c is not None:
                        pts.append([round(c[0], 5), round(c[1], 5)])
            act = seg.get("activity")
            act_type = ""
            dist_m_hint = 0.0
            if isinstance(act, dict):
                tc = act.get("topCandidate") or {}
                act_type = str(tc.get("type") or "")
                try:
                    dist_m_hint = float(act.get("distanceMeters") or 0.0)
                except (TypeError, ValueError):
                    dist_m_hint = 0.0
                if len(pts) < 2:
                    c_s = _parse_timeline_latlng(act.get("start"))
                    c_e = _parse_timeline_latlng(act.get("end"))
                    if c_s and c_e:
                        pts = [[round(c_s[0], 5), round(c_s[1], 5)], [round(c_e[0], 5), round(c_e[1], 5)]]

            if len(pts) >= 2:
                dist_m = sum(haversine_m(pts[i - 1][0], pts[i - 1][1], pts[i][0], pts[i][1]) for i in range(1, len(pts)))
                eff_dist_m = max(dist_m, dist_m_hint)
                if eff_dist_m >= 150.0:
                    sport, cat = _map_google_activity(act_type)
                    tracks.append(
                        {
                            "source_file": source_name,
                            "start_utc": st_iso,
                            "end_utc": en_iso,
                            "duration_min": dur_min,
                            "distance_km": round(eff_dist_m / 1000.0, 3),
                            "sport": sport,
                            "category": cat,
                            "pts": pts,
                        }
                    )

    # 2. Legacy Semantic Location History (`timelineObjects`)
    tobjs = obj.get("timelineObjects")
    if isinstance(tobjs, list):
        for item in tobjs:
            if not isinstance(item, dict):
                continue
            pv = item.get("placeVisit")
            if isinstance(pv, dict):
                loc = pv.get("location") or {}
                coord = _parse_timeline_latlng(loc)
                dur = pv.get("duration") or {}
                st_iso, _ = _norm_iso_utc(dur.get("startTimestamp") or dur.get("startTimestampMs"))
                en_iso, _ = _norm_iso_utc(dur.get("endTimestamp") or dur.get("endTimestampMs"))
                if coord is not None:
                    visits.append(
                        {
                            "lat": coord[0],
                            "lon": coord[1],
                            "startUtc": st_iso,
                            "endUtc": en_iso,
                            "name": str(loc.get("name") or loc.get("address") or "").strip(),
                            "placeId": str(loc.get("placeId") or "").strip(),
                        }
                    )
            aseg = item.get("activitySegment")
            if isinstance(aseg, dict):
                dur = aseg.get("duration") or {}
                st_iso, dt_s = _norm_iso_utc(dur.get("startTimestamp") or dur.get("startTimestampMs"))
                en_iso, dt_e = _norm_iso_utc(dur.get("endTimestamp") or dur.get("endTimestampMs"))
                dur_min = round(max(0.0, (dt_e - dt_s).total_seconds() / 60.0), 1) if (dt_s and dt_e) else 0.0
                pts = []
                c_s = _parse_timeline_latlng(aseg.get("startLocation"))
                if c_s:
                    pts.append([round(c_s[0], 5), round(c_s[1], 5)])
                for w in (aseg.get("waypointPath") or {}).get("waypoints") or []:
                    cw = _parse_timeline_latlng(w)
                    if cw:
                        pts.append([round(cw[0], 5), round(cw[1], 5)])
                for rp in (aseg.get("simplifiedRawPath") or {}).get("points") or []:
                    cr = _parse_timeline_latlng(rp)
                    if cr:
                        pts.append([round(cr[0], 5), round(cr[1], 5)])
                c_e = _parse_timeline_latlng(aseg.get("endLocation"))
                if c_e:
                    pts.append([round(c_e[0], 5), round(c_e[1], 5)])
                if len(pts) >= 2:
                    dist_m = sum(haversine_m(pts[i - 1][0], pts[i - 1][1], pts[i][0], pts[i][1]) for i in range(1, len(pts)))
                    try:
                        dist_m = max(dist_m, float(aseg.get("distance") or 0.0))
                    except (TypeError, ValueError):
                        pass
                    if dist_m >= 150.0:
                        sport, cat = _map_google_activity(str(aseg.get("activityType") or ""))
                        tracks.append(
                            {
                                "source_file": source_name,
                                "start_utc": st_iso,
                                "end_utc": en_iso,
                                "duration_min": dur_min,
                                "distance_km": round(dist_m / 1000.0, 3),
                                "sport": sport,
                                "category": cat,
                                "pts": pts,
                            }
                        )

    # 3. Legacy `Records.json` (`locations[]`) -> split into tracks by >45m gap
    locs = obj.get("locations")
    if isinstance(locs, list) and locs:
        parsed_locs: list[tuple[datetime, str, float, float]] = []
        for loc in locs:
            if not isinstance(loc, dict):
                continue
            coord = _parse_timeline_latlng(loc)
            if coord is None:
                continue
            iso, dt = _norm_iso_utc(loc.get("timestamp") or loc.get("timestampMs"))
            if dt is not None:
                parsed_locs.append((dt, iso, coord[0], coord[1]))
        parsed_locs.sort(key=lambda x: x[0])
        cur: list[tuple[datetime, str, float, float]] = []
        for pt in parsed_locs:
            if not cur or (pt[0] - cur[-1][0]).total_seconds() <= 2700.0:
                cur.append(pt)
            else:
                if len(cur) >= 3:
                    pts = [[round(x[2], 5), round(x[3], 5)] for x in cur]
                    dist_m = sum(haversine_m(pts[i - 1][0], pts[i - 1][1], pts[i][0], pts[i][1]) for i in range(1, len(pts)))
                    if dist_m >= 300.0:
                        tracks.append(
                            {
                                "source_file": source_name,
                                "start_utc": cur[0][1],
                                "end_utc": cur[-1][1],
                                "duration_min": round((cur[-1][0] - cur[0][0]).total_seconds() / 60.0, 1),
                                "distance_km": round(dist_m / 1000.0, 3),
                                "sport": "google_timeline",
                                "category": "travel_drive",
                                "pts": pts,
                            }
                        )
                cur = [pt]
        if len(cur) >= 3:
            pts = [[round(x[2], 5), round(x[3], 5)] for x in cur]
            dist_m = sum(haversine_m(pts[i - 1][0], pts[i - 1][1], pts[i][0], pts[i][1]) for i in range(1, len(pts)))
            if dist_m >= 300.0:
                tracks.append(
                    {
                        "source_file": source_name,
                        "start_utc": cur[0][1],
                        "end_utc": cur[-1][1],
                        "duration_min": round((cur[-1][0] - cur[0][0]).total_seconds() / 60.0, 1),
                        "distance_km": round(dist_m / 1000.0, 3),
                        "sport": "google_timeline",
                        "category": "travel_drive",
                        "pts": pts,
                    }
                )

    return (tracks, visits)


def import_google_timeline_bytes(
    vault_dir: Path,
    filename: str,
    raw_bytes: bytes,
    *,
    cross_match_radius_m: float = 3500.0,
    max_zip_entries: int = MAX_ZIP_ENTRIES,
    max_zip_entry_bytes: int = MAX_ZIP_ENTRY_BYTES,
    max_zip_total_bytes: int = MAX_ZIP_TOTAL_BYTES,
) -> dict[str, Any]:
    """Import Google Maps `Timeline.json` (or legacy Takeout `Records.json` / `.zip`) into `tracks.db`.

    Deduplicates tracks by deterministic SHA-256, merges visits into `stay_point_clusters` (within 150m),
    and refreshes spatial cross-matching against all calibrated mine sites.
    """
    all_tracks: list[dict[str, Any]] = []
    all_visits: list[dict[str, Any]] = []
    low = (filename or "").lower()
    files_scanned = 0

    if low.endswith(".zip"):
        try:
            json_entries = _read_zip_entries_bounded(
                raw_bytes,
                suffix=".json",
                max_entries=max_zip_entries,
                max_entry_bytes=max_zip_entry_bytes,
                max_total_bytes=max_zip_total_bytes,
            )
        except (zipfile.BadZipFile, ValueError) as exc:
            return {"ok": False, "error": str(exc)}
        for entry_name, entry_bytes in json_entries:
            try:
                obj = json.loads(entry_bytes.decode("utf-8-sig"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            files_scanned += 1
            tr, vi = _extract_google_timeline_records(obj, Path(entry_name).name)
            all_tracks.extend(tr)
            all_visits.extend(vi)
    elif low.endswith(".json"):
        obj = json.loads(raw_bytes.decode("utf-8-sig"))
        files_scanned = 1
        tr, vi = _extract_google_timeline_records(obj, filename)
        all_tracks.extend(tr)
        all_visits.extend(vi)
    else:
        return {"ok": False, "error": "unsupported_format", "supported": [".json", ".zip"]}

    if not all_tracks and not all_visits:
        return {
            "ok": False,
            "error": "no_timeline_segments_found",
            "hint": "请确认上传的是手机导出的 Timeline.json（含 semanticSegments）或旧版 Takeout Records.json / Semantic Location History。",
        }

    db_path = ensure_vault_schema(vault_dir)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    inserted_tracks = 0
    skipped_tracks = 0
    total_km_added = 0.0
    updated_clusters = 0
    created_clusters = 0
    try:
        for t in all_tracks:
            pts = t["pts"]
            s_lat, s_lon = float(pts[0][0]), float(pts[0][1])
            e_lat, e_lon = float(pts[-1][0]), float(pts[-1][1])
            st_u, en_u = t["start_utc"], t["end_utc"]
            sig = f"gtl:{st_u}:{en_u}:{s_lat:.5f}:{s_lon:.5f}:{e_lat:.5f}:{e_lon:.5f}"
            sha = hashlib.sha256(sig.encode("utf-8")).hexdigest()
            tid = f"gtl_{sha[:12]}"
            yr = int(st_u[:4]) if len(st_u) >= 4 and st_u[:4].isdigit() else None
            reg = guess_region(s_lat, s_lon)
            gcj = 1 if is_china_mainland(s_lat, s_lon) else 0
            lats = [p[0] for p in pts]
            lons = [p[1] for p in pts]
            simp = _downsample_poly(pts, max_pts=220)
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO tracks (
                    track_id, sha256, source, orig_filename, start_utc, end_utc, year,
                    sport, category, duration_min, distance_km, ascent_m, avg_hr, max_hr,
                    point_count, start_lat, start_lon, end_lat, end_lon,
                    min_lat, max_lat, min_lon, max_lon, region, needs_gcj02,
                    gpx_rel_path, simplified_polyline_json, place_calibration_json
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    tid,
                    sha,
                    "google_timeline",
                    t["source_file"],
                    st_u,
                    en_u,
                    yr,
                    t["sport"],
                    t["category"],
                    t["duration_min"],
                    t["distance_km"],
                    0,
                    None,
                    None,
                    len(pts),
                    round(s_lat, 6),
                    round(s_lon, 6),
                    round(e_lat, 6),
                    round(e_lon, 6),
                    round(min(lats), 6),
                    round(max(lats), 6),
                    round(min(lons), 6),
                    round(max(lons), 6),
                    reg,
                    gcj,
                    "",
                    json.dumps(simp),
                    None,
                ),
            )
            if cur.rowcount > 0:
                inserted_tracks += 1
                total_km_added += float(t["distance_km"])
            else:
                skipped_tracks += 1

        # Merge visits into stay_point_clusters (150m radius)
        if all_visits:
            existing = [
                dict(r)
                for r in conn.execute(
                    "SELECT cluster_id, center_lat, center_lon, visit_count, first_seen_utc, last_seen_utc, gemini_place_name FROM stay_point_clusters"
                )
            ]
            unmatched: list[dict[str, Any]] = []
            for v in all_visits:
                vlat, vlon = float(v["lat"]), float(v["lon"])
                best_c = None
                best_d = 151.0
                for c in existing:
                    d = haversine_m(vlat, vlon, float(c["center_lat"]), float(c["center_lon"]))
                    if d <= 150.0 and d < best_d:
                        best_d = d
                        best_c = c
                if best_c is not None:
                    best_c["visit_count"] = int(best_c["visit_count"]) + 1
                    st_u = v["startUtc"] or ""
                    if st_u and (not best_c["first_seen_utc"] or st_u < best_c["first_seen_utc"]):
                        best_c["first_seen_utc"] = st_u
                    if st_u and (not best_c["last_seen_utc"] or st_u > best_c["last_seen_utc"]):
                        best_c["last_seen_utc"] = st_u
                    if not best_c["gemini_place_name"] and v["name"] and v["name"].upper() not in ("UNKNOWN", "INFERRED_HOME", "INFERRED_WORK"):
                        best_c["gemini_place_name"] = v["name"][:80]
                    best_c["_dirty"] = True
                else:
                    unmatched.append(v)

            for c in existing:
                if c.get("_dirty"):
                    conn.execute(
                        """
                        UPDATE stay_point_clusters
                        SET visit_count = ?, first_seen_utc = ?, last_seen_utc = ?,
                            gemini_place_name = COALESCE(NULLIF(gemini_place_name, ''), ?)
                        WHERE cluster_id = ?
                        """,
                        (c["visit_count"], c["first_seen_utc"], c["last_seen_utc"], c["gemini_place_name"] or None, c["cluster_id"]),
                    )
                    updated_clusters += 1

            # Group unmatched visits within 150m
            new_groups: list[dict[str, Any]] = []
            for v in unmatched:
                placed = False
                for g in new_groups:
                    if haversine_m(v["lat"], v["lon"], g["lat"], g["lon"]) <= 150.0:
                        g["count"] += 1
                        if v["startUtc"] and (not g["first"] or v["startUtc"] < g["first"]):
                            g["first"] = v["startUtc"]
                        if v["startUtc"] and (not g["last"] or v["startUtc"] > g["last"]):
                            g["last"] = v["startUtc"]
                        if not g["name"] and v["name"] and v["name"].upper() != "UNKNOWN":
                            g["name"] = v["name"][:80]
                        placed = True
                        break
                if not placed:
                    nm = v["name"][:80] if v["name"] and v["name"].upper() != "UNKNOWN" else ""
                    new_groups.append(
                        {"lat": v["lat"], "lon": v["lon"], "count": 1, "first": v["startUtc"], "last": v["startUtc"], "name": nm}
                    )
            for g in new_groups:
                if g["count"] >= 2 or g["name"]:
                    reg = guess_region(g["lat"], g["lon"])
                    gcj = 1 if is_china_mainland(g["lat"], g["lon"]) else 0
                    conn.execute(
                        """
                        INSERT INTO stay_point_clusters (
                            center_lat, center_lon, region, needs_gcj02, visit_count,
                            first_seen_utc, last_seen_utc, sample_track_ids_json,
                            gemini_place_name, calibration_provider
                        ) VALUES (?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            round(g["lat"], 6),
                            round(g["lon"], 6),
                            reg,
                            gcj,
                            g["count"],
                            g["first"],
                            g["last"],
                            "[]",
                            g["name"] or None,
                            "google_timeline" if g["name"] else None,
                        ),
                    )
                    created_clusters += 1

        conn.commit()
    finally:
        conn.close()

    cm = cross_match_mine_sites(vault_dir, radius_m=cross_match_radius_m) if inserted_tracks > 0 else None
    return {
        "ok": True,
        "filename": filename,
        "filesScanned": files_scanned,
        "tracksParsed": len(all_tracks),
        "tracksInserted": inserted_tracks,
        "tracksDuplicateSkipped": skipped_tracks,
        "addedKm": round(total_km_added, 1),
        "visitsParsed": len(all_visits),
        "clustersUpdated": updated_clusters,
        "clustersCreated": created_clusters,
        "crossMatch": cm,
    }


# ---------------------------------------------------------------------------
# 8. Geometric Football-Pitch Classifier (Separates Football from Track/Road Loops)
# ---------------------------------------------------------------------------


def _bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def classify_pitch_football_track(
    polyline: list[list[float]] | list[tuple[float, float]],
    distance_km: float,
    *,
    sport: str = "",
) -> dict[str, Any]:
    """Detect football matches logged as 'Running'/'Walking' via spatial confinement + interior fill + reversals.

    Distinguishes chaotic pitch play (filled center >= 22%, sharp >100 deg heading reversals >= 15%,
    path-to-diagonal tortuosity >= 10x inside a <= 140m pitch box) from hollow 400m athletics tracks
    and park/neighborhood loops (hollow center < 15%, reversal rate < 5%).
    """
    sp_l = (sport or "").strip().lower()
    explicit = any(k in sp_l for k in ("football", "soccer", "futsal", "足球"))
    if explicit:
        return {
            "isFootball": True,
            "detectedSport": "football",
            "reason": "explicit_sport",
            "widthM": None,
            "heightM": None,
            "centerFillPct": None,
            "reversalPct": None,
            "tortuosity": None,
        }

    n = len(polyline)
    if n < 15 or distance_km < 0.5:
        return {
            "isFootball": False,
            "detectedSport": sp_l or "unknown",
            "reason": "too_short",
            "widthM": 0.0,
            "heightM": 0.0,
            "centerFillPct": 0.0,
            "reversalPct": 0.0,
            "tortuosity": 0.0,
        }

    s_la = sorted(float(p[0]) for p in polyline)
    s_lo = sorted(float(p[1]) for p in polyline)
    la1, la2 = s_la[int(n * 0.05)], s_la[min(n - 1, int(n * 0.95))]
    lo1, lo2 = s_lo[int(n * 0.05)], s_lo[min(n - 1, int(n * 0.95))]
    la_c, lo_c = (la1 + la2) / 2.0, (lo1 + lo2) / 2.0
    w_m = haversine_m(la_c, lo1, la_c, lo2)
    h_m = haversine_m(la1, lo_c, la2, lo_c)
    max_side = max(w_m, h_m)
    diag_m = max(10.0, math.hypot(w_m, h_m))
    tort = (float(distance_km) * 1000.0) / diag_m

    # Interior fill: fraction of samples inside the central 60% ellipse (radius 0.6 => 0.36)
    rx = max((lo2 - lo1) / 2.0, 1e-6)
    ry = max((la2 - la1) / 2.0, 1e-6)
    in_center = sum(1 for p in polyline if ((float(p[1]) - lo_c) / rx) ** 2 + ((float(p[0]) - la_c) / ry) ** 2 <= 0.36)
    center_pct = round(100.0 * in_center / n, 1)

    # Sharp heading reversals (>= 100 deg between consecutive >= 2.5m steps)
    bears: list[float] = []
    for i in range(1, n):
        if haversine_m(float(polyline[i - 1][0]), float(polyline[i - 1][1]), float(polyline[i][0]), float(polyline[i][1])) >= 2.5:
            bears.append(_bearing_deg(float(polyline[i - 1][0]), float(polyline[i - 1][1]), float(polyline[i][0]), float(polyline[i][1])))
    revs = 0
    for i in range(1, len(bears)):
        diff = abs(bears[i] - bears[i - 1])
        diff = min(diff, 360.0 - diff)
        if diff >= 100.0:
            revs += 1
    rev_pct = round(100.0 * revs / max(1, len(bears) - 1), 1)

    is_fb = (max_side <= 145.0) and (tort >= 10.0) and (center_pct >= 22.0) and (rev_pct >= 15.0)
    return {
        "isFootball": is_fb,
        "detectedSport": "football" if is_fb else (sp_l or "running"),
        "reason": "pitch_geometry_match" if is_fb else "linear_or_hollow_loop",
        "widthM": round(w_m, 1),
        "heightM": round(h_m, 1),
        "centerFillPct": center_pct,
        "reversalPct": rev_pct,
        "tortuosity": round(tort, 1),
    }
