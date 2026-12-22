"""Unit tests for geo_calibration (WGS84/GCJ02, off-road-aware OSRM, Gemini Maps, mine-site importer)."""

from __future__ import annotations

import json
import sqlite3
import urllib.error
from pathlib import Path

from miband_sync.config import Config
from miband_sync.geo_calibration import (
    batch_calibrate_clusters,
    build_tracks_overview,
    calibrate_coord_gemini_maps,
    classify_pitch_football_track,
    delete_mine_site,
    ensure_vault_schema,
    gcj02_to_wgs84,
    haversine_m,
    import_google_timeline_bytes,
    import_mine_sites_bytes,
    lookup_calibrated_place,
    parse_coord_value,
    resolve_vault_dir,
    snap_points_osrm,
    update_cluster_label,
    upsert_mine_site,
    wgs84_to_gcj02,
)
from miband_sync.mobile_bridge import append_mobile_timeline_events


def test_wgs84_gcj02_and_dms_parsing() -> None:
    # China mainland coordinate transforms & inverts accurately (<1m)
    lat_c, lon_c = 30.274100, 120.155100
    glat, glon = wgs84_to_gcj02(lat_c, lon_c)
    assert haversine_m(lat_c, lon_c, glat, glon) > 200.0
    wlat, wlon = gcj02_to_wgs84(glat, glon)
    assert haversine_m(lat_c, lon_c, wlat, wlon) < 1.0

    # Overseas (southern hemisphere synthetic) MUST stay pure WGS-84 (0m shift)
    lat_o, lon_o = -15.000000, 35.000000
    assert wgs84_to_gcj02(lat_o, lon_o) == (lat_o, lon_o)
    assert gcj02_to_wgs84(lat_o, lon_o) == (lat_o, lon_o)

    # DMS & decimal coordinate parsing
    assert abs(parse_coord_value("15°00'00.0\"S") - (-15.000000)) < 0.001
    assert abs(parse_coord_value("35°00'00.0\"E") - 35.000000) < 0.001
    assert parse_coord_value("-15.0000") == -15.0000


def test_osrm_snap_preserves_off_road_exploration_tracks() -> None:
    # 2 on-road points followed by 3 off-road field-approach points
    pts = [
        (1700000000, -15.0000, 35.0000),
        (1700000030, -15.0010, 35.0005),
        (1700000060, -15.0050, 35.0050),
        (1700000090, -15.0060, 35.0060),
        (1700000120, -15.0070, 35.0070),
    ]

    def fake_osrm(url: str):
        return {
            "code": "Ok",
            "tracepoints": [
                {"location": [35.00005, -15.00002], "distance": 6.0},
                {"location": [35.00055, -15.00102], "distance": 7.5},
                {"location": [34.98000, -15.00500], "distance": 1600.0},  # >60m -> must NOT warp!
                None,  # unmapped bush track
                None,
            ],
        }

    res = snap_points_osrm(pts, profile="driving", off_road_threshold_m=60.0, http_get_fn=fake_osrm)
    assert res["ok"] is True
    assert res["matchedPts"] == 2
    assert res["offRoadPts"] == 3
    assert res["matchedPct"] == 40.0
    assert res["offRoadPct"] == 60.0
    # Verify off-road point #3 kept raw WGS-84 (-15.0050, 35.0050), NOT snapped to 34.9800!
    assert res["snappedPolyline"][2] == [-15.005, 35.005]
    assert len(res["offRoadSegments"]) == 1
    assert len(res["offRoadSegments"][0]) == 3


