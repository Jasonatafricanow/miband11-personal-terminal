"""Unit tests for Mi Band 11 Football Readiness bridge, SQLite store, GPX engine, Band HR, and Web UI."""

from __future__ import annotations

import asyncio
import json
import math
import threading
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path

from miband_sync.config import Config
from miband_sync.daemon import AutoPushCoordinator, AutoPushStateStore, handle_rpk_command
from miband_sync.football_bridge import (
    build_football_dashboard_data,
    build_football_summary,
    get_football_store,
    save_football_sprint_test,
)
from miband_sync.football_store import (
    analyze_gpx_bytes,
    build_quick_match_from_band_hr,
    generate_demo_gpx_bytes,
    scan_football_inbox,
    wgs84_to_gcj02,
)
from miband_sync.football_web import make_football_handler
from miband_sync.raw_store import HealthRawStore
from miband_sync.xiaomi_proto import RpkAppRef


class _FakeClient:
    def __init__(self) -> None:
        self.replies: list[tuple[str, dict]] = []

    async def reply_rpk_json(self, ref: RpkAppRef, payload: dict) -> None:
        self.replies.append((ref.app_id, payload))


def _make_sample_gpx(*, minutes: int = 35, include_spike: bool = True) -> bytes:
    """Generate a compact 1Hz synthetic 8v8 football GPX with HR and optional GPS/HR artifacts."""
    t0 = datetime(2026, 12, 12, 6, 0, 0, tzinfo=timezone.utc)
    lat0, lon0 = 31.230000, 121.470000
    pts: list[str] = []
    total_sec = minutes * 60
    for s in range(total_sec):
        t = (t0 + timedelta(seconds=s)).strftime("%Y-%m-%dT%H:%M:%SZ")
        # Periodic shuttle runs across a 60x40m pitch (speed ~2-6 m/s)
        phase = s / 18.0
        dx_m = 25.0 * math.sin(phase)
        dy_m = 16.0 * math.cos(phase * 0.7)
        lat = lat0 + dy_m / 111320.0
        lon = lon0 + dx_m / (111320.0 * math.cos(math.radians(lat0)))
        hr = 148 + int(18 * math.sin(s / 40.0))
        if include_spike and s == 300:
            # GPS teleport spike (should be dropped by QC)
            lat += 0.015
            hr = 245  # invalid HR artifact
        pts.append(
            f'<trkpt lat="{lat:.6f}" lon="{lon:.6f}"><time>{t}</time>'
            f'<extensions><gpxtpx:TrackPointExtension><gpxtpx:hr>{hr}</gpxtpx:hr>'
            f'</gpxtpx:TrackPointExtension></extensions></trkpt>'
        )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1" '
        'xmlns:gpxtpx="http://www.garmin.com/xmlschemas/TrackPointExtension/v1">'
        "<trk><name>Saturday 8v8</name><trkseg>"
        + "".join(pts)
        + "</trkseg></trk></gpx>"
    )
    return xml.encode("utf-8")


def test_football_bridge_cold_start_to_baseline_and_trace_roundtrip(tmp_path: Path) -> None:
    cfg = Config.from_env(tmp_path)
    store = HealthRawStore(tmp_path / "health_raw.db")

    # Initially 0/5 cold start
    s0 = build_football_summary(store, cfg)
    assert s0["ok"] is True
    assert s0["pre"]["readyStr"] == "0/5"

    # Save 5 tests with IMU traces -> unlocks Ready Index percentage
    for i in range(5):
        save_football_sprint_test(
            cfg,
            {
                "ts": 1765500000 + i * 3600,
                "r1Dur": 6.1,
                "r2Dur": 6.3,
                "r1PeakG": 2.8,
                "r2PeakG": 2.6,
                "r1Turn": True,
                "r2Turn": True,
                "samples": 240,
                "r1Trace": [0.4, 1.8, 2.8, 1.5],
                "r2Trace": [0.5, 1.7, 2.6, 1.4],
            },
        )
    s5 = build_football_summary(store, cfg)
    assert s5["pre"]["readyStr"].endswith("%")
    assert "基线5次" in s5["pre"]["progress"]

    # Verify daemon command handler processes fb_summary and fb_save_test with trace
    async def _run() -> None:
        client = _FakeClient()
        coord = AutoPushCoordinator(AutoPushStateStore(tmp_path / "state.json"))
        ref = RpkAppRef("com.jason.football", b"\x09")
        await handle_rpk_command(client, store, cfg, coord, ref, json.dumps({"cmd": "fb_summary"}).encode())
        assert len(client.replies) == 1
        assert client.replies[0][1]["pre"]["readyStr"].endswith("%")

        await handle_rpk_command(
            client,
            store,
            cfg,
            coord,
            ref,
            json.dumps(
                {
                    "cmd": "fb_save_test",
                    "ts": 1765600000,
                    "r1Dur": 6.0,
                    "r2Dur": 6.2,
                    "r1PeakG": 2.9,
                    "r2PeakG": 2.7,
                    "r1Trace": [0.3, 2.1, 2.9, 1.2],
                    "r2Trace": [0.4, 2.0, 2.7, 1.1],
                }
            ).encode(),
        )
        assert len(client.replies) == 2
        assert client.replies[1][1]["actionResult"] == "已入库更新基线"

    asyncio.run(_run())

    dash = build_football_dashboard_data(store, cfg)
    assert dash["tests"][0]["ts"] == 1765600000
    assert dash["tests"][0]["trace"]["r1"] == [0.3, 2.1, 2.9, 1.2]
    assert dash["tests"][0]["trace"]["r2"] == [0.4, 2.0, 2.7, 1.1]


