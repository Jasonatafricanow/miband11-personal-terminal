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


def test_audit_v2_football_acwr_and_brage_fixes(tmp_path: Path) -> None:
    """Adversarial regression suite covering external cross-model audit findings in football_store + intervention_agent."""
    from datetime import datetime, timedelta, timezone
    from zoneinfo import ZoneInfo

    from miband_sync.config import Config
    from miband_sync.football_store import (
        FootballStore,
        _bannister_trimp,
        analyze_gpx_bytes,
        compute_28d_load_trend,
        scan_football_inbox,
    )
    from miband_sync.intervention_agent import compute_ewma_readiness, compute_hr_motion_residuals
    from miband_sync.raw_store import (
        DailySummaryRow,
        HealthRawStore,
        SportWorkoutRow,
        SportWorkoutSampleRow,
    )

    tz = ZoneInfo("Asia/Shanghai")

    # 1) Non-Doppler GPX with Watch6,18 0.995s integer-second collision MUST NOT fabricate 2x (~26 km/h) false sprint
    t0 = datetime(2023, 11, 26, 13, 45, 0, tzinfo=timezone.utc)
    lat0, lon0 = -25.9778, 32.5774
    m_lat = 111132.0
    trkpts: list[str] = []
    # Constant 3.67 m/s (13.2 km/h) jog sampled every 0.995s, floored to integer seconds -> collision at k=15
    pos_m = 0.0
    for k in range(35):
        true_t = k * 0.995
        # Force an exact integer-second floor collision at k=15 and k=16 (same second, 3.67m apart)
        ts_sec = k if k <= 15 else (k - 1)
        t_iso = (t0 + timedelta(seconds=ts_sec)).strftime("%Y-%m-%dT%H:%M:%SZ")
        pos_m += 3.67
        lat = lat0 + (pos_m if k < 20 else (pos_m - 2 * (pos_m - 20 * 3.67))) / m_lat
        hacc = 1.4 if k == 15 else 1.8  # First point has slightly smaller hAcc (the exact old bug trigger!)
        trkpts.append(
            f'<trkpt lat="{lat:.7f}" lon="{lon0:.7f}"><time>{t_iso}</time>'
            f'<extensions><hAcc>{hacc}</hAcc></extensions></trkpt>'
        )
    gpx_nodop = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1">'
        f'<trk><name>NoDopplerCollision</name><trkseg>{"".join(trkpts)}</trkseg></trk></gpx>'
    ).encode("utf-8")
    rec_nd = analyze_gpx_bytes(gpx_nodop, filename="nodop.gpx", tz=tz)
    assert rec_nd["metabolic"]["dup_ts_dropped"] == 1
    assert rec_nd["metabolic"]["velocity_alignment"] == "midpoint"
    assert rec_nd["max_spd_kmh"] < 15.0  # True speed is 13.2 km/h; old bug spiked to >20 km/h!

    # 2) upsert_match MUST recalculate preserved cardio_load when active_min shrinks AND sync calibrated summary text
    fb = FootballStore(tmp_path / "fb.db")
    old_rec = dict(rec_nd)
    old_rec["session_id"] = "gpx_recalc_test"
    old_rec["active_min"] = 47.3
    old_rec["avg_hr"] = 175
    old_rec["max_hr"] = 197
    old_rec["hr_zones"] = {"Z1 热身": 0.0, "Z2 有氧": 0.0, "Z3 节奏": 0.7, "Z4 阈值": 9.0, "Z5 极限": 37.6}
    old_rec["cardio_load"] = round(_bannister_trimp(47.3, 175.0), 1)
    old_rec["load_method"] = "Bannister TRIMP"
    old_rec["total_load"] = round(0.55 * old_rec["cardio_load"] + 0.45 * old_rec["mech_load"], 1)
    saved_old = fb.upsert_match(old_rec)
    fb.calibrate_match_pitch(
        saved_old["id"],
        offset_east_m=0.0, offset_north_m=0.0, pitch_dx_m=0.0, pitch_dy_m=0.0,
        pitch_len_m=40.0, pitch_wid_m=28.0, pitch_rot_deg=0.0, tile_source="esri", save_preset=False,
    )
    new_rec = dict(rec_nd)
    new_rec["session_id"] = "gpx_recalc_test"
    new_rec["active_min"] = 31.9
    new_rec["avg_hr"] = None
    saved_new = fb.upsert_match(new_rec)
    expected_trimp = round(_bannister_trimp(31.9, 175.0), 1)
    assert abs(saved_new["cardio_load"] - expected_trimp) <= 0.2
    assert f"（{saved_new['covered_area_m2']}m²）" in saved_new["summary"]

    # 3) 84d zero-init EWMA ACWR eliminates Day-28->29 rest-day cliff AND separates Internal vs Mechanical
    t_base_ms = int(datetime(2026, 11, 21, 15, 0, tzinfo=tz).timestamp() * 1000)
    matches_cliff = [
        {
            "date": "2026-11-21",
            "title": "OldMatch",
            "start_ts_ms": t_base_ms,
            "end_ts_ms": t_base_ms + 3600_000,
            "cardio_load": 100.0,
            "mech_load": 60.0,
            "total_load": 82.0,
            "burnout": 72,
        }
    ]
    extras_cliff = [
        {
            "date": d_str,
            "title": "Walk",
            "sport": "walking",
            "start_ts_ms": int(datetime.strptime(d_str, "%Y-%m-%d").replace(tzinfo=tz).timestamp() * 1000),
            "end_ts_ms": int(datetime.strptime(d_str, "%Y-%m-%d").replace(tzinfo=tz).timestamp() * 1000) + 1800_000,
            "cardio_load": 10.0,
            "mech_load": 0.0,
            "total_load": 10.0,
            "burnout": 50,
        }
        for d_str in ("2026-12-17", "2026-12-18", "2026-12-19")
    ]
    lt_19 = compute_28d_load_trend(matches_cliff, tz=tz, extra_sessions=extras_cliff, as_of_date="2026-12-19")
    lt_20_rest = compute_28d_load_trend(matches_cliff, tz=tz, extra_sessions=extras_cliff, as_of_date="2026-12-20")
    # Rest day MUST monotonically decrease ACWR (no 0.58 -> 2.40 overnight explosion!)
    assert lt_20_rest["ratio"] < lt_19["ratio"]
    assert lt_19["warmup_days"] == 84
    assert lt_19["basis"] == "internal_cardio_trimp"
    assert "internal" in lt_19 and "mechanical" in lt_19 and lt_19["mechanical"]["has_data"] is True

    # 4) scan_football_inbox fuses 1 Hz Mi Band HR into bare GPX instead of falling back to active_min * 1.15
    from dataclasses import replace

    cfg = replace(Config.from_env(tmp_path / "inbox_fuse"), device_id="dev_fb", timezone="Asia/Shanghai")
    raw_st = HealthRawStore(cfg.data_dir / "health_raw.db")
    st_s = int(t0.timestamp())
    raw_st.upsert_sport_workout_samples(
        [
            SportWorkoutSampleRow(device_id="dev_fb", workout_start_ms=st_s * 1000, ts_sec=st_s + k, heart_rate=168, source="band_sport")
            for k in range(40)
        ]
    )
    inbox = cfg.data_dir / "football_inbox"
    inbox.mkdir(parents=True)
    (inbox / "band_soccer.gpx").write_bytes(gpx_nodop)
    fb2 = FootballStore(cfg.data_dir / "football.db")
    imp = scan_football_inbox(inbox, fb2, tz=tz, raw_store=raw_st, device_id="dev_fb")
    assert len(imp) == 1
    assert imp[0]["avg_hr"] == 168
    assert imp[0]["load_method"] == "Bannister TRIMP"
    assert imp[0]["source"] == "gpx_fused_miband"

    # 5) Brage 3-tier context separation catches nocturnal 98 bpm fever (SLEEP_HR_ELEV) and isolates post-workout EPOC
    base_ms = int(datetime(2026, 12, 18, 0, 0, tzinfo=tz).timestamp() * 1000)
    sleep_win = (base_ms, base_ms + 360 * 60_000)
    wk_win = (base_ms + 600 * 60_000, base_ms + 630 * 60_000)
    rows_3t: list[dict[str, object]] = []
    for m in range(720):
        ts_m = base_ms + m * 60_000
        if m < 360:
            # Sleep baseline ~63 bpm, except nocturnal 10-min fever spike at 98 bpm (m=200..209)
            hr_v = 98 if 200 <= m <= 209 else (62 + (m % 3))
        elif 600 <= m <= 630:
            hr_v = 145
        elif 631 <= m <= 650:
            # Post-workout EPOC recovery (20 min @ 112 bpm) -> MUST be classified POST_WORKOUT_RECOVERY, not NON_MECH_HR_ELEV
            hr_v = 112
        else:
            # Awake sedentary baseline ~80 bpm
            hr_v = 78 + (m % 5)
        inten = 4 if 600 <= m <= 630 else 0
        steps = 120 if 600 <= m <= 630 else 0
        rows_3t.append({"ts_ms": ts_m, "local_date": "2026-12-18", "heart_rate": hr_v, "raw_intensity": inten, "steps": steps, "is_worn": 1})
    res_3t = compute_hr_motion_residuals(rows_3t, tz=tz, sleep_windows=[sleep_win], workout_windows=[wk_win])
    assert res_3t["contextBaselines"]["sleep"]["medianHr"] <= 65.0
    assert res_3t["contextBaselines"]["awake_sedentary"]["medianHr"] >= 78.0
    sleep_eps = [e for e in res_3t["elevatedEpisodes"] if e["label"] == "SLEEP_HR_ELEV"]
    awake_eps = [e for e in res_3t["elevatedEpisodes"] if e["label"] == "NON_MECH_HR_ELEV"]
    assert len(sleep_eps) == 1 and sleep_eps[0]["peakHr"] == 98
    assert awake_eps == []  # Post-workout recovery was NOT misclassified as unexplained stress!
    assert len(res_3t["postWorkoutRecoveryEpisodes"]) == 1

    # 6) Mature ACWR >= 1.50 deducts score in compute_ewma_readiness
    cfg_r = replace(Config.from_env(tmp_path / "acwr_rd"), device_id="dev_r", timezone="Asia/Shanghai")
    st_r = HealthRawStore(cfg_r.data_dir / "health_raw.db")
    d_base = datetime(2026, 12, 19, tzinfo=tz)
    for back in range(10):
        dt_d = d_base - timedelta(days=back)
        ds = dt_d.strftime("%Y-%m-%d")
        st_r.upsert_daily_summaries(
            [
                DailySummaryRow(
                    device_id="dev_r", day_date=ds, ts_ms=int(dt_d.timestamp() * 1000),
                    steps=6000, hr_resting=60, hr_avg=72, hr_min=55, hr_max=110,
                    spo2_avg=98, spo2_min=96, spo2_max=99, stress_avg=35, stress_min=20, stress_max=55,
                    calories=300, active_calories=300, standing=10, recovery_hours=12, vitality_current=60, source="t",
                )
            ]
        )
    # Add 3 recent workouts in last 3 days (zero prior history -> mature high ACWR >= 1.50!)
    for back in (2, 1, 0):
        dt_w = d_base - timedelta(days=back) + timedelta(hours=10)
        st_ms_w = int(dt_w.timestamp() * 1000)
        st_r.upsert_sport_workouts(
            [
                SportWorkoutRow(
                    device_id="dev_r", start_ts_ms=st_ms_w, end_ts_ms=st_ms_w + 3600_000,
                    duration_sec=3600, file_subtype=0x16, exercise_type="running", title="跑步",
                    hr_avg=162, has_gps=0, source="band_sport",
                )
            ]
        )
    rd_acwr = compute_ewma_readiness(st_r, cfg_r, as_of_date="2026-12-19")
    assert rd_acwr["ewmaBaseline"]["acwrRatio"] is not None and rd_acwr["ewmaBaseline"]["acwrRatio"] >= 1.5
    assert any(b["factor"] == "acwr" and b["delta"] <= -6 for b in rd_acwr["scoreBreakdown"])

    # 7) Cycle-1 Batch B regression guards:
    # 7a) HR-less GPX stub MUST NOT mask overlapping extra_sessions real 1 Hz TRIMP in compute_28d_load_trend
    t_stub_ms = int(datetime(2026, 12, 19, 16, 0, tzinfo=tz).timestamp() * 1000)
    stub_matches = [
        {
            "date": "2026-12-19",
            "title": "BareGPX",
            "start_ts_ms": t_stub_ms,
            "end_ts_ms": t_stub_ms + 3600_000,
            "avg_hr": None,
            "load_method": "GPS 时长估算 (无心率)",
            "cardio_load": 40.0,
            "mech_load": 50.0,
            "total_load": 44.5,
            "burnout": 60,
        }
    ]
    real_band_ex = [
        {
            "date": "2026-12-19",
            "title": "手环足球",
            "sport": "soccer",
            "start_ts_ms": t_stub_ms + 30_000,
            "end_ts_ms": t_stub_ms + 3600_000,
            "cardio_load": 140.0,
            "mech_load": 0.0,
            "total_load": 140.0,
            "burnout": 85,
        }
    ]
    lt_stub = compute_28d_load_trend(stub_matches, tz=tz, extra_sessions=real_band_ex, as_of_date="2026-12-19")
    assert lt_stub["sessions_28d"] == 1  # No double-count!
    assert lt_stub["history"][0]["cardio"] == 140.0  # Real TRIMP replaced 40.0 fake GPS estimate!

    # 7b) Custom (hr_rest, hr_max) TRIMP preserved linearly on upsert_match + zero active_min zeros cardio_load
    custom_rec = dict(rec_nd)
    custom_rec["session_id"] = "gpx_custom_trimp"
    custom_rec["active_min"] = 40.0
    custom_rec["avg_hr"] = 160
    custom_rec["max_hr"] = 185
    custom_rec["hr_zones"] = {"Z1 热身": 5.0, "Z2 有氧": 10.0, "Z3 节奏": 15.0, "Z4 阈值": 10.0, "Z5 极限": 0.0}
    custom_trimp_40 = round(_bannister_trimp(40.0, 160.0, hr_rest=48.0, hr_max=198.0), 1)
    custom_rec["cardio_load"] = custom_trimp_40
    custom_rec["load_method"] = "Bannister TRIMP"
    fb.upsert_match(custom_rec)
    re_same = dict(rec_nd, session_id="gpx_custom_trimp", active_min=40.0, avg_hr=None)
    assert fb.upsert_match(re_same)["cardio_load"] == custom_trimp_40  # Unchanged custom TRIMP preserved!
    re_zero = dict(rec_nd, session_id="gpx_custom_trimp", active_min=0.0, avg_hr=None)
    res_zero = fb.upsert_match(re_zero)
    assert res_zero["cardio_load"] == 0.0 and sum(res_zero["hr_zones"].values()) == 0.0

    # 7c) Legacy single-series Brage mode preserves distinct b=0 vs b=1 baselines; 3-tier mode NEVER cross-fallbacks
    legacy_rows = (
        [{"ts_ms": base_ms + i * 60_000, "local_date": "2026-12-18", "heart_rate": 62, "raw_intensity": 0, "steps": 0, "is_worn": 1} for i in range(25)]
        + [{"ts_ms": base_ms + (25 + i) * 60_000, "local_date": "2026-12-18", "heart_rate": 86, "raw_intensity": 1, "steps": 5, "is_worn": 1} for i in range(25)]
    )
    res_leg = compute_hr_motion_residuals(legacy_rows, tz=tz)
    assert res_leg["baselineByIntensity"]["0"]["medianHr"] == 62.0
    assert res_leg["baselineByIntensity"]["1"]["medianHr"] == 86.0
    assert res_leg["elevatedEpisodes"] == []  # b=1 @ 86 bpm MUST NOT trigger against b=0 @ 62 bpm!

    # Sparse sleep (<15 min) in 3-tier mode MUST NOT cross-fallback onto awake baseline (and vice versa)
    sparse_sleep_win = (base_ms, base_ms + 8 * 60_000, "2026-12-19")
    res_sp = compute_hr_motion_residuals(
        [{"ts_ms": base_ms + i * 60_000, "local_date": "2026-12-18", "heart_rate": 115 if i < 6 else 70, "raw_intensity": 0, "steps": 0, "is_worn": 1} for i in range(30)],
        tz=tz,
        sleep_windows=[sparse_sleep_win],
    )
    assert "sleep" not in res_sp["contextBaselines"]
    assert res_sp["elevatedEpisodes"] == []  # No false cross-context scoring!

    # 7d) Pre-midnight sleep fever (localDate=12-18, wakeDate=12-19) sets wakeDate="2026-12-19"
    pm_base_ms = int(datetime(2026, 12, 18, 23, 0, tzinfo=tz).timestamp() * 1000)
    pm_sleep_win = (pm_base_ms, pm_base_ms + 420 * 60_000, "2026-12-19")
    pm_rows = [
        {
            "ts_ms": pm_base_ms + m * 60_000,
            "local_date": "2026-12-18" if m < 60 else "2026-12-19",
            "heart_rate": 100 if 15 <= m <= 24 else 62,
            "raw_intensity": 0,
            "steps": 0,
            "is_worn": 1,
        }
        for m in range(420)
    ]
    res_pm = compute_hr_motion_residuals(pm_rows, tz=tz, sleep_windows=[pm_sleep_win])
    pm_eps = [e for e in res_pm["elevatedEpisodes"] if e["label"] == "SLEEP_HR_ELEV"]
    assert len(pm_eps) == 1
    assert pm_eps[0]["localDate"] == "2026-12-18"
    assert pm_eps[0]["wakeDate"] == "2026-12-19"

    # 7e) _fuse_band_hr_into_points refuses partial leak (<10% match) and handles unsorted GPX
    from miband_sync.football_store import _fuse_band_hr_into_points

    raw_unsorted = [
        (t0 + timedelta(seconds=k), 30.397, 120.263, None, None, 2.0)
        for k in list(range(20, 40)) + list(range(0, 20))
    ]
    fused_u, ok_u = _fuse_band_hr_into_points(raw_unsorted, raw_st, "dev_fb")
    assert ok_u is True and all(p[3] == 168.0 for p in fused_u)
    raw_far = [(t0 + timedelta(seconds=k if k < 2 else 5000 + k), 30.397, 120.263, None, None, 2.0) for k in range(30)]
    fused_p, ok_p = _fuse_band_hr_into_points(raw_far, raw_st, "dev_fb")
    assert ok_p is False and all(p[3] is None for p in fused_p)  # Zero partial HR leak!

    # 8) Cycle-2 guard: valid match with 85% PPG HR validity (old_zones_sum=51 < old_active=60) MUST NOT inflate cardio_load,
    #    while corrupted pre-v2 row (old_zones_sum=47.3 > old_active=31.9 * 1.10) IS healed cleanly!
    valid_ppg = dict(rec_nd)
    valid_ppg["session_id"] = "gpx_partial_ppg_ok"
    valid_ppg["active_min"] = 60.0
    valid_ppg["avg_hr"] = 165
    valid_ppg["max_hr"] = 188
    valid_ppg["hr_zones"] = {"Z1 热身": 1.0, "Z2 有氧": 5.0, "Z3 节奏": 15.0, "Z4 阈值": 20.0, "Z5 极限": 10.0}  # sum=51.0 (85%)
    valid_ppg["cardio_load"] = 140.0
    valid_ppg["load_method"] = "Bannister TRIMP"
    fb.upsert_match(valid_ppg)
    re_ppg = fb.upsert_match(dict(rec_nd, session_id="gpx_partial_ppg_ok", active_min=60.0, avg_hr=None))
    assert re_ppg["cardio_load"] == 140.0  # ZERO +17.6% inflation!
    assert sum(re_ppg["hr_zones"].values()) == 51.0

    corrupt_v1 = dict(rec_nd)
    corrupt_v1["session_id"] = "gpx_corrupt_v1_heal"
    corrupt_v1["active_min"] = 31.9  # Already shrunk by v1 without rescaling cardio_load!
    corrupt_v1["avg_hr"] = 175
    corrupt_v1["max_hr"] = 197
    corrupt_v1["hr_zones"] = {"Z1 热身": 0.0, "Z2 有氧": 0.0, "Z3 节奏": 0.7, "Z4 阈值": 9.0, "Z5 极限": 37.6}  # sum=47.3
    corrupt_v1["cardio_load"] = 153.7
    corrupt_v1["load_method"] = "Bannister TRIMP"
    fb.upsert_match(corrupt_v1)
    healed_v1 = fb.upsert_match(dict(rec_nd, session_id="gpx_corrupt_v1_heal", active_min=31.9, avg_hr=None))
    assert abs(healed_v1["cardio_load"] - 103.7) <= 0.2  # Healed from 153.7 -> 103.7!