def test_gemini_maps_grounding_and_osm_fallback(tmp_path: Path) -> None:
    def fake_gemini(url: str, body: dict):
        assert "tools" in body and body["tools"][0] == {"googleMaps": {}}
        assert abs(body["toolConfig"]["retrievalConfig"]["latLng"]["latitude"] - (-15.0000)) < 1e-4
        return {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": json.dumps(
                                    {
                                        "place_name": "示例海岸大道",
                                        "place_type": "landmark",
                                        "province_city": "Example City",
                                        "summary": "合成测试地标区域",
                                    },
                                    ensure_ascii=False,
                                )
                            }
                        ]
                    },
                    "groundingMetadata": {
                        "groundingChunks": [
                            {"maps": {"title": "Example Blvd", "uri": "https://maps.google.com/?cid=123", "placeId": "p1"}}
                        ]
                    },
                }
            ]
        }

    g_res = calibrate_coord_gemini_maps(-15.0000, 35.0000, api_key="test-key", http_post_fn=fake_gemini)
    assert g_res["ok"] is True
    assert g_res["provider"] == "gemini_google_maps"
    assert g_res["placeName"] == "示例海岸大道"
    assert g_res["mapsUri"] == "https://maps.google.com/?cid=123"

    # Batch calibrate falls back to OSM when no Gemini key is provided
    vault = resolve_vault_dir(tmp_path)
    db_path = ensure_vault_schema(vault)
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO stay_point_clusters (center_lat,center_lon,region,needs_gcj02,visit_count,first_seen_utc,last_seen_utc) VALUES (?,?,?,?,?,?,?)",
        (-15.000, 35.000, "mozambique", 0, 8, "2020-01-01T00:00:00Z", "2023-09-30T00:00:00Z"),
    )
    conn.commit()
    conn.close()

    def fake_osm(url: str):
        return {
            "name": "Sample Field Plaza",
            "display_name": "Sample Field Plaza, Example City, Example Region",
            "category": "place",
            "address": {"state": "Example Region", "town": "Example City", "country": "Example"},
        }

    b_res = batch_calibrate_clusters(vault, provider="osm", sleep_sec=0.0, http_get_fn=fake_osm)
    assert b_res["ok"] is True
    assert b_res["updatedCount"] == 1
    assert "Example" in b_res["updated"][0]["placeName"]

    # Free-tier Gemini HTTP 429 on googleMaps tool automatically degrades to grounded OSM + Gemini Free!
    def fake_gemini_free_429(url: str, body: dict):
        if "tools" in body:
            raise urllib.error.HTTPError(url, 429, "Quota exceeded", {}, None)
        return {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": json.dumps(
                                    {
                                        "place_name": "示例城市 · 广场",
                                        "place_type": "city_hub",
                                        "summary": "基于OSM核实地址生成的合成城市标定",
                                    },
                                    ensure_ascii=False,
                                )
                            }
                        ]
                    }
                }
            ]
        }

    hyb = batch_calibrate_clusters(
        vault,
        provider="gemini",
        gemini_api_key="free-key-mock",
        sleep_sec=0.0,
        force=True,
        http_get_fn=fake_osm,
        http_post_fn=fake_gemini_free_429,
    )
    assert hyb["ok"] is True
    assert hyb["provider"] == "osm+gemini_free"
    assert hyb["updatedCount"] == 1
    assert hyb["updated"][0]["placeName"] == "示例城市 · 广场"