def test_gpx_analysis_and_inbox_ingestion(tmp_path: Path) -> None:
    cfg = Config.from_env(tmp_path)
    gpx = _make_sample_gpx(minutes=30, include_spike=True)
    rec = analyze_gpx_bytes(gpx, filename="sat_8v8.gpx", title="周六8v8", tz=cfg.tzinfo)

    assert rec["source"] == "gpx_upload"
    assert rec["title"] == "周六8v8"
    assert rec["dist_km"] > 1.0
    assert rec["avg_hr"] is not None and 120 <= rec["avg_hr"] <= 185
    assert rec["max_hr"] is not None and rec["max_hr"] <= 210  # 245 artifact filtered
    assert rec["max_spd_kmh"] <= 39.0  # GPS spike filtered
    assert rec["moving_min"] is not None and rec["moving_min"] <= rec["active_min"]
    assert rec["peak_accel_mps2"] is not None and 0.0 <= rec["peak_accel_mps2"] <= 5.8
    assert rec["coverage_pct"] is not None and 0.0 < rec["coverage_pct"] <= 100.0
    assert rec["covered_area_m2"] > 0
    assert len(rec["heatmap"]) > 0
    # China coordinates get GCJ-02 offset in local geo metadata, while summary/heatmap contain no raw lat/lon
    assert rec["geo"]["in_china"] is True
    assert abs(rec["geo"]["gcj_lat"] - rec["geo"]["center_lat"]) > 0.0005
    assert "31.230" not in rec["summary"]
    assert "121.470" not in json.dumps(rec["heatmap"])

    # Outside China: wgs84_to_gcj02 is identity
    assert wgs84_to_gcj02(51.5074, -0.1278) == (51.5074, -0.1278)

    # Auto-scan football_inbox/
    inbox = tmp_path / "football_inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    (inbox / "drop_match.gpx").write_bytes(gpx)
    fb = get_football_store(cfg)
    imported = scan_football_inbox(inbox, fb, tz=cfg.tzinfo)
    assert len(imported) == 1
    assert len(fb.list_matches()) == 1

    # Parallel calibration & nearby pitch preset auto-inheritance
    m_id = imported[0]["id"]
    cal = fb.calibrate_match_pitch(
        m_id,
        offset_east_m=6.5,
        offset_north_m=-4.0,
        pitch_dx_m=2.0,
        pitch_dy_m=-1.5,
        pitch_len_m=62.0,
        pitch_wid_m=42.0,
        pitch_rot_deg=12.0,
        tile_source="gaode",
    )
    assert cal["geo"]["offset_east_m"] == 6.5
    assert cal["geo"]["calibrated"] is True
    assert cal["coverage_pct"] > 0

    # New GPX at the same stadium automatically inherits the saved parallel shift & pitch geometry
    gpx2 = _make_sample_gpx(minutes=22, include_spike=False)
    rec2 = analyze_gpx_bytes(gpx2, filename="next_week.gpx", tz=cfg.tzinfo)
    saved2 = fb.upsert_match(rec2)
    assert saved2["geo"].get("preset_applied") is True
    assert saved2["geo"]["offset_east_m"] == 6.5
    assert saved2["geo"]["pitch_len_m"] == 62.0


