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


def _make_sample_gpx(*, minutes: int = 35, include_spike: bool = True, day_offset: int = 0) -> bytes:
    """Generate a compact 1Hz synthetic 8v8 football GPX with HR and optional GPS/HR artifacts."""
    t0 = datetime(2026, 12, 12, 6, 0, 0, tzinfo=timezone.utc) + timedelta(days=day_offset)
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

    # New GPX at the same stadium next week automatically inherits the saved parallel shift & pitch geometry
    gpx2 = _make_sample_gpx(minutes=22, include_spike=False, day_offset=7)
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
        # GET / (Unified Clinical Ledger & Spine HTML)
        html = urllib.request.urlopen(f"{base}/").read().decode("utf-8")
        assert "#F8F7F3" in html
        assert "健康检视台" in html
        assert "health-data-interpretation" in html

        # GET /health
        h = json.loads(urllib.request.urlopen(f"{base}/health").read())
        assert h["ok"] is True

        # POST /api/quick-match (distinct match date 2026-12-11 so it doesn't overlap 2026-12-12 GPX upload)
        req = urllib.request.Request(
            f"{base}/api/quick-match",
            data=json.dumps({"date": "2026-12-11", "start": "14:00", "durationMin": 80, "rpe": 7, "title": "测试局"}).encode(),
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
            headers={
                "Content-Type": "application/octet-stream",
                "X-Filename": "demo.gpx",
                "X-Title": "GPX%E5%AE%9E%E6%B5%8B",
            },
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
    lat0, lon0 = 0.00000, 0.00000  # Synthetic 5-a-side (34x24m)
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
    lat0, lon0 = 0.0000, 0.0000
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

    fb_corrupt = FootballStore(tmp_path / "fb_corrupt.db")
    corrupt_v1 = dict(rec_nd)
    corrupt_v1["session_id"] = "gpx_corrupt_v1_heal"
    corrupt_v1["active_min"] = 31.9  # Already shrunk by v1 without rescaling cardio_load!
    corrupt_v1["avg_hr"] = 175
    corrupt_v1["max_hr"] = 197
    corrupt_v1["hr_zones"] = {"Z1 热身": 0.0, "Z2 有氧": 0.0, "Z3 节奏": 0.7, "Z4 阈值": 9.0, "Z5 极限": 37.6}  # sum=47.3
    corrupt_v1["cardio_load"] = 153.7
    corrupt_v1["load_method"] = "Bannister TRIMP"
    fb_corrupt.upsert_match(corrupt_v1)
    healed_v1 = fb_corrupt.upsert_match(dict(rec_nd, session_id="gpx_corrupt_v1_heal", active_min=31.9, avg_hr=None))
    assert abs(healed_v1["cardio_load"] - 103.7) <= 0.2  # Healed from 153.7 -> 103.7!


def test_v3_dual_watch_merge_backfill_cross52m_and_brage_windows(tmp_path: Path) -> None:
    """v3 regressions: Major-1 (Path A/B + out-of-order FIT HR backfill + back-to-back guard), Major-3 (all 4 sites),
    Minor-1 (Brage football/KB windows), Minor-3 (sleep_hr_elevation deterministic policy)."""
    from zoneinfo import ZoneInfo
    from miband_sync.football_store import FootballStore, compute_28d_load_trend, scan_football_inbox
    from miband_sync.intervention_agent import _deterministic_policy_decision, evaluate_hr_motion_residuals
    from miband_sync.raw_store import ActivityMinuteRow, SportWorkoutSampleRow

    tz = ZoneInfo("Asia/Shanghai")
    cfg = Config.from_env(tmp_path)
    raw_st = HealthRawStore(cfg.raw_db_path)
    fb = FootballStore(cfg.data_dir / "football.db")
    inbox = cfg.data_dir / "football_inbox"
    inbox.mkdir(parents=True, exist_ok=True)

    def _gpx_track(t0_sec: int, dur_sec: int, *, hr: int | None = None, small_sided_sprint: bool = False) -> bytes:
        lat0, lon0 = 0.00000, 0.00000
        m_lat = 111132.0
        m_lon = 111320.0 * math.cos(math.radians(lat0))
        pts = []
        x, y = 0.0, 0.0
        for s in range(dur_sec):
            t_str = datetime.fromtimestamp(t0_sec + s, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            if small_sided_sprint:
                # 36m small-sided pitch with a 5.1 m/s (18.4 km/h) burst (sprint under 16.5, NOT under 19.8!)
                spd = 5.1 if 40 <= s <= 45 else 1.5
                x = (x + spd * 0.7) % 34.0
                y = (y + spd * 0.5) % 24.0
                ext_spd = f"<speed>{spd:.2f}</speed>"
            else:
                x = 18.0 * math.sin(s / 15.0)
                y = 12.0 * math.cos(s / 19.0)
                ext_spd = ""
            lat = lat0 + y / m_lat
            lon = lon0 + x / m_lon
            ext_hr = f"<gpxtpx:TrackPointExtension><gpxtpx:hr>{hr}</gpxtpx:hr></gpxtpx:TrackPointExtension>" if hr else ""
            ext = f"<extensions>{ext_spd}{ext_hr}</extensions>" if (ext_spd or ext_hr) else ""
            pts.append(f'<trkpt lat="{lat:.7f}" lon="{lon:.7f}"><time>{t_str}</time>{ext}</trkpt>')
        return (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1" '
            'xmlns:gpxtpx="http://www.garmin.com/xmlschemas/TrackPointExtension/v1">'
            "<trk><trkseg>" + "".join(pts) + "</trkseg></trk></gpx>"
        ).encode("utf-8")

    # 1) Major-1 Path A: Batch 1 bare GPX + passive activity_minutes (145 bpm, 1min_band)
    #    -> Batch 2 overwrites SAME filename with 1 Hz <gpxtpx:hr> (172 bpm, 1hz_track)
    t_a = int(datetime(2026, 12, 18, 19, 0, tzinfo=tz).timestamp())
    raw_st.upsert_activity_minutes(
        [
            ActivityMinuteRow(
                device_id=cfg.device_id, ts_ms=(t_a + m * 60) * 1000, local_date="2026-12-18",
                steps=95, heart_rate=145, spo2=None, stress=None,
                distance_cm=7000, active_calories=8, energy=80, raw_kind=1, raw_intensity=80, is_worn=1, source="band",
            )
            for m in range(22)
        ]
    )
    gpx_file = inbox / "20261218T110000Z_soccer.gpx"
    gpx_file.write_bytes(_gpx_track(t_a, 1200, hr=None))
    scan_football_inbox(inbox, fb, tz=tz, raw_store=raw_st, device_id=cfg.device_id)
    m_b1 = fb.list_matches(limit=20)
    assert len(m_b1) == 1
    assert m_b1[0]["avg_hr"] == 145
    assert m_b1[0]["metabolic"]["hr_resolution"] == "1min_band"
    # User calibrates pitch to 68m (crossing 52m!) before Batch 2 arrives
    fb.calibrate_match_pitch(
        m_b1[0]["id"],
        offset_east_m=2.0, offset_north_m=-1.0, pitch_dx_m=0.0, pitch_dy_m=0.0,
        pitch_len_m=68.0, pitch_wid_m=45.0, pitch_rot_deg=0.0, tile_source="esri", save_preset=False,
    )
    # Batch 2 overwrites same filename with 1 Hz HR=172 (Site 4 migration + Path A zero duplication!)
    gpx_file.write_bytes(_gpx_track(t_a, 1200, hr=172))
    scan_football_inbox(inbox, fb, tz=tz, raw_store=raw_st, device_id=cfg.device_id)
    m_b2 = fb.list_matches(limit=20)
    assert len(m_b2) == 1  # ZERO duplicate row!
    assert m_b2[0]["avg_hr"] == 172
    assert m_b2[0]["metabolic"]["hr_resolution"] == "1hz_track"
    assert m_b2[0]["geo"]["calibrated"] is True and m_b2[0]["geo"]["pitch_len_m"] == 68.0
    assert m_b2[0]["metabolic"]["pitch_mode"] == "full_pitch"
    assert m_b2[0]["metabolic"]["metrics_recomputed"] is True

    # 2) Major-1 Path B: Dual-watch FR935 fit_ (priority 4) vs Mi Band gpx_ (priority 3) in BOTH orders + back-to-back guard
    # 2a) fit_ arrives AFTER gpx_ (without HR) -> fit_ replaces gpx_, inherits 172 bpm HR, 1 row in DB!
    fit_rec = dict(m_b2[0])
    fit_rec["session_id"] = "fit_dualwatch01"
    fit_rec["source"] = "garmin_fit_upload"
    fit_rec["date_str"] = fit_rec["date"]
    fit_rec["avg_hr"] = None
    fit_rec["max_hr"] = None
    fit_rec["cardio_load"] = round(fit_rec["active_min"] * 1.15, 1)
    fit_rec["load_method"] = "GPS 时长估算 (无心率)"
    fit_rec["metabolic"] = {**(fit_rec["metabolic"] or {}), "hr_resolution": "none"}
    saved_fit = fb.upsert_match(fit_rec)
    assert len(fb.list_matches(limit=20)) == 1
    assert saved_fit["session_id"] == "fit_dualwatch01"
    assert saved_fit["avg_hr"] == 172  # Inherited from Mi Band 1 Hz GPX!
    assert saved_fit["metabolic"]["hr_merged_from"] == m_b2[0]["session_id"]

    # 2b) Mi Band gpx_ arrives AFTER fit_ already exists -> MUST NOT create duplicate 2nd row!
    scan_football_inbox(inbox, fb, tz=tz, raw_store=raw_st, device_id=cfg.device_id)
    assert len(fb.list_matches(limit=20)) == 1

    # 2c) Back-to-back consecutive matches separated by 5-min break (19:00-19:20 vs 19:25-19:45) MUST stay 2 rows!
    t_b2b = t_a + 1500  # starts 5 min AFTER 1200s match ends
    rec_b2b = analyze_gpx_bytes(_gpx_track(t_b2b, 1200, hr=162), filename="game2.gpx", tz=tz)
    fb.upsert_match(rec_b2b)
    assert len(fb.list_matches(limit=20)) == 2

    # 2d) Out-of-order FIT-before-Band-HR backfill (`backfill_pending_match_hr` upgrades HR-less fit_ once 00_v9 arrives!)
    t_oo = int(datetime(2026, 12, 19, 15, 0, tzinfo=tz).timestamp())
    oo_gpx = _gpx_track(t_oo, 900, hr=None)
    raw_sports_dir = cfg.data_dir / "raw_sports"
    raw_sports_dir.mkdir(parents=True, exist_ok=True)
    (raw_sports_dir / "20261219T070000Z_oo123456.gpx").write_bytes(oo_gpx)
    rec_oo = analyze_gpx_bytes(oo_gpx, filename="20261219T070000Z_oo123456.gpx", tz=tz)
    rec_oo["session_id"] = "fit_outoforder1"
    rec_oo["source"] = "garmin_fit_upload"
    rec_oo["geo"]["source_path"] = "raw_sports/20261219T070000Z_oo123456.gpx"
    saved_oo = fb.upsert_match(rec_oo)
    assert saved_oo["avg_hr"] is None
    # Later Mi Band 00_v9 1 Hz samples arrive
    raw_st.upsert_sport_workout_samples(
        [
            SportWorkoutSampleRow(
                device_id=cfg.device_id, workout_start_ms=t_oo * 1000, ts_sec=t_oo + s,
                steps=2, heart_rate=170, dist_dm=15, cadence_spm=150, source="band_sport",
            )
            for s in range(900)
        ]
    )
    upgraded = fb.backfill_pending_match_hr(
        raw_st, device_id=cfg.device_id, tz=tz, min_ts_ms=(t_oo - 600) * 1000, max_ts_ms=(t_oo + 3600) * 1000
    )
    assert len(upgraded) == 1
    assert upgraded[0]["session_id"] == "fit_outoforder1"
    assert upgraded[0]["avg_hr"] == 170
    assert upgraded[0]["metabolic"]["hr_resolution"] == "1hz_band"

    # 2e) Defense-in-depth dedup inside compute_28d_load_trend even if caller passes two overlapping match dicts
    dup_a = {
        "session_id": "fit_dup1", "source": "garmin_fit_upload", "date": "2026-12-18",
        "start_ts_ms": t_a * 1000, "end_ts_ms": (t_a + 1800) * 1000, "title": "FIT",
        "active_min": 30.0, "avg_hr": None, "cardio_load": 34.5, "mech_load": 20.0, "total_load": 28.0,
        "conf_score": 90, "metabolic": {"hr_resolution": "none"},
    }
    dup_b = {
        "session_id": "gpx_dup1", "source": "gpx_upload", "date": "2026-12-18",
        "start_ts_ms": (t_a + 60) * 1000, "end_ts_ms": (t_a + 1740) * 1000, "title": "GPX",
        "active_min": 28.0, "avg_hr": 170, "cardio_load": 92.0, "mech_load": 15.0, "total_load": 57.4,
        "conf_score": 88, "metabolic": {"hr_resolution": "1hz_track"},
    }
    lt_dd = compute_28d_load_trend([dup_a, dup_b], tz=tz, as_of_date="2026-12-18")
    assert lt_dd["sessions_28d"] == 1
    # FIT (30 min) borrowed GPX's (28 min, 92.0) superior 1 Hz HR load proportionally rescaled (~98.6)!
    assert abs(lt_dd["history"][0]["cardio"] - round(92.0 * 30.0 / 28.0, 1)) <= 0.2

    # 2f) Equal-priority equal-HR-rank overlapping files in football_inbox/ MUST NOT ping-pong or churn matches.id!
    fb_pp = FootballStore(tmp_path / "fb_pingpong.db")
    inbox_pp = tmp_path / "inbox_pp"
    inbox_pp.mkdir()
    (inbox_pp / "a.gpx").write_bytes(_gpx_track(t_a, 600, hr=166))
    (inbox_pp / "b.gpx").write_bytes(_gpx_track(t_a + 10, 600, hr=168))
    scan_football_inbox(inbox_pp, fb_pp, tz=tz)
    first_m = fb_pp.list_matches(limit=10)
    assert len(first_m) == 1
    first_id, first_sid = first_m[0]["id"], first_m[0]["session_id"]
    imp_again = scan_football_inbox(inbox_pp, fb_pp, tz=tz)
    second_m = fb_pp.list_matches(limit=10)
    assert len(second_m) == 1
    assert second_m[0]["id"] == first_id and second_m[0]["session_id"] == first_sid  # ZERO ping-pong / id churn!
    assert imp_again == []  # Defeated file not re-reported as newly imported!

    # 2g) 00_v9-only batch in ingest_mobile_raw_bins MUST trigger backfill_pending_match_hr (even >48h old!)
    import base64 as _b64
    import struct as _st
    import zlib as _zl
    from miband_sync.mobile_bridge import ingest_mobile_raw_bins

    cfg_v9 = Config.from_env(tmp_path / "v9_only_bf")
    raw_v9 = HealthRawStore(cfg_v9.raw_db_path)
    fb_v9 = FootballStore(cfg_v9.data_dir / "football.db")
    t_old = int(datetime(2026, 12, 10, 18, 0, tzinfo=tz).timestamp())  # >48h old!
    old_gpx = _gpx_track(t_old, 600, hr=None)
    rs_v9 = cfg_v9.data_dir / "raw_sports"
    rs_v9.mkdir(parents=True, exist_ok=True)
    (rs_v9 / "20261210T100000Z_oldfit.gpx").write_bytes(old_gpx)
    rec_old = analyze_gpx_bytes(old_gpx, filename="20261210T100000Z_oldfit.gpx", tz=tz)
    rec_old["session_id"] = "fit_oldmatch01"
    rec_old["source"] = "garmin_fit_upload"
    rec_old["geo"]["source_path"] = "raw_sports/20261210T100000Z_oldfit.gpx"
    fb_v9.upsert_match(rec_old)
    assert fb_v9.get_match_by_session_id("fit_oldmatch01")["avg_hr"] is None
    # Build a standalone 01_16_00_v9.bin details-only batch (no Summary, no GPS, no DailyDetails)
    fid_det = _st.pack("<IbBB", t_old, 32, 9, (1 << 7) | (0x16 << 2) | 0)
    det_body = bytearray(fid_det + b"\x00" * 12)  # 7B fileId + 12B header = pos 19
    det_body += _st.pack("<IIBIIIH", 600, t_old, 0x7F, 900, 600, 1200, 420)  # 23B segment header
    for _ in range(600):
        rec25 = bytearray(25)
        rec25[0] = 0x12  # active + 2 steps
        rec25[1] = 171   # 1 Hz HR = 171 bpm
        _st.pack_into("<HH", rec25, 6, 15, 75)
        rec25[14] = 150
        _st.pack_into("<H", rec25, 15, 420)
        det_body += rec25
    det_blob = bytes(det_body) + _st.pack("<I", _zl.crc32(det_body) & 0xFFFFFFFF)
    ingest_mobile_raw_bins(
        raw_v9,
        cfg_v9,
        [{"fileIdB64": _b64.b64encode(fid_det).decode(), "dataB64": _b64.b64encode(det_blob).decode()}],
    )
    upgraded_old = fb_v9.get_match_by_session_id("fit_oldmatch01")
    assert upgraded_old["avg_hr"] == 171
    assert upgraded_old["metabolic"]["hr_resolution"] == "1hz_band"

    # 2h) _fuse_band_hr_into_points duration-based min_dense works on BOTH 10 Hz pod AND 0.2 Hz sparse GPX,
    #     AND ignores `source='garmin_935_fit'` rows in sport_workout_samples!
    from miband_sync.football_store import _fuse_band_hr_into_points

    raw_f9 = HealthRawStore(tmp_path / "f9_hr.db")
    t_f9 = int(datetime(2026, 12, 18, 10, 0, tzinfo=tz).timestamp())
    # Poison sport_workout_samples with garmin_935_fit upsampled HR + passive activity_minutes (140 bpm)
    raw_f9.upsert_sport_workout_samples(
        [
            SportWorkoutSampleRow(
                device_id="dev9", workout_start_ms=t_f9 * 1000, ts_sec=t_f9 + s,
                heart_rate=140, source="garmin_935_fit",
            )
            for s in range(120)
        ]
    )
    raw_f9.upsert_activity_minutes(
        [
            ActivityMinuteRow(
                device_id="dev9", ts_ms=(t_f9 + m * 60) * 1000, local_date="2026-12-18",
                steps=80, heart_rate=140, spo2=None, stress=None,
                distance_cm=6000, active_calories=6, energy=60, raw_kind=1, raw_intensity=60, is_worn=1, source="band",
            )
            for m in range(3)
        ]
    )
    pts_10hz = [
        (datetime.fromtimestamp(t_f9 + i * 0.1, tz=timezone.utc), 31.23, 121.47, None, None, 2.0)
        for i in range(1200)  # 120s at 10 Hz = 1200 pts
    ]
    res_box_poison: dict[str, str] = {}
    _, ok_p9 = _fuse_band_hr_into_points(pts_10hz, raw_f9, "dev9", hr_resolution_out=res_box_poison)
    assert ok_p9 is True and res_box_poison["hr_resolution"] == "1min_band"  # Ignored garmin_935_fit poison!
    # Now add 115s of real Mi Band 1 Hz samples (115 < 1200//10=120 old bug, but 115 >= 120*0.25=30!)
    raw_f9.upsert_sport_workout_samples(
        [
            SportWorkoutSampleRow(
                device_id="dev9", workout_start_ms=(t_f9 + 1) * 1000, ts_sec=t_f9 + s,
                heart_rate=173, source="band_sport",
            )
            for s in range(115)
        ]
    )
    res_box_10hz: dict[str, str] = {}
    fused_10hz, ok_10hz = _fuse_band_hr_into_points(pts_10hz, raw_f9, "dev9", hr_resolution_out=res_box_10hz)
    assert ok_10hz is True and res_box_10hz["hr_resolution"] == "1hz_band"
    assert fused_10hz[10][3] == 173.0

    # 2i) Cycle-2/3 Critical #1: Garmin FIT sample merge onto ANY Mi Band 00_v9 source (incl. nas_ble / raw_bin_reparse)
    #     preserves merged source so Mi Band 1 Hz HR is NEVER blinded to _fuse_band_hr_into_points!
    raw_f9.upsert_sport_workout_samples(
        [
            SportWorkoutSampleRow(
                device_id="dev9", workout_start_ms=(t_f9 + 1) * 1000, ts_sec=t_f9 + s,
                heart_rate=173, source="nas_ble",
            )
            for s in range(115)
        ]
    )
    raw_f9.upsert_sport_workout_samples(
        [
            SportWorkoutSampleRow(
                device_id="dev9", workout_start_ms=(t_f9 + 1) * 1000, ts_sec=t_f9 + s,
                heart_rate=173, lat=31.23, lon=121.47, source="garmin_935_fit",
            )
            for s in range(115)
        ]
    )
    res_box_merged: dict[str, str] = {}
    fused_mg, ok_mg = _fuse_band_hr_into_points(pts_10hz, raw_f9, "dev9", hr_resolution_out=res_box_merged)
    assert ok_mg is True and res_box_merged["hr_resolution"] == "1hz_band"
    assert fused_mg[10][3] == 173.0

    # 2j) Cycle-2 Major #2: Mi Band GPX (`1hz_track`, rank 3) MUST NOT clobber FIT's directly fused `1hz_band` (rank 3)!
    fb_c2 = FootballStore(tmp_path / "fb_c2_hr.db")
    fit_1hz = dict(m_b2[0])
    fit_1hz["session_id"] = "fit_c2_winner"
    fit_1hz["source"] = "garmin_fit_fused_miband"
    fit_1hz["date_str"] = fit_1hz["date"]
    fit_1hz["avg_hr"] = 169
    fit_1hz["cardio_load"] = 88.5
    fit_1hz["metabolic"] = {**(fit_1hz["metabolic"] or {}), "hr_resolution": "1hz_band"}
    fb_c2.upsert_match(fit_1hz)
    gpx_1hz = dict(m_b2[0])
    gpx_1hz["session_id"] = "gpx_c2_miband"
    gpx_1hz["source"] = "gpx_upload"
    gpx_1hz["date_str"] = gpx_1hz["date"]
    gpx_1hz["avg_hr"] = 175
    gpx_1hz["cardio_load"] = 99.0
    gpx_1hz["metabolic"] = {**(gpx_1hz["metabolic"] or {}), "hr_resolution": "1hz_track"}
    kept_fit = fb_c2.upsert_match(gpx_1hz)
    assert kept_fit["session_id"] == "fit_c2_winner"
    assert kept_fit["avg_hr"] == 169 and kept_fit["metabolic"]["hr_resolution"] == "1hz_band"  # Untouched!

    # 3) Major-3: Cross-52m calibration WITH source_path recomputes sprints/hsr_m; WITHOUT source_path refuses to lie!
    t_c3 = int(datetime(2026, 12, 16, 19, 0, tzinfo=tz).timestamp())
    gpx_ss = _gpx_track(t_c3, 180, hr=175, small_sided_sprint=True)
    (raw_sports_dir / "20261216T110000Z_ss123456.gpx").write_bytes(gpx_ss)
    rec_ss = analyze_gpx_bytes(gpx_ss, filename="20261216T110000Z_ss123456.gpx", tz=tz)
    assert rec_ss["metabolic"]["pitch_mode"] == "small_sided"
    assert rec_ss["sprints"] >= 1 and rec_ss["max_spd_kmh"] < 19.8

    # 3a) WITH archived source_path -> calibrating to 68m ACTUALLY recomputes sprints -> 0 while preserving HR & cardio_load!
    rec_ss_with_src = dict(rec_ss)
    rec_ss_with_src["geo"] = {**rec_ss["geo"], "source_path": "raw_sports/20261216T110000Z_ss123456.gpx"}
    saved_ss = fb.upsert_match(rec_ss_with_src)
    orig_cardio = saved_ss["cardio_load"]
    cal_68 = fb.calibrate_match_pitch(
        saved_ss["id"],
        offset_east_m=0.0, offset_north_m=0.0, pitch_dx_m=0.0, pitch_dy_m=0.0,
        pitch_len_m=68.0, pitch_wid_m=45.0, pitch_rot_deg=0.0, tile_source="esri", save_preset=False,
    )
    assert cal_68["metabolic"]["pitch_mode"] == "full_pitch"
    assert cal_68["metabolic"]["sprint_thresh_kmh"] == 19.8
    assert cal_68["metabolic"]["metrics_recomputed"] is True
    assert cal_68["sprints"] == 0  # Recomputed! No longer contradicts max_spd_kmh < 19.8!
    assert cal_68["avg_hr"] == 175 and cal_68["cardio_load"] == orig_cardio  # HR preserved!

    # 3b) WITHOUT archived source_path -> calibrating to 68m keeps computed thresholds honest (no contradiction!)
    fb_nosrc = FootballStore(tmp_path / "fb_nosrc.db")
    saved_nosrc = fb_nosrc.upsert_match(rec_ss)
    cal_nosrc = fb_nosrc.calibrate_match_pitch(
        saved_nosrc["id"],
        offset_east_m=0.0, offset_north_m=0.0, pitch_dx_m=0.0, pitch_dy_m=0.0,
        pitch_len_m=68.0, pitch_wid_m=45.0, pitch_rot_deg=0.0, tile_source="esri", save_preset=False,
    )
    assert cal_nosrc["metabolic"]["metrics_recomputed"] is False
    assert cal_nosrc["metabolic"]["pitch_mode"] == "small_sided"
    assert cal_nosrc["metabolic"]["metrics_computed_under_pitch_mode"] == "small_sided"
    assert cal_nosrc["metabolic"]["calibrated_pitch_mode"] == "full_pitch"
    assert cal_nosrc["metabolic"]["sprint_thresh_kmh"] == 16.5  # Honest: matches sprints >= 1!

    # 4) Minor-1: Brage 45-min recovery window excludes BOTH football.db matches AND focus_state.json kbHistory
    cfg_br = Config.from_env(tmp_path / "brage_test")
    raw_br = HealthRawStore(cfg_br.raw_db_path)
    fb_br = FootballStore(cfg_br.data_dir / "football.db")
    base_day = datetime(2026, 12, 18, 9, 0, tzinfo=tz)
    am_rows = []
    # 120 resting sedentary baseline minutes @ 74 bpm
    for m in range(120):
        ts_m = int((base_day + timedelta(minutes=m)).timestamp() * 1000)
        am_rows.append(
            ActivityMinuteRow(
                device_id=cfg_br.device_id, ts_ms=ts_m, local_date="2026-12-18",
                steps=0, heart_rate=74 + (m % 3), spo2=None, stress=None,
                distance_cm=0, active_calories=0, energy=0, raw_kind=0, raw_intensity=0, is_worn=1, source="band",
            )
        )
    # External football match 14:00-14:40 (only in football.db, NOT in sport_workouts!) -> elevated HR 118 bpm at 14:50-14:58
    fb_st_ms = int(datetime(2026, 12, 18, 14, 0, tzinfo=tz).timestamp() * 1000)
    fb_en_ms = int(datetime(2026, 12, 18, 14, 40, tzinfo=tz).timestamp() * 1000)
    m_ext = dict(rec_ss)
    m_ext["session_id"] = "fit_external_brage"
    m_ext["date_str"] = "2026-12-18"
    m_ext["start_ts_ms"] = fb_st_ms
    m_ext["end_ts_ms"] = fb_en_ms
    fb_br.upsert_match(m_ext)
    for m in range(10, 18):
        ts_m = fb_en_ms + m * 60_000
        am_rows.append(
            ActivityMinuteRow(
                device_id=cfg_br.device_id, ts_ms=ts_m, local_date="2026-12-18",
                steps=0, heart_rate=118, spo2=None, stress=None,
                distance_cm=0, active_calories=0, energy=0, raw_kind=0, raw_intensity=0, is_worn=1, source="band",
            )
        )
    # Kettlebell session ending at 18:00 (only in focus_state.json) -> elevated HR 116 bpm at 18:10-18:16
    kb_en_ts = datetime(2026, 12, 18, 18, 0, tzinfo=tz).timestamp()
    (cfg_br.data_dir / "focus_state.json").write_text(
        json.dumps(
            {
                "kbHistory": [
                    {"ts": "corrupt_non_numeric", "durationSec": 60},  # Malformed item must NOT abort loop!
                    {"ts": kb_en_ts, "durationSec": 120, "reps": 60, "weightKg": 16},
                ]
            }
        ),
        encoding="utf-8",
    )
    for m in range(10, 16):
        ts_m = int(kb_en_ts * 1000) + m * 60_000
        am_rows.append(
            ActivityMinuteRow(
                device_id=cfg_br.device_id, ts_ms=ts_m, local_date="2026-12-18",
                steps=0, heart_rate=116, spo2=None, stress=None,
                distance_cm=0, active_calories=0, energy=0, raw_kind=0, raw_intensity=0, is_worn=1, source="band",
            )
        )
    raw_br.upsert_activity_minutes(am_rows)
    hmr_br = evaluate_hr_motion_residuals(raw_br, cfg_br, as_of_date="2026-12-18", lookback_days=3)
    awake_eps = [ep for ep in hmr_br["elevatedEpisodes"] if ep.get("context") == "awake_sedentary"]
    post_eps = hmr_br.get("postWorkoutRecoveryEpisodes") or []
    assert len(awake_eps) == 0  # ZERO false awake resting alarms after football.db match or KB session!
    assert len(post_eps) == 2

    # 5) Minor-3: _deterministic_policy_decision MUST have dedicated branch for sleep_hr_elevation (NOT hydrate_and_stretch!)
    det_sleep = {
        "readinessScore": 62,
        "current": {"sleepHrvMs": 55},
        "anomalies": [
            {
                "code": "sleep_hr_elevation",
                "severity": "high",
                "observed": 98.0,
                "baseline": 63.0,
                "evidence": "2026-12-19 夜间睡眠心率异常抬高 25 分钟（均 98 / 峰 105 bpm，高于睡眠基线 +35 bpm / 5.9σ）",
            }
        ],
    }
    dec_sleep = _deterministic_policy_decision(
        det_sleep,
        {"mrmem": {"hits": [], "standing": []}},
        {"effectiveMaxChannel": "memory_only", "allowWrist": False},
    )
    assert dec_sleep["recommended_action"] == "rest_and_monitor"
    assert dec_sleep["wrist_title"] == "夜间心率偏高"
    assert dec_sleep["recommended_action"] != "hydrate_and_stretch"
    assert dec_sleep["wrist_body"].count("（") == dec_sleep["wrist_body"].count("）")  # Clean, no mid-paren truncation!


def test_v3_seal_polish_dedup_shadow_cache_and_personal_hrr(tmp_path: Path, monkeypatch) -> None:
    """Regression guards for post-v3 audit deferred items:
    1) Non-football reverse-order FIT-first + Mi-Band-second dual-watch sessions merge into 1 session (no 2x TRIMP)
       for both <=10s and >10s start offsets, while keeping separate consecutive workouts distinct.
    2) scan_football_inbox skips re-parsing GPX files already shadowed by a higher-rank canonical match (e.g. FIT),
       and auto-invalidates on winner deletion or inbox file content update.
    3) Direct /api/upload-gpx, /api/mobile/sports/upload-track, and /api/quick-match honor personal (hr_rest, hr_max).
    """
    import re
    from dataclasses import replace
    from zoneinfo import ZoneInfo

    import miband_sync.football_store as fb_mod
    from miband_sync.football_bridge import collect_multisport_load_sessions
    from miband_sync.football_store import (
        FootballStore,
        _bannister_trimp,
        analyze_gpx_bytes,
        compute_28d_load_trend,
        scan_football_inbox,
    )
    from miband_sync.raw_store import ActivityMinuteRow, DailySummaryRow, SportWorkoutRow, SportWorkoutSampleRow

    tz = ZoneInfo("Asia/Shanghai")

    # 1) Non-football reverse-order dual-watch run: FR935 FIT (file_subtype=0, HR-less) uploaded BEFORE Mi Band (subtype=8, 1Hz HR)
    cfg_run = replace(Config.from_env(tmp_path / "run_dedup"), device_id="dev_run", timezone="Asia/Shanghai")
    raw_run = HealthRawStore(cfg_run.data_dir / "health_raw.db")
    t_run = int(datetime(2026, 12, 18, 8, 0, 0, tzinfo=tz).timestamp())
    # 1a) Start offset +5s (inside list_sport_workout_samples ±10s window)
    raw_run.upsert_sport_workouts(
        [
            SportWorkoutRow(
                device_id="dev_run",
                start_ts_ms=(t_run + 5) * 1000,
                end_ts_ms=(t_run + 1205) * 1000,
                duration_sec=1200,
                file_subtype=0,
                exercise_type="running",
                title="FR935 户外路跑",
                distance_m=3840,
                hr_avg=None,
                has_gps=1,
                source="garmin_935_fit",
            ),
            SportWorkoutRow(
                device_id="dev_run",
                start_ts_ms=t_run * 1000,
                end_ts_ms=(t_run + 1200) * 1000,
                duration_sec=1200,
                file_subtype=8,
                exercise_type="running",
                title="手环跑步",
                hr_avg=158,
                hr_max=170,
                has_gps=0,
                source="mobile_spp",
            ),
        ]
    )
    raw_run.upsert_sport_workout_samples(
        [
            SportWorkoutSampleRow(
                device_id="dev_run",
                workout_start_ms=(t_run + 5) * 1000,
                ts_sec=t_run + 5 + k,
                speed_mps=3.2,
                cadence_spm=172,
                source="garmin_935_fit",
            )
            for k in range(1200)
        ]
        + [
            SportWorkoutSampleRow(
                device_id="dev_run",
                workout_start_ms=t_run * 1000,
                ts_sec=t_run + k,
                heart_rate=158,
                steps=3,
                cadence_spm=170,
                speed_mps=0.0,
                is_stationary=1,  # Band ZUPT false stationary MUST NOT wipe Garmin FR935 moving speed!
                source="mobile_spp",
            )
            for k in range(1200)
        ]
    )
    # 1b) Second dual-watch run on next day with 25s start offset (outside ±10s tolerance!)
    t_run2 = int(datetime(2026, 12, 19, 8, 0, 0, tzinfo=tz).timestamp())
    raw_run.upsert_sport_workouts(
        [
            SportWorkoutRow(
                device_id="dev_run",
                start_ts_ms=(t_run2 + 25) * 1000,
                end_ts_ms=(t_run2 + 1225) * 1000,
                duration_sec=1200,
                file_subtype=0,
                exercise_type="running",
                title="FR935 晨跑2",
                distance_m=3600,
                hr_avg=None,
                has_gps=1,
                source="garmin_935_fit",
            ),
            SportWorkoutRow(
                device_id="dev_run",
                start_ts_ms=t_run2 * 1000,
                end_ts_ms=(t_run2 + 1200) * 1000,
                duration_sec=1200,
                file_subtype=8,
                exercise_type="running",
                title="手环晨跑2",
                hr_avg=155,
                has_gps=0,
                source="mobile_spp",
            ),
        ]
    )
    raw_run.upsert_sport_workout_samples(
        [
            SportWorkoutSampleRow(
                device_id="dev_run",
                workout_start_ms=(t_run2 + 25) * 1000,
                ts_sec=t_run2 + 25 + k,
                speed_mps=3.0,
                cadence_spm=168,
                source="garmin_935_fit",
            )
            for k in range(1200)
        ]
        + [
            SportWorkoutSampleRow(
                device_id="dev_run",
                workout_start_ms=t_run2 * 1000,
                ts_sec=t_run2 + k,
                heart_rate=155,
                steps=3,
                cadence_spm=166,
                source="mobile_spp",
            )
            for k in range(1200)
        ]
    )
    # 1c) Distinct non-overlapping cooldown walk 5 min after run2 (MUST remain a separate session)
    t_walk = t_run2 + 1500
    raw_run.upsert_sport_workouts(
        [
            SportWorkoutRow(
                device_id="dev_run",
                start_ts_ms=t_walk * 1000,
                end_ts_ms=(t_walk + 600) * 1000,
                duration_sec=600,
                file_subtype=8,
                exercise_type="walking",
                title="放松步行",
                hr_avg=112,
                has_gps=0,
                source="mobile_spp",
            )
        ]
    )
    # 1d) Aborted 6s false start 8s BEFORE a 20-min run (within ±10s!) MUST NOT borrow the run's samples (no 2x TRIMP!)
    t_abort = int(datetime(2026, 12, 17, 7, 0, 0, tzinfo=tz).timestamp())
    raw_run.upsert_sport_workouts(
        [
            SportWorkoutRow(
                device_id="dev_run",
                start_ts_ms=t_abort * 1000,
                end_ts_ms=(t_abort + 6) * 1000,
                duration_sec=6,
                file_subtype=1,
                exercise_type="walking",
                title="误触取消",
                hr_avg=None,
                has_gps=0,
                source="mobile_spp",
            ),
            SportWorkoutRow(
                device_id="dev_run",
                start_ts_ms=(t_abort + 8) * 1000,
                end_ts_ms=(t_abort + 1208) * 1000,
                duration_sec=1200,
                file_subtype=8,
                exercise_type="running",
                title="正式晨跑",
                hr_avg=160,
                has_gps=0,
                source="mobile_spp",
            ),
        ]
    )
    raw_run.upsert_sport_workout_samples(
        [
            SportWorkoutSampleRow(
                device_id="dev_run",
                workout_start_ms=(t_abort + 8) * 1000,
                ts_sec=t_abort + 8 + k,
                heart_rate=160,
                steps=3,
                cadence_spm=170,
                source="mobile_spp",
            )
            for k in range(1200)
        ]
    )
    # 1e) Transitive 3-row cluster [A(0..1800), B(1000..3600), C(1020..1800)] + stray 1s HR dead-zone fallback (live beats archive!)
    t_tr = int(datetime(2026, 12, 16, 10, 0, 0, tzinfo=tz).timestamp())
    raw_run.upsert_sport_workouts(
        [
            SportWorkoutRow(
                device_id="dev_run",
                start_ts_ms=t_tr * 1000,
                end_ts_ms=(t_tr + 1800) * 1000,
                duration_sec=1800,
                file_subtype=8,
                exercise_type="running",
                title="LiveA",
                hr_avg=152,
                has_gps=0,
                source="mobile_spp",
            ),
            SportWorkoutRow(
                device_id="dev_run",
                start_ts_ms=(t_tr + 1000) * 1000,
                end_ts_ms=(t_tr + 3600) * 1000,
                duration_sec=2600,
                file_subtype=0,
                exercise_type="running",
                title="ArchiveB",
                hr_avg=110,  # Stale archive row is longer, MUST lose to live mobile_spp hr_avg=152!
                has_gps=0,
                source="archive_garmin",
            ),
            SportWorkoutRow(
                device_id="dev_run",
                start_ts_ms=(t_tr + 1020) * 1000,
                end_ts_ms=(t_tr + 1800) * 1000,
                duration_sec=780,
                file_subtype=0,
                exercise_type="running",
                title="BridgeC",
                hr_avg=None,
                has_gps=1,
                source="garmin_935_fit",
            ),
        ]
    )
    # Single stray HR sample yielding 0 < banisterTrimp <= 0.5 MUST fall back to live hr_avg=152 (not drop session!)
    raw_run.upsert_sport_workout_samples(
        [
            SportWorkoutSampleRow(
                device_id="dev_run",
                workout_start_ms=(t_tr + 1020) * 1000,
                ts_sec=t_tr + 1020,
                heart_rate=150,
                source="garmin_935_fit",
            )
        ]
    )
    # Confirm raw table genuinely contains 10 rows (3+2+2+2+1)
    assert len(raw_run.list_sport_workouts("dev_run", since_ms=0, limit=50)) == 10
    sessions = collect_multisport_load_sessions(raw_run, cfg_run, as_of_date="2026-12-19", rhr_bpm=58.0, hr_max_bpm=190.0)
    assert len(sessions) == 5  # 1 transitive cluster + 1 non-borrowed run + 2 merged runs + 1 distinct walk!
    tr_sess, abort_run, run1, run2, walk = sessions
    # Transitive cluster fell back to live mobile_spp hr_avg=152 (30 min -> ~55 TRIMP), NOT archive 110 bpm or dropped!
    exp_tr_live = _bannister_trimp(30.0, 152.0, hr_rest=58.0, hr_max=190.0)
    assert abs(tr_sess["cardio_load"] - exp_tr_live) <= 1.0
    assert abort_run["title"] == "正式晨跑"
    assert run1["title"] == "FR935 户外路跑"
    assert run1["sport"] == "running"
    expected_single_trimp = _bannister_trimp(20.0, 158.0, hr_rest=58.0, hr_max=190.0)
    assert abs(run1["cardio_load"] - expected_single_trimp) <= 3.0  # Single-counted (~43-45), never 2x!
    assert run1["telemetry"]["totalDistanceM"] >= 3500.0  # Garmin FR935 GPS speed overrides Band ZUPT is_stationary=1!
    assert run2["title"] == "FR935 晨跑2"
    assert run2["telemetry"]["totalDistanceM"] >= 3200.0  # 25s-offset dual-watch STILL fused cleanly!
    assert walk["sport"] == "walking"
    lt_run = compute_28d_load_trend([], tz=tz, extra_sessions=sessions, as_of_date="2026-12-19")
    assert lt_run["sessions_28d"] == 5

    # 2) Shadowed inbox GPX skip cache + auto-invalidation on winner deletion and file content update
    cfg_sh = replace(Config.from_env(tmp_path / "shadow_cache"), device_id="dev_sh", timezone="Asia/Shanghai")
    fb_sh = FootballStore(cfg_sh.data_dir / "football.db")
    raw_sh = HealthRawStore(cfg_sh.data_dir / "health_raw.db")
    inbox_sh = cfg_sh.data_dir / "football_inbox"
    inbox_sh.mkdir(parents=True)
    gpx_raw_sample = _make_sample_gpx(minutes=25, include_spike=False)
    gpx_plain = re.sub(rb"<extensions>.*?</extensions>", b"", gpx_raw_sample)
    gpx_file = inbox_sh / "20261212_soccer.gpx"
    gpx_file.write_bytes(gpx_plain)
    # Seed a higher-rank canonical FIT match on the exact same session (initially HR-less)
    base_rec = analyze_gpx_bytes(gpx_plain, filename="20261212_soccer.gpx", tz=tz)
    fit_win = dict(base_rec)
    fit_win["session_id"] = "fit_winner_canonical"
    fit_win["source"] = "garmin_fit_gps"
    fit_win["avg_hr"] = None
    fit_win["max_hr"] = None
    fit_win["hr_zones"] = {}
    fit_win["cardio_load"] = round(float(fit_win["active_min"]) * 1.15, 1)
    fit_win["load_method"] = "GPS 时长估算 (无心率)"
    fit_win["metabolic"] = dict(fit_win.get("metabolic") or {}, hr_resolution="none")
    saved_fit = fb_sh.upsert_match(fit_win)
    assert saved_fit["session_id"] == "fit_winner_canonical"

    orig_analyze_gpx = fb_mod.analyze_gpx_bytes
    gpx_parse_calls = {"n": 0}

    def _counting_analyze_gpx(*args, **kwargs):
        gpx_parse_calls["n"] += 1
        return orig_analyze_gpx(*args, **kwargs)

    monkeypatch.setattr(fb_mod, "analyze_gpx_bytes", _counting_analyze_gpx)
    # First scan parses once, sees FIT wins, and caches the shadowed inbox file; scans 2 & 3 MUST skip parsing!
    assert scan_football_inbox(inbox_sh, fb_sh, tz=tz, raw_store=raw_sh, device_id="dev_sh") == []
    assert scan_football_inbox(inbox_sh, fb_sh, tz=tz, raw_store=raw_sh, device_id="dev_sh") == []
    assert scan_football_inbox(inbox_sh, fb_sh, tz=tz, raw_store=raw_sh, device_id="dev_sh") == []
    assert gpx_parse_calls["n"] == 1
    assert len(fb_sh.list_matches()) == 1

    # Deleting the winning FIT match MUST invalidate the shadow cache and re-import the inbox GPX!
    assert fb_sh.delete_match(saved_fit["id"]) is True
    imp_after_del = scan_football_inbox(inbox_sh, fb_sh, tz=tz, raw_store=raw_sh, device_id="dev_sh")
    assert len(imp_after_del) == 1
    assert imp_after_del[0]["session_id"].startswith("gpx_")
    assert gpx_parse_calls["n"] == 2

    # Re-insert HR-less FIT winner -> scan twice -> 1 parse then skipped again
    fb_sh.upsert_match(fit_win)
    assert len(fb_sh.list_matches()) == 1
    scan_football_inbox(inbox_sh, fb_sh, tz=tz, raw_store=raw_sh, device_id="dev_sh")
    scan_football_inbox(inbox_sh, fb_sh, tz=tz, raw_store=raw_sh, device_id="dev_sh")
    assert gpx_parse_calls["n"] == 3

    # Delayed Band 1 Hz HR arriving in health_raw.db (WITHOUT touching GPX file on disk!) MUST invalidate shadow watermark!
    t_sh_s = int(fit_win["start_ts_ms"] // 1000)
    raw_sh.upsert_sport_workout_samples(
        [
            SportWorkoutSampleRow(
                device_id="dev_sh",
                workout_start_ms=t_sh_s * 1000,
                ts_sec=t_sh_s + k,
                heart_rate=166,
                source="mobile_spp",
            )
            for k in range(25 * 60)
        ]
    )
    scan_football_inbox(inbox_sh, fb_sh, tz=tz, raw_store=raw_sh, device_id="dev_sh")
    assert gpx_parse_calls["n"] == 4  # Watermark changed (0,0) -> (1500,0): invalidated & fused 1Hz Band HR!
    fit_after_band_hr = fb_sh.get_match_by_session_id("fit_winner_canonical")
    assert fit_after_band_hr is not None and fit_after_band_hr["avg_hr"] == 166
    # Subsequent poll skips cleanly because winner now has hr_rank=3!
    scan_football_inbox(inbox_sh, fb_sh, tz=tz, raw_store=raw_sh, device_id="dev_sh")
    assert gpx_parse_calls["n"] == 4

    # Overwriting the inbox GPX with 1Hz embedded HR changes sha256 sid -> MUST invalidate cache!
    gpx_with_hr = re.sub(rb"<gpxtpx:hr>\d+</gpxtpx:hr>", b"<gpxtpx:hr>170</gpxtpx:hr>", gpx_raw_sample)
    gpx_file.write_bytes(gpx_with_hr)
    # Reset fit_winner to HR-less to verify modified GPX donates its embedded 170 bpm HR cleanly
    fb_sh.delete_match(fit_after_band_hr["id"])
    fb_sh.upsert_match(fit_win)
    scan_football_inbox(inbox_sh, fb_sh, tz=tz, raw_store=None, device_id="")
    assert gpx_parse_calls["n"] == 5
    upgraded_fit = fb_sh.get_match_by_session_id("fit_winner_canonical")
    assert upgraded_fit is not None and upgraded_fit["avg_hr"] == 170
    # Next poll skips the updated shadowed GPX too!
    scan_football_inbox(inbox_sh, fb_sh, tz=tz, raw_store=raw_sh, device_id="dev_sh")
    assert gpx_parse_calls["n"] == 5

    # 3) Web / mobile direct GPX upload & quick-match honor personal (hr_rest=50, hr_max=196) baseline
    cfg_web = replace(
        Config.from_env(tmp_path / "web_hrr"),
        device_id="dev_web_hrr",
        timezone="Asia/Shanghai",
        ingest_token="tok_hrr_test",
    )
    raw_web = HealthRawStore(cfg_web.data_dir / "health_raw.db")
    raw_web.upsert_daily_summaries(
        [
            DailySummaryRow(
                device_id="dev_web_hrr",
                day_date=f"2026-12-{10 + i:02d}",
                ts_ms=int(datetime(2026, 12, 10 + i, 0, 0, tzinfo=tz).timestamp() * 1000),
                steps=7000,
                hr_resting=50,
                hr_avg=68,
                hr_min=46,
                hr_max=110,
                spo2_avg=98,
                spo2_min=96,
                spo2_max=99,
                stress_avg=30,
                stress_min=18,
                stress_max=50,
                calories=300,
                active_calories=300,
                standing=10,
                recovery_hours=12,
                vitality_current=70,
                source="band",
            )
            for i in range(5)
        ]
    )
    raw_web.upsert_sport_workouts(
        [
            SportWorkoutRow(
                device_id="dev_web_hrr",
                start_ts_ms=int(datetime(2026, 12, 10, 10, 0, tzinfo=tz).timestamp() * 1000),
                end_ts_ms=int(datetime(2026, 12, 10, 10, 30, tzinfo=tz).timestamp() * 1000),
                duration_sec=1800,
                file_subtype=8,
                exercise_type="running",
                title="历史极值",
                hr_avg=160,
                hr_max=196,
                has_gps=0,
                source="mobile_spp",
            )
        ]
    )
    # Seed 30 min of 175 bpm activity_minutes on 2026-12-11 14:00-14:30 for /api/quick-match
    qm_start_ms = int(datetime(2026, 12, 11, 14, 0, tzinfo=tz).timestamp() * 1000)
    raw_web.upsert_activity_minutes(
        [
            ActivityMinuteRow(
                device_id="dev_web_hrr",
                ts_ms=qm_start_ms + m * 60_000,
                local_date="2026-12-11",
                steps=80,
                heart_rate=175,
                spo2=None,
                stress=None,
                distance_cm=6000,
                active_calories=10,
                energy=10,
                raw_kind=0,
                raw_intensity=4,
                is_worn=1,
                source="band",
            )
            for m in range(30)
        ]
    )

    def _gpx_with_175_hr(day_offset: int) -> bytes:
        base_b = _make_sample_gpx(minutes=25, include_spike=False, day_offset=day_offset)
        return re.sub(rb"<gpxtpx:hr>\d+</gpxtpx:hr>", b"<gpxtpx:hr>175</gpxtpx:hr>", base_b)

    gpx_d0 = _gpx_with_175_hr(day_offset=0)
    gpx_d1 = _gpx_with_175_hr(day_offset=2)
    exp_personal_gpx = analyze_gpx_bytes(gpx_d0, filename="u1.gpx", tz=tz, hr_rest=50.0, hr_max=196.0)["cardio_load"]
    exp_default_gpx = analyze_gpx_bytes(gpx_d0, filename="u1.gpx", tz=tz, hr_rest=57.0, hr_max=188.0)["cardio_load"]
    assert exp_default_gpx - exp_personal_gpx >= 8.0  # Clear separation between default (57/188) and personal (50/196)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_football_handler(cfg_web, raw_web))
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    base_url = f"http://127.0.0.1:{port}"
    try:
        # 3a) /api/upload-gpx
        req1 = urllib.request.Request(
            f"{base_url}/api/upload-gpx",
            data=gpx_d0,
            headers={"Content-Type": "application/octet-stream", "X-Filename": "u1.gpx"},
            method="POST",
        )
        res1 = json.loads(urllib.request.urlopen(req1).read())
        assert res1["ok"] is True
        assert abs(res1["match"]["cardio_load"] - exp_personal_gpx) <= 0.2

        # 3b) /api/mobile/sports/upload-track
        req2 = urllib.request.Request(
            f"{base_url}/api/mobile/sports/upload-track",
            data=gpx_d1,
            headers={
                "Content-Type": "application/octet-stream",
                "X-Filename": "u2.gpx",
                "X-API-Token": "tok_hrr_test",
            },
            method="POST",
        )
        res2 = json.loads(urllib.request.urlopen(req2).read())
        assert res2["ok"] is True
        assert abs(res2["match"]["cardio_load"] - exp_personal_gpx) <= 0.2

        # 3c) /api/quick-match
        req3 = urllib.request.Request(
            f"{base_url}/api/quick-match",
            data=json.dumps({"date": "2026-12-11", "start": "14:00", "durationMin": 30, "rpe": 7, "title": "基线快录"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        res3 = json.loads(urllib.request.urlopen(req3).read())
        assert res3["ok"] is True
        exp_qm_personal = round(_bannister_trimp(30.0, 175.0, hr_rest=50.0, hr_max=196.0), 1)
        exp_qm_default = round(_bannister_trimp(30.0, 175.0, hr_rest=57.0, hr_max=188.0), 1)
        assert abs(res3["match"]["cardio_load"] - exp_qm_personal) <= 0.2
        assert abs(res3["match"]["cardio_load"] - exp_qm_default) >= 8.0
    finally:
        srv.shutdown()
        srv.server_close()