def test_mine_site_import_cross_match_and_live_timeline_lookup(tmp_path: Path) -> None:
    cfg = Config.from_env(base_dir=tmp_path)
    vault = resolve_vault_dir(cfg.archive_dir)
    db_path = ensure_vault_schema(vault)

    # Seed one synthetic archived field track passing near (-15.000, 35.000)
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        INSERT INTO tracks (
            track_id, sha256, source, orig_filename, start_utc, end_utc, year, sport, category,
            duration_min, distance_km, avg_hr, max_hr, point_count,
            start_lat, start_lon, end_lat, end_lon, min_lat, max_lat, min_lon, max_lon,
            region, needs_gcj02, gpx_rel_path, simplified_polyline_json
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            "trk001", "sha001", "garmin_cloud_fit", "test.fit", "2023-09-28T08:00:00Z", "2023-09-28T11:00:00Z",
            2023, "tactical", "travel_drive", 180.0, 42.5, 96, 128, 300,
            -15.000, 35.000, -15.006, 35.006, -15.006, -15.000, 35.000, 35.006,
            "mozambique", 0, "gpx/test.gpx", json.dumps([[-15.0002, 35.0001], [-15.004, 35.004]]),
        ),
    )
    conn.commit()
    conn.close()

    # Import CSV with DMS coordinates
    csv_data = (
        "矿点名称,纬度,经度,矿种,证号,品位备注\n"
        "示例野外点A,15°00'00.7\"S,35°00'00.4\"E,测试矿种,DEMO-001,合成测试点位\n"
    ).encode("utf-8")
    imp = import_mine_sites_bytes(vault, "prospects.csv", csv_data)
    assert imp["ok"] is True
    assert imp["imported"] == 1
    assert imp["crossMatch"]["linkedTrackPairs"] == 1

    # Import KML placemark (Point + Polygon boundary)
    kml_data = b"""<?xml version="1.0" encoding="UTF-8"?>
    <kml xmlns="http://www.opengis.net/kml/2.2"><Document>
      <Placemark><name>KML Sample Point</name><description>Synthetic demo point</description>
      <Point><coordinates>35.0040,-15.0040,0</coordinates></Point></Placemark>
      <Placemark><name>KML Sample Polygon</name><description>Synthetic boundary</description>
      <Polygon><outerBoundaryIs><LinearRing><coordinates>
        34.999,-14.999,0 34.999,-15.003,0 35.005,-15.003,0 35.005,-14.999,0 34.999,-14.999,0
      </coordinates></LinearRing></outerBoundaryIs></Polygon></Placemark>
    </Document></kml>"""
    imp2 = import_mine_sites_bytes(vault, "pits.kml", kml_data)
    assert imp2["ok"] is True
    assert imp2["imported"] == 2
    assert imp2["crossMatch"]["linkedTrackPairs"] == 3

    # Verify overview includes point + polygon sites linked onto trk001
    ov = build_tracks_overview(vault, region="mozambique")
    assert ov["ok"] is True
    assert len(ov["mineSites"]) == 3
    poly_site = next(s for s in ov["mineSites"] if s["name"] == "KML Sample Polygon")
    assert poly_site["polygon"] is not None and len(poly_site["polygon"]) == 5
    assert len(ov["tracks"][0]["matchedMineSites"]) == 3

    # Verify live outing event auto-resolves place name from calibrated mine_sites!
    hit = lookup_calibrated_place(cfg.archive_dir, -15.0001, 35.0001)
    assert hit is not None and hit["name"] == "示例野外点A"

    append_mobile_timeline_events(
        cfg,
        [{"tsMs": 1797550000000, "kind": "geofence_enter", "lat": -15.0001, "lon": 35.0001}],
    )
    saved = json.loads((cfg.data_dir / "mobile_timeline.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert saved["place"] == "示例野外点A"

    # Public reference import + promote to custom + delete
    pub_geo = json.dumps(
        {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "geometry": {"type": "Point", "coordinates": [35.0001, -15.0001]},
                    "properties": {"name": "公开参考点", "mineral": "测试矿种", "notes": "USGS公开参考"},
                }
            ],
        }
    ).encode("utf-8")
    imp_pub = import_mine_sites_bytes(vault, "public_ref.geojson", pub_geo, status="public_ref")
    assert imp_pub["ok"] is True
    ov2 = build_tracks_overview(vault, region="mozambique")
    pub_site = next(s for s in ov2["mineSites"] if s["name"] == "公开参考点")
    assert pub_site["status"] == "public_ref"

    up = upsert_mine_site(vault, site_id=pub_site["siteId"], name="我的自定义矿点", lat=-15.0001, lon=35.0001, status="sampled")
    assert up["ok"] is True
    dl = delete_mine_site(vault, pub_site["siteId"])
    assert dl["ok"] is True and dl["deleted"] == 1