def test_quick_match_band_hr_and_srpe_fallback(tmp_path: Path) -> None:
    cfg = Config.from_env(tmp_path)
    raw_store = HealthRawStore(tmp_path / "health_raw.db")

    # Populate 40 real activity_minutes rows in health_raw.db for 2026-12-12 14:00-14:39 local time
    start_dt = datetime(2026, 12, 12, 14, 0, tzinfo=cfg.tzinfo)
    with raw_store._connect() as conn:
        for m in range(40):
            ts_ms = int((start_dt + timedelta(minutes=m)).timestamp() * 1000)
            conn.execute(
                """INSERT INTO activity_minutes (device_id, ts_ms, local_date, steps, heart_rate, source, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (cfg.device_id, ts_ms, "2026-12-12", 120, 148 + (m % 15), "nas_ble", "2026-12-12T15:00:00Z"),
            )

    rec_hr = build_quick_match_from_band_hr(
        raw_store,
        device_id=cfg.device_id,
        tz=cfg.tzinfo,
        date_str="2026-12-12",
        start_hhmm="14:00",
        duration_min=60,
        title="周六下午踢球",
        rpe=8,
    )
    assert rec_hr["source"] == "miband11_hr"
    assert rec_hr["avg_hr"] is not None and 145 <= rec_hr["avg_hr"] <= 165
    assert rec_hr["dist_km"] is None  # Never fabricates GPS distance
    assert rec_hr["heatmap"] == []
    assert "手环计步" in rec_hr["summary"]

    # Date with no HR rows -> clean sRPE fallback
    rec_rpe = build_quick_match_from_band_hr(
        raw_store,
        device_id=cfg.device_id,
        tz=cfg.tzinfo,
        date_str="2026-12-10",
        start_hhmm="19:00",
        duration_min=90,
        title="夜场未戴表",
        rpe=7,
    )
    assert rec_rpe["source"] == "manual_rpe"
    assert rec_rpe["avg_hr"] is None
    assert rec_rpe["dist_km"] is None
    assert rec_rpe["cardio_load"] > 0


def test_football_web_http_endpoints(tmp_path: Path) -> None:
    cfg = Config.from_env(tmp_path)
    raw_store = HealthRawStore(tmp_path / "health_raw.db")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_football_handler(cfg, raw_store))
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"
    try:
        # GET / (Porcelain Light HTML)
        html = urllib.request.urlopen(f"{base}/").read().decode("utf-8")
        assert "#eef4f1" in html
        assert "足球状态" in html

        # GET /health
        h = json.loads(urllib.request.urlopen(f"{base}/health").read())
        assert h["ok"] is True

        # POST /api/quick-match
        req = urllib.request.Request(
            f"{base}/api/quick-match",
            data=json.dumps({"date": "2026-12-12", "start": "14:00", "durationMin": 80, "rpe": 7, "title": "测试局"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        qm = json.loads(urllib.request.urlopen(req).read())
        assert qm["ok"] is True
        match_id = qm["match"]["id"]

        # POST /api/upload-gpx
        gpx = _make_sample_gpx(minutes=25, include_spike=False)
        req_gpx = urllib.request.Request(
            f"{base}/api/upload-gpx",
            data=gpx,
            headers={"X-Filename": "demo.gpx", "X-Title": "GPX%E5%AE%9E%E6%B5%8B"},
            method="POST",
        )
        up = json.loads(urllib.request.urlopen(req_gpx).read())
        assert up["ok"] is True
        assert up["match"]["dist_km"] > 0.5

        # POST /api/demo-gpx + POST /api/calibrate-pitch
        req_demo = urllib.request.Request(
            f"{base}/api/demo-gpx",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        demo = json.loads(urllib.request.urlopen(req_demo).read())
        assert demo["ok"] is True
        demo_id = demo["match"]["id"]
        assert demo["match"]["max_spd_kmh"] > 15.0
        assert demo["match"]["peak_accel_mps2"] > 1.0
        assert demo["match"]["coverage_pct"] > 0

        req_cal = urllib.request.Request(
            f"{base}/api/calibrate-pitch",
            data=json.dumps(
                {
                    "id": demo_id,
                    "offset_east_m": 4.0,
                    "offset_north_m": -5.0,
                    "pitch_dx_m": 0.0,
                    "pitch_dy_m": 0.0,
                    "pitch_len_m": 100.0,
                    "pitch_wid_m": 64.0,
                    "pitch_rot_deg": 90.0,
                    "tile_source": "gaode",
                }
            ).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        cal = json.loads(urllib.request.urlopen(req_cal).read())
        assert cal["ok"] is True
        assert cal["match"]["geo"]["offset_east_m"] == 4.0

        # GET /api/data reflects all 3 matches & Band summary uses real match
        data = json.loads(urllib.request.urlopen(f"{base}/api/data").read())
        assert len(data["matches"]) == 3
        band_sum = build_football_summary(raw_store, cfg)
        assert band_sum["match"]["tag"] in ("GPX实录", "手动记录", "手环心率")

        # POST /api/delete-match
        req_del = urllib.request.Request(
            f"{base}/api/delete-match",
            data=json.dumps({"id": match_id}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        dl = json.loads(urllib.request.urlopen(req_del).read())
        assert dl["ok"] is True
    finally:
        srv.shutdown()
        srv.server_close()


def test_gpx_duplicate_timestamp_no_fake_sprint_doppler_metabolic_and_small_sided(tmp_path: Path) -> None:
    """AWU-style 5-a-side GPX with duplicate timestamps + Doppler <speed> must never fabricate 20-36 km/h spikes."""
    t0 = datetime(2024, 4, 21, 13, 33, 44, tzinfo=timezone.utc)
    lat0, lon0 = 37.77490, -122.41940  # Maputo 5-a-side (34x24m)
    m_lat = 111132.0
    m_lon = 111320.0 * math.cos(math.radians(lat0))
    pts_xml: list[str] = []
    x, y = 0.0, 0.0
    for s in range(180):
        t = (t0 + timedelta(seconds=s)).strftime("%Y-%m-%dT%H:%M:%SZ")
        # 5-a-side diagonal sprint burst at s=60..66 (peak 5.3 m/s = 19.1 km/h, launch accel +2.3 m/s^2)
        if s == 60:
            spd = 1.2
        elif s == 61:
            spd = 3.5
        elif s == 62:
            spd = 5.3
        elif s == 63:
            spd = 5.1
        elif s == 64:
            spd = 4.6
        elif s == 65:
            spd = 2.6
        else:
            spd = 1.8 + 0.4 * math.sin(s / 6.0)

        ang = 0.4 if 60 <= s <= 65 else math.sin(s / 11.0) * 2.5
        x = max(-15.0, min(15.0, x + spd * math.cos(ang)))
        y = max(-10.0, min(10.0, y + spd * math.sin(ang)))
        lat = lat0 + y / m_lat
        lon = lon0 + x / m_lon
        pts_xml.append(
            f'<trkpt lat="{lat:.7f}" lon="{lon:.7f}"><time>{t}</time>'
            f'<extensions><speed>{spd:.2f}</speed><hAcc>1.8</hAcc></extensions></trkpt>'
        )
        # Inject duplicate-timestamp trkpt 2.0m away at s=20 & s=100 (previously caused 2.0/0.2 = 36 km/h fake peak!)
        if s in (20, 100):
            pts_xml.append(
                f'<trkpt lat="{(lat + 2.0 / m_lat):.7f}" lon="{lon:.7f}"><time>{t}</time>'
                f'<extensions><speed>1.90</speed><hAcc>3.2</hAcc></extensions></trkpt>'
            )

    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1">'
        "<trk><name>AWU 5v5</name><trkseg>"
        + "".join(pts_xml)
        + "</trkseg></trk></gpx>"
    ).encode("utf-8")

    rec = analyze_gpx_bytes(xml, filename="awu_5v5.gpx", tz=Config.from_env(tmp_path).tzinfo)
    met = rec["metabolic"]
    assert met["dup_ts_dropped"] == 2
    assert met["speed_source"] == "doppler_gpx"
    assert met["pitch_mode"] == "small_sided"
    assert 17.0 <= rec["max_spd_kmh"] <= 19.8  # Real ~19.1 km/h preserved; NO 25-36 km/h duplicate artifact!
    assert rec["sprints"] >= 1
    assert rec["accels"] >= 1
    assert rec["peak_accel_mps2"] >= 1.8
    assert met["hmpd_m"] > 10
    assert met["peak_power_wkg"] >= 20.0
    assert met["metabolic_kcal"] > 5.0

    # Roundtrip persistence in FootballStore (metabolic_json column) + calibration preservation on re-ingest
    fb = get_football_store(Config.from_env(tmp_path))
    saved = fb.upsert_match(rec)
    assert saved["metabolic"]["pitch_mode"] == "small_sided"
    assert saved["metabolic"]["hmpd_m"] == met["hmpd_m"]
    cal = fb.calibrate_match_pitch(
        saved["id"],
        offset_east_m=3.5,
        offset_north_m=-2.0,
        pitch_dx_m=1.0,
        pitch_dy_m=-1.0,
        pitch_len_m=38.0,
        pitch_wid_m=28.0,
        pitch_rot_deg=-20.0,
        tile_source="esri",
        save_preset=False,
    )
    assert cal["geo"]["calibrated"] is True
    re_upserted = fb.upsert_match(rec)
    assert re_upserted["geo"]["calibrated"] is True
    assert re_upserted["geo"]["offset_east_m"] == 3.5

    # Adversarial GPX edge cases: dropped GPS spike + Doppler glitch + hAcc=650m + hr=NaN must NOT fabricate accels/power
    pts_edge: list[str] = []
    for s in range(60):
        t = (t0 + timedelta(seconds=s)).strftime("%Y-%m-%dT%H:%M:%SZ")
        lat = lat0 + (s * 1.5) / m_lat
        lon = lon0
        spd_tag = 1.50
        hacc_tag = 2.0
        hr_tag = "140"
        if s == 20:
            lat += 220.0 / m_lat  # GPS teleport -> dropped
        elif s == 30:
            spd_tag = 10.40       # 1s Doppler glitch on 1.5 m/s jog -> caught by pos_spd cross-check
        elif s == 40:
            hacc_tag = 650.0      # >=500m hAcc -> MUST be dropped by <=25m filter
        elif s == 45:
            hr_tag = "NaN"        # NaN HR -> must not crash
        pts_edge.append(
            f'<trkpt lat="{lat:.7f}" lon="{lon:.7f}"><time>{t}</time>'
            f'<extensions><speed>{spd_tag:.2f}</speed><hAcc>{hacc_tag:.1f}</hAcc><hr>{hr_tag}</hr></extensions></trkpt>'
        )
    xml_edge = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1">'
        "<trk><name>Edge</name><trkseg>" + "".join(pts_edge) + "</trkseg></trk></gpx>"
    ).encode("utf-8")
    rec_edge = analyze_gpx_bytes(xml_edge, filename="edge.gpx", tz=Config.from_env(tmp_path).tzinfo)
    assert rec_edge["accels"] == 0
    assert rec_edge["decels"] == 0
    assert rec_edge["max_spd_kmh"] <= 8.0
    assert rec_edge["metabolic"]["acc_dropped"] >= 1
    assert rec_edge["metabolic"]["peak_power_wkg"] < 15.0

    # 10 Hz GPS pod track (dt=0.1s) MUST still compute real accelerations via ~0.5s lookback window
    pts_10hz: list[str] = []
    y_10 = 0.0
    for k in range(250):  # 25s @ 10 Hz
        t = (t0 + timedelta(milliseconds=k * 100)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        sec = k * 0.1
        # Launch at 5..7s from 1.0 to 6.0 m/s (+2.5 m/s^2)
        if 5.0 <= sec <= 7.0:
            v = 1.0 + 2.5 * (sec - 5.0)
        elif 7.0 < sec <= 9.0:
            v = 6.0
        else:
            v = 1.5
        y_10 += v * 0.1
        pts_10hz.append(
            f'<trkpt lat="{(lat0 + y_10 / m_lat):.7f}" lon="{lon0:.7f}"><time>{t}</time>'
            f'<extensions><speed>{v:.2f}</speed><hAcc>1.5</hAcc></extensions></trkpt>'
        )
    xml_10hz = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1">'
        "<trk><name>10Hz Pod</name><trkseg>" + "".join(pts_10hz) + "</trkseg></trk></gpx>"
    ).encode("utf-8")
    rec_10hz = analyze_gpx_bytes(xml_10hz, filename="pod10hz.gpx", tz=Config.from_env(tmp_path).tzinfo)
    assert rec_10hz["accels"] >= 1
    assert rec_10hz["peak_accel_mps2"] >= 2.0
    assert rec_10hz["metabolic"]["peak_power_wkg"] >= 30.0


def test_unified_multisport_acwr_and_hr_motion_residuals(tmp_path: Path) -> None:
    from miband_sync.intervention_agent import compute_ewma_readiness, compute_hr_motion_residuals
    from miband_sync.raw_store import SportWorkoutRow, SportWorkoutSampleRow

    cfg = Config.from_env(tmp_path)
    store = HealthRawStore(cfg.raw_db_path)

    # Seed 2 recent native band workouts (3 days ago and today) with 1 Hz HR samples
    day_anchor = datetime(2026, 12, 19, 10, 0, tzinfo=cfg.tzinfo)
    for d_off, avg_hr in ((3, 132), (0, 140)):
        st_dt = day_anchor - timedelta(days=d_off)
        st_sec = int(st_dt.timestamp())
        store.upsert_sport_workouts(
            [
                SportWorkoutRow(
                    device_id=cfg.device_id,
                    start_ts_ms=st_sec * 1000,
                    end_ts_ms=(st_sec + 1800) * 1000,
                    duration_sec=1800,
                    exercise_type="walking",
                    title="户外健走",
                    hr_avg=avg_hr,
                    hr_max=avg_hr + 18,
                    distance_m=1600,
                )
            ]
        )
        store.upsert_sport_workout_samples(
            [
                SportWorkoutSampleRow(
                    device_id=cfg.device_id,
                    workout_start_ms=st_sec * 1000,
                    ts_sec=st_sec + i,
                    steps=2,
                    heart_rate=avg_hr,
                    cadence_spm=126,
                    pace_sec_km=600,
                )
                for i in range(0, 1800, 10)
            ]
        )

    # Also seed a kettlebell session in focus_state.json
    kb_ts = int((day_anchor - timedelta(days=1)).timestamp())
    (cfg.data_dir / "focus_state.json").write_text(
        json.dumps({"kbHistory": [{"ts": kb_ts, "durationSec": 300, "reps": 80, "weightKg": 16, "volumeKg": 1280}]}),
        encoding="utf-8",
    )

    dash = build_football_dashboard_data(store, cfg, as_of_date="2026-12-19")
    lt = dash["loadTrend"]
    assert lt["multisport"] is True
    assert lt["sessions_28d"] == 3
    assert lt["acute_7d"] > 0.0 and lt["chronic_28d"] > 0.0

    # compute_ewma_readiness must now receive real non-null acwrRatio (previously dead due to `chronic` key typo!)
    readiness = compute_ewma_readiness(store, cfg, as_of_date="2026-12-19")
    assert readiness["ewmaBaseline"]["acwrRatio"] is not None
    assert readiness["ewmaBaseline"]["acwrRatio"] > 0.0

    # Brage / HR-Flex HR-motion residual analyzer
    base_ms = int(datetime(2026, 12, 18, 8, 0, tzinfo=cfg.tzinfo).timestamp() * 1000)
    act_rows: list[dict] = []
    idx = 0
    # 200 normal worn minutes across intensity 0..6
    for inten, hr_base in ((0, 74), (1, 82), (2, 86), (3, 94), (4, 106), (5, 122), (6, 136)):
        for k in range(30):
            act_rows.append(
                {
                    "ts_ms": base_ms + idx * 60_000,
                    "local_date": "2026-12-18",
                    "heart_rate": hr_base + (k % 5) - 2,
                    "raw_intensity": inten,
                    "steps": inten * 22,
                    "is_worn": 1,
                }
            )
            idx += 1
    # Inject 8-min non-mechanical elevated HR episode (hot shower / stress: intensity=0, steps=0, HR=132 bpm)
    for k in range(8):
        act_rows.append(
            {
                "ts_ms": base_ms + idx * 60_000,
                "local_date": "2026-12-18",
                "heart_rate": 132,
                "raw_intensity": 0,
                "steps": 0,
                "is_worn": 1,
            }
        )
        idx += 1

    res = compute_hr_motion_residuals(act_rows, tz=cfg.tzinfo)
    assert "0" in res["baselineByIntensity"]
    assert 71.0 <= res["baselineByIntensity"]["0"]["medianHr"] <= 77.0
    assert len(res["elevatedEpisodes"]) == 1
    ep = res["elevatedEpisodes"][0]
    assert ep["label"] == "NON_MECH_HR_ELEV"
    assert ep["elevatedMin"] == 8
    assert ep["avgResidualBpm"] >= 50.0

    # Cold-start guardrail: single light workout MUST NOT publish a 3.6x acwrRatio into compute_ewma_readiness
    cfg_cold = Config.from_env(tmp_path / "cold")
    store_cold = HealthRawStore(cfg_cold.raw_db_path)
    st_cold = int(day_anchor.timestamp())
    store_cold.upsert_sport_workouts(
        [
            SportWorkoutRow(
                device_id=cfg_cold.device_id,
                start_ts_ms=st_cold * 1000,
                end_ts_ms=(st_cold + 1200) * 1000,
                duration_sec=1200,
                exercise_type="walking",
                title="轻松散步",
                hr_avg=120,
                hr_max=135,
            )
        ]
    )
    r_cold = compute_ewma_readiness(store_cold, cfg_cold, as_of_date="2026-12-19")
    assert r_cold["ewmaBaseline"]["acwrRatio"] is None

    # Day-1 3-set kettlebell workout on the same day MUST group & withhold cold-start 3.6x acwrRatio
    cfg_kb = Config.from_env(tmp_path / "cold_kb")
    store_kb = HealthRawStore(cfg_kb.raw_db_path)
    (cfg_kb.data_dir / "focus_state.json").write_text(
        json.dumps(
            {
                "kbHistory": [
                    {"ts": st_cold + i * 240, "durationSec": 90, "reps": 30, "weightKg": 16, "volumeKg": 480}
                    for i in range(3)
                ]
            }
        ),
        encoding="utf-8",
    )
    dash_kb = build_football_dashboard_data(store_kb, cfg_kb, as_of_date="2026-12-19")
    assert dash_kb["loadTrend"]["sessions_28d"] == 1
    assert dash_kb["loadTrend"]["active_days_28d"] == 1
    assert dash_kb["loadTrend"]["label"] == "基线积累中"
    assert compute_ewma_readiness(store_kb, cfg_kb, as_of_date="2026-12-19")["ewmaBaseline"]["acwrRatio"] is None

    # PPG HR dropout during mechanical burst MUST break NON_MECH_HR_ELEV chaining across the burst
    ppg_rows = list(act_rows[:210])
    t_ppg = base_ms + 400 * 60_000
    ppg_rows.extend(
        [
            {"ts_ms": t_ppg, "local_date": "2026-12-18", "heart_rate": 130, "raw_intensity": 0, "steps": 0, "is_worn": 1},
            {"ts_ms": t_ppg + 60_000, "local_date": "2026-12-18", "heart_rate": 131, "raw_intensity": 0, "steps": 0, "is_worn": 1},
            {"ts_ms": t_ppg + 120_000, "local_date": "2026-12-18", "heart_rate": None, "raw_intensity": 5, "steps": 115, "is_worn": 1},
            {"ts_ms": t_ppg + 180_000, "local_date": "2026-12-18", "heart_rate": 129, "raw_intensity": 0, "steps": 0, "is_worn": 1},
            {"ts_ms": t_ppg + 240_000, "local_date": "2026-12-18", "heart_rate": 128, "raw_intensity": 0, "steps": 0, "is_worn": 1},
        ]
    )
    assert compute_hr_motion_residuals(ppg_rows, tz=cfg.tzinfo)["elevatedEpisodes"] == []

    # Interval workout rest pauses separated by active runs MUST NOT chain into a fake NON_MECH_HR_ELEV episode
    int_rows = list(act_rows[:210])  # calibrated baseline only
    t_iv = base_ms + 300 * 60_000
    for rep in range(3):
        int_rows.append({"ts_ms": t_iv, "local_date": "2026-12-18", "heart_rate": 132, "raw_intensity": 0, "steps": 0, "is_worn": 1})
        t_iv += 60_000
        for _ in range(2):
            int_rows.append({"ts_ms": t_iv, "local_date": "2026-12-18", "heart_rate": 158, "raw_intensity": 5, "steps": 155, "is_worn": 1})
            t_iv += 60_000
    res_iv = compute_hr_motion_residuals(int_rows, tz=cfg.tzinfo)
    assert res_iv["elevatedEpisodes"] == []