def test_import_google_timeline_modern_and_legacy(tmp_path: Path) -> None:
    vault = resolve_vault_dir(tmp_path / "archive")
    ensure_vault_schema(vault)

    # Seed one synthetic mine site so we verify automatic cross-match on timeline import
    upsert_mine_site(vault, name="Synthetic Site X", lat=-15.005, lon=35.005, status="public_ref")

    # 1. Modern Android/iOS on-device Timeline.json (`semanticSegments`)
    modern_payload = {
        "semanticSegments": [
            {
                "startTime": "2025-05-01T08:00:00Z",
                "endTime": "2025-05-01T08:30:00Z",
                "timelinePath": [
                    {"point": "-15.0000°, 35.0000°", "time": "2025-05-01T08:00:00Z"},
                    {"point": "-15.0050°, 35.0050°", "time": "2025-05-01T08:15:00Z"},
                    {"point": "-15.0100°, 35.0100°", "time": "2025-05-01T08:30:00Z"},
                ],
                "activity": {
                    "topCandidate": {"type": "IN_PASSENGER_VEHICLE"},
                    "distanceMeters": 1600,
                },
            },
            {
                "startTime": "2025-05-01T08:35:00Z",
                "endTime": "2025-05-01T10:00:00Z",
                "visit": {
                    "topCandidate": {
                        "placeName": "Demo Field Cafe",
                        "placeLocation": {"latLng": "geo:-15.0101,35.0101"},
                    }
                },
            },
        ]
    }
    raw_modern = json.dumps(modern_payload).encode("utf-8")
    r1 = import_google_timeline_bytes(vault, "Timeline.json", raw_modern)
    assert r1["ok"] is True
    assert r1["tracksInserted"] == 1
    assert r1["visitsParsed"] == 1
    assert r1["clustersCreated"] == 1
    assert r1["crossMatch"] is not None and r1["crossMatch"]["linkedTrackPairs"] == 1

    # Re-importing same file must be idempotent for tracks
    r1_dup = import_google_timeline_bytes(vault, "Timeline.json", raw_modern)
    assert r1_dup["ok"] is True
    assert r1_dup["tracksInserted"] == 0
    assert r1_dup["tracksDuplicateSkipped"] == 1

    # 2. Legacy Google Takeout Semantic Location History (`timelineObjects`)
    legacy_payload = {
        "timelineObjects": [
            {
                "activitySegment": {
                    "startLocation": {"latitudeE7": 302741000, "longitudeE7": 1201551000},
                    "endLocation": {"latitudeE7": 302850000, "longitudeE7": 1201650000},
                    "duration": {"startTimestamp": "2024-03-10T01:00:00Z", "endTimestamp": "2024-03-10T01:25:00Z"},
                    "activityType": "WALKING",
                    "distance": 1500,
                }
            }
        ]
    }
    r2 = import_google_timeline_bytes(vault, "2024_MARCH.json", json.dumps(legacy_payload).encode("utf-8"))
    assert r2["ok"] is True
    assert r2["tracksInserted"] == 1

    ov = build_tracks_overview(vault)
    assert ov["summary"]["totalTracks"] == 2
    assert any(t["source"] == "google_timeline" and t["sport"] == "walking" for t in ov["tracks"])
    assert any(c["placeName"] == "Demo Field Cafe" for c in ov["clusters"])


def test_classify_pitch_football_vs_running_track() -> None:
    import math

    # 1. Synthetic 5-a-side football match: crisscrossing inside 34m x 24m pitch (~0.00022 deg lat x 0.00034 deg lon)
    base_lat, base_lon = 0.0, 0.0
    fb_poly = []
    # Zig-zag back and forth through the pitch interior
    waypoints = [
        (0.00000, 0.00000),
        (0.00010, 0.00015),
        (-0.00008, 0.00002),
        (0.00002, -0.00014),
        (0.00011, 0.00005),
        (-0.00001, 0.00001),
        (-0.00010, -0.00012),
        (0.00000, 0.00000),
    ]
    for rep in range(10):
        for dy, dx in waypoints:
            fb_poly.append([base_lat + dy, base_lon + dx])
    res_fb = classify_pitch_football_track(fb_poly, distance_km=2.6, sport="running")
    assert res_fb["isFootball"] is True
    assert res_fb["detectedSport"] == "football"
    assert res_fb["centerFillPct"] >= 22.0
    assert res_fb["reversalPct"] >= 15.0

    # 2. Synthetic 400m oval track / park loop: 200m x 140m hollow ring (zero center points, zero reversals)
    loop_poly = []
    for i in range(120):
        ang = 2.0 * math.pi * (i / 40.0)
        loop_poly.append([0.00090 * math.sin(ang), 0.00065 * math.cos(ang)])
    res_loop = classify_pitch_football_track(loop_poly, distance_km=4.8, sport="running")
    assert res_loop["isFootball"] is False
    assert res_loop["detectedSport"] == "running"
    assert res_loop["centerFillPct"] < 5.0
    assert res_loop["reversalPct"] < 5.0
