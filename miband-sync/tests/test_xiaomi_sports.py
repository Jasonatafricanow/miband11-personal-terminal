"""Tests for Mi Band 11 TYPE_SPORTS binary parsers, GPX track export, and Layer A auto-workouts."""

from __future__ import annotations

import base64
import math
import struct
import zlib
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from miband_sync.config import Config
from miband_sync.mobile_bridge import (
    build_day_activity_timeline,
    export_health_connect_delta,
    ingest_mobile_raw_bins,
)
from miband_sync.raw_store import ActivityMinuteRow, HealthRawStore
from miband_sync.xiaomi_health import ActivityFileId, parse_activity_file
from miband_sync.xiaomi_sports import denoise_gps_track


def _cfg(tmp_path: Path) -> Config:
    return replace(
        Config.from_env(tmp_path),
        device_id="miband11-test",
        nutrition_webhook_url="",
        workbench_url="",
    )


def _with_crc(body: bytes) -> bytes:
    return body + struct.pack("<I", zlib.crc32(body) & 0xFFFFFFFF)


def _build_freestyle_v11_soccer(start_sec: int, dur_sec: int) -> tuple[bytes, bytes]:
    # file_type=1 (SPORTS), subtype=0x08 (FREESTYLE), dt=1 (SUMMARY), ver=11
    flags = (1 << 7) | (0x08 << 2) | 1
    fid = struct.pack("<IbBB", start_sec, 32, 11, flags)
    end_sec = start_sec + dur_sec
    hdr = b"\xff" * 7  # v11 headerSize=7
    payload = bytearray()
    payload += struct.pack("<III", start_sec, end_sec, dur_sec)
    payload += struct.pack("<HBBB", 420, 148, 182, 96)  # cal_burnt, hr_avg, hr_max, hr_min
    payload += b"\x00" * 6
    payload += struct.pack("<f", 3.6)  # te_aerobic
    payload += b"\x00\x00"
    payload += struct.pack("<H", 24)  # recovery_hours
    payload += struct.pack("<5I", 120, 480, 900, 600, 300)  # hr zones
    payload += b"\x00" * 5
    payload += struct.pack("<H", 490)  # cal_total
    payload += b"\x00" * 4
    payload += struct.pack("<f", 2.1)  # te_anaerobic
    payload += b"\x00" * 6
    payload += struct.pack("<H", 600)  # xiaomi_type = 600 (Soccer!)
    payload += b"\x00" * 8  # unk(2) + time_goal(4) + cal_goal(2)
    payload += struct.pack("<H", 118)  # workout_load
    return fid, _with_crc(fid + b"\x00" + hdr + bytes(payload))


def _build_gps_v2(start_sec: int, subtype: int) -> tuple[bytes, bytes]:
    flags = (1 << 7) | (subtype << 2) | 2  # DETAIL_GPS_TRACK = 2
    fid = struct.pack("<IbBB", start_sec, 32, 2, flags)
    pts = bytearray()
    # 10 points moving ~11m north each second (~39.6 km/h? use 0.00003 deg ~3.3m/s = 12 km/h)
    for i in range(10):
        lat = 31.2300 + i * 0.00003
        lon = 121.4700
        spd_raw = (35 << 4)  # 3.5 m/s = 12.6 km/h
        pts += struct.pack("<IfffH", start_sec + i * 5, lon, lat, 4.5, spd_raw)
    return fid, _with_crc(fid + b"\x00\x01" + bytes(pts))


def test_native_sports_summary_gps_merge_and_football_inbox(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    store = HealthRawStore(cfg.raw_db_path)

    st_sec = int(datetime.fromisoformat("2026-12-16T19:00:00+08:00").timestamp())
    fid_sum, bin_sum = _build_freestyle_v11_soccer(st_sec, 2400)
    fid_gps, bin_gps = _build_gps_v2(st_sec, subtype=0x08)

    res = ingest_mobile_raw_bins(
        store,
        cfg,
        [
            {"fileIdB64": base64.b64encode(fid_sum).decode(), "dataB64": base64.b64encode(bin_sum).decode()},
            {"fileIdB64": base64.b64encode(fid_gps).decode(), "dataB64": base64.b64encode(bin_gps).decode()},
        ],
    )
    assert res["ok"] is True
    assert res["counts"]["sport_workouts"] == 2

    rows = store.list_sport_workouts(cfg.device_id)
    assert len(rows) == 1
    w = rows[0]
    assert w["exercise_type"] == "soccer"
    assert w["title"] == "足球"
    assert w["calories"] == 420
    assert w["hr_avg"] == 148 and w["hr_max"] == 182
    assert w["workout_load"] == 118
    assert w["has_gps"] == 1
    assert w["distance_m"] and w["distance_m"] > 20
    assert w["gpx_path"] and Path(w["gpx_path"]).is_file()

    # Soccer GPX automatically mirrored into football_inbox/
    fb_gpx = list((cfg.data_dir / "football_inbox").glob("*.gpx"))
    assert len(fb_gpx) == 1

    # Exported into Health Connect workouts[] and All-Day Timeline
    exp = export_health_connect_delta(store, cfg, since_ms=0, include_diet=False)
    assert any(x["recordId"] == f"miband11:sport:{st_sec * 1000}" and x["exerciseType"] == "soccer" for x in exp["workouts"])

    tl = build_day_activity_timeline(store, cfg, date_str="2026-12-16")
    w_segs = [s for s in tl["segments"] if s["kind"] == "workout"]
    assert len(w_segs) == 1
    assert "足球" in w_segs[0]["title"] and "420kcal" in w_segs[0]["title"]


def test_unknown_future_sports_version_resilient_probe(tmp_path: Path) -> None:
    st_sec = int(datetime.fromisoformat("2026-12-16T18:00:00+08:00").timestamp())
    flags = (1 << 7) | (0x08 << 2) | 1
    fid = struct.pack("<IbBB", st_sec, 32, 15, flags)  # Unseen future v15!
    body = fid + b"\x00" + (b"\xff" * 9) + struct.pack("<IIIHBBB", st_sec, st_sec + 1800, 1800, 310, 142, 175, 90)
    pf = parse_activity_file(
        ActivityFileId.from_bytes(fid),
        _with_crc(body),
        device_id="miband11-test",
        tz=ZoneInfo("Asia/Shanghai"),
    )
    assert len(pf.sport_workouts) == 1
    sw = pf.sport_workouts[0]
    assert sw.duration_sec == 1800
    assert sw.calories == 310
    assert sw.hr_avg == 142 and sw.hr_max == 175


def test_layer_a_backend_auto_workout_classifier(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    store = HealthRawStore(cfg.raw_db_path)
    base_ms = int(datetime.fromisoformat("2026-12-16T16:00:00+08:00").timestamp() * 1000)
    # 15 min unlogged outdoor run: 150 steps/min, HR 148 bpm
    store.upsert_activity_minutes(
        [
            ActivityMinuteRow(
                cfg.device_id,
                base_ms + i * 60_000,
                "2026-12-16",
                steps=150,
                heart_rate=148,
                spo2=None,
                stress=None,
                distance_cm=11500,
                active_calories=12,
                energy=None,
                raw_intensity=25,
                raw_kind=2,
                source="mobile_spp",
                is_worn=1,
            )
            for i in range(15)
        ]
    )
    tl = build_day_activity_timeline(store, cfg, date_str="2026-12-16")
    w_segs = [s for s in tl["segments"] if s["kind"] == "workout"]
    assert len(w_segs) == 1
    assert w_segs[0]["source"] == "auto_detected"
    assert "自动识别 · 跑步" in w_segs[0]["title"]
    assert w_segs[0]["durationMin"] == 15
    # Must NOT duplicate as standalone walk!
    assert not [s for s in tl["segments"] if s["kind"] == "walk"]


def _build_details_v9_two_segments(start_sec: int, subtype: int = 0x16) -> tuple[bytes, bytes]:
    flags = (1 << 7) | (subtype << 2) | 0  # DETAIL_DETAILS = 0
    fid = struct.pack("<IbBB", start_sec, 32, 9, flags)
    hdr = fid + b"\x00" + bytes.fromhex("ffbff8bffbbbbf00") + b"\x00\x00\x00"

    def _make_rec(step_1s: int, hr: int, dist_dm: int, stride_cm: int) -> bytes:
        rec = bytearray(25)
        rec[0] = step_1s & 0x0F
        rec[1] = hr & 0xFF
        struct.pack_into("<H", rec, 6, dist_dm)
        struct.pack_into("<H", rec, 8, stride_cm)
        return bytes(rec)

    # Seg 1: 10s walking (2 steps/sec, 14 dm/sec = 1.4 m/s, HR 118)
    seg1_recs = b"".join(_make_rec(2, 118, 14, 70) for _ in range(10))
    seg1_hdr = struct.pack("<IIBIIIH", 10, start_sec, 0x7F, 14, 10, 20, 714)

    # 5s pause, then Seg 2: 12s stationary inside shop (0 steps/sec) + 8s walking home (2 steps/sec)
    seg2_start = start_sec + 15
    seg2_recs = b"".join(_make_rec(0, 102, 0, 0) for _ in range(12)) + b"".join(
        _make_rec(2, 124, 13, 65) for _ in range(8)
    )
    seg2_hdr = struct.pack("<IIBIIIH", 20, seg2_start, 0x7F, 10, 20, 16, 1200)

    body = hdr + seg1_hdr + seg1_recs + b"\x00\x00\x00\x00" + seg2_hdr + seg2_recs
    return fid, _with_crc(body)


def test_parse_workout_details_v9_and_cadence_coupled_gps_denoise(tmp_path: Path) -> None:
    from miband_sync.xiaomi_sports import denoise_gps_track, parse_workout_details_v9

    st_sec = int(datetime.fromisoformat("2026-12-17T08:01:27+08:00").timestamp())
    fid_det, bin_det = _build_details_v9_two_segments(st_sec)
    fid_obj = ActivityFileId.from_bytes(fid_det)
    det = parse_workout_details_v9(fid_obj, bin_det)
    assert det is not None
    assert len(det["segments"]) == 2
    assert det["pauseCount"] == 1
    assert det["totalSteps"] == 36
    assert abs(det["totalDistanceM"] - 24.4) < 0.2
    assert det["stepsBySec"][st_sec] == 2
    assert det["stepsBySec"][st_sec + 15] == 0
    assert det["stepsBySec"][st_sec + 27] == 2

    # Build noisy GPS track:
    # 1) 10s outdoor walk (with 1 doorway multipath spike at t+3 AND 1 poor-accuracy 32m fix!)
    # 2) 12s indoor stationary spider-web drift (±18m random jumps while steps==0!)
    # 3) Exit shop 45m away (re-anchor test!) + 8s walk home
    pts: list[dict] = []
    lat0, lon0 = 31.23000, 121.47000
    for i in range(10):
        lat = lat0 + i * 0.000012  # ~1.33 m/s = 4.8 km/h
        lon = lon0
        acc = 5.5
        if i == 3:
            lat += 0.00040  # ~44m 1-second doorway multipath spike (~160 km/h!)
        if i == 6:
            acc = 32.0      # >25m poor accuracy fix -> dropped by Layer 1!
        pts.append({"tsSec": st_sec + i, "lat": lat, "lon": lon, "alt": 10.0, "speedMps": 3.0 if i == 3 else 1.3, "accM": acc})
    shop_lat = lat0 + 9 * 0.000012
    for i in range(12):
        # Indoor low-signal GPS bouncing ±18m every second while user sits still (steps==0)
        jitter = 0.00016 if (i % 2 == 0) else -0.00016
        pts.append({"tsSec": st_sec + 15 + i, "lat": shop_lat + jitter, "lon": lon0 + jitter, "alt": 10.0, "speedMps": 2.8, "accM": 14.0})
    # User exits shop from another door ~45m north when steps resume -> MUST re-anchor with zero distance jump!
    exit_lat = shop_lat + 0.00041
    for i in range(8):
        pts.append({"tsSec": st_sec + 27 + i, "lat": exit_lat + i * 0.000012, "lon": lon0, "alt": 10.0, "speedMps": 1.3, "accM": 5.0})

    # Layer 1 ONLY ablation (acc<=25m + walking <=8.0 km/h, NO ZUPT)
    clean_l1, stats_l1 = denoise_gps_track(pts, steps_by_sec=det["stepsBySec"], exercise_type="walking", enable_zupt=False)
    assert stats_l1["layerMode"] == "layer1_acc_speed"
    assert stats_l1["accDropped"] == 1
    assert stats_l1["stationaryClamped"] == 0
    assert stats_l1["cleanMaxSpeedKmh"] <= 8.05
    # Layer 1 + Layer 2 (+ 1 Hz ZUPT + first-valid-fix re-anchor on resume)
    clean, stats = denoise_gps_track(pts, steps_by_sec=det["stepsBySec"], exercise_type="walking", enable_zupt=True)
    assert stats["layerMode"] == "layer1_2_zupt"
    assert stats["accDropped"] == 1
    assert stats["stationaryClamped"] == 12
    assert stats["reanchoredCount"] == 1
    assert stats["spikesRemoved"] >= 1
    assert stats["cleanMaxSpeedKmh"] <= 8.05
    assert stats["rawDistanceM"] > 250.0  # polluted by indoor spider-web + doorway spike
    # Without ZUPT, Layer 1 still leaks slow indoor drift (~44m vs true ~21m); ZUPT + re-anchor nails true ~21m!
    assert stats_l1["cleanDistanceM"] > stats["cleanDistanceM"] + 15.0
    assert stats["cleanDistanceM"] < 30.0
    # Every indoor stationary point locked cleanly onto the anchor coordinate
    indoor = [p for p in clean if st_sec + 15 <= p["tsSec"] < st_sec + 27]
    assert len(indoor) == 12
    assert len({(round(p["lat"], 7), round(p["lon"], 7)) for p in indoor}) == 1
    # First resumed point keeps its fresh exit_lat (NOT dragged back to shop_lat!)
    resumed = next(p for p in clean if p["tsSec"] == st_sec + 27)
    assert resumed.get("reanchored") is True
    assert abs(resumed["lat"] - exit_lat) < 0.00005


def test_ingest_mobile_raw_bins_fuses_v9_details_and_denoised_gps_regardless_of_order(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    store = HealthRawStore(cfg.raw_db_path)
    st_sec = int(datetime.fromisoformat("2026-12-17T08:01:27+08:00").timestamp())
    fid_det, bin_det = _build_details_v9_two_segments(st_sec, subtype=0x16)

    # Build walking GPS v2 with a doorway multipath spike (spd_raw = 3.2 m/s = 11.5 km/h)
    flags_gps = (1 << 7) | (0x16 << 2) | 2
    fid_gps = struct.pack("<IbBB", st_sec, 32, 2, flags_gps)
    gpts = bytearray()
    for i in range(10):
        lat = 31.2300 + i * 0.000012 + (0.00035 if i == 4 else 0.0)
        lon = 121.4700
        spd_raw = (32 << 4) if i == 4 else (13 << 4)
        gpts += struct.pack("<IfffH", st_sec + i, lon, lat, 4.2, spd_raw)
    bin_gps = _with_crc(fid_gps + b"\x00\x01" + bytes(gpts))

    # Upload GPS BEFORE Details to prove order-independence AND 1 Hz SQLite timestamp alignment!
    res = ingest_mobile_raw_bins(
        store,
        cfg,
        [
            {"fileIdB64": base64.b64encode(fid_gps).decode(), "dataB64": base64.b64encode(bin_gps).decode()},
            {"fileIdB64": base64.b64encode(fid_det).decode(), "dataB64": base64.b64encode(bin_det).decode()},
        ],
    )
    assert res["ok"] is True
    assert res["counts"]["sport_workout_samples"] >= 30
    rows = store.list_sport_workouts(cfg.device_id)
    assert len(rows) == 1
    assert rows[0]["exercise_type"] == "walking"
    assert rows[0]["speed_max_kmh"] is not None and rows[0]["speed_max_kmh"] <= 8.05
    assert rows[0]["gpx_path"] and Path(rows[0]["gpx_path"]).is_file()

    # Verify 1 Hz SQLite sport_workout_samples fused BOTH band steps/HR AND GPS lat/lon by ts_sec!
    samples = store.list_sport_workout_samples(cfg.device_id, st_sec * 1000)
    assert len(samples) == 30
    fused_0 = samples[0]
    assert fused_0["ts_sec"] == st_sec
    assert fused_0["steps"] == 2 and fused_0["heart_rate"] == 118 and fused_0["stride_cm"] == 70
    assert fused_0["lat"] is not None and fused_0["lon"] is not None
    # Seg 2 stationary sample also persisted in DB even without GPS
    seg2_0 = next(s for s in samples if s["ts_sec"] == st_sec + 15)
    assert seg2_0["segment_idx"] == 1 and seg2_0["steps"] == 0 and seg2_0["heart_rate"] == 102
    assert store.get_workout_steps_by_sec(cfg.device_id, st_sec * 1000)[st_sec] == 2


def test_denoise_gps_preserves_cadence_confirmed_jogging_in_walking_mode() -> None:
    st_sec = 1_797_644_300
    pts: list[dict[str, float | int]] = []
    steps_by_sec: dict[int, int] = {}
    lat = 30.39700
    lon = 120.26300
    # 10s normal walking (~4.8 km/h, 2 steps/s = 120 spm)
    for i in range(10):
        lat += 0.000012  # ~1.33 m/s
        pts.append({"tsSec": st_sec + i, "lat": lat, "lon": lon, "accM": 4.0, "speedMps": 1.33})
        steps_by_sec[st_sec + i] = 2
    # 20s jogging (~9.6 km/h = 2.67 m/s, ~180 spm with Mi Band 11 0/6 step quantization bursts)
    jog_start_lat = lat
    for i in range(10, 30):
        lat += 0.000024  # ~2.67 m/s = 9.6 km/h
        pts.append({"tsSec": st_sec + i, "lat": lat, "lon": lon, "accM": 3.8, "speedMps": 2.67})
        if i == 15:
            steps_by_sec[st_sec + i] = 0
        elif i == 16:
            steps_by_sec[st_sec + i] = 6
        else:
            steps_by_sec[st_sec + i] = 3
    # 10s indoor stationary stop (0 steps -> ZUPT must still lock 100% of drift!)
    stop_lat = lat
    for i in range(30, 40):
        drift = 0.00004 if (i % 2 == 0) else -0.00004
        pts.append({"tsSec": st_sec + i, "lat": stop_lat + drift, "lon": lon, "accM": 10.0, "speedMps": 1.2})
        steps_by_sec[st_sec + i] = 0

    clean, stats = denoise_gps_track(pts, steps_by_sec=steps_by_sec, exercise_type="walking", enable_zupt=True)
    assert stats["spikesRemoved"] == 0
    assert stats["stationaryClamped"] == 10
    # True jogging speed ~9.6 km/h MUST NOT be clipped down to 8.0 km/h
    assert stats["cleanMaxSpeedKmh"] >= 9.0
    # True total moving distance (~12m walk + ~53m jog = ~65m) preserved without clipping
    assert 60.0 <= stats["cleanDistanceM"] <= 72.0
    # Indoor stationary coordinates strictly clamped
    indoor = [p for p in clean if p["tsSec"] >= st_sec + 30]
    assert len({(round(p["lat"], 7), round(p["lon"], 7)) for p in indoor}) == 1
    assert jog_start_lat < stop_lat


def test_denoise_gps_blocks_period2_walking_burst_aliasing_and_preserves_16kmh_jog_across_gap() -> None:
    st_sec = 1_797_644_500
    # Case 1: 20s walking at exact 120 spm via 2-second burst pattern (4, 0, 4, 0, ...) + 4s 14.5 km/h multipath jump
    pts_walk: list[dict[str, float | int]] = []
    steps_walk: dict[int, int] = {}
    lat = 30.39700
    lon = 120.26300
    for i in range(20):
        step_lat = 0.000036 if 8 <= i <= 11 else 0.000012  # ~14.4 km/h spike vs ~4.8 km/h walk
        lat += step_lat
        pts_walk.append({"tsSec": st_sec + i, "lat": lat, "lon": lon, "accM": 5.0, "speedMps": 1.33})
        steps_walk[st_sec + i] = 4 if (i % 2 == 0) else 0
    _, stats_walk = denoise_gps_track(pts_walk, steps_by_sec=steps_walk, exercise_type="walking", enable_zupt=True)
    assert stats_walk["spikesRemoved"] >= 1
    assert stats_walk["cleanMaxSpeedKmh"] <= 8.05

    # Case 2: 20s 144 spm jogging at 16.0 km/h (4.44 m/s) with a 5s GPS dropout mid-jog
    pts_jog: list[dict[str, float | int]] = []
    steps_jog: dict[int, int] = {}
    lat = 30.39700
    for i in range(20):
        lat += 0.000040  # ~4.44 m/s = 16.0 km/h
        # 144 spm = 2.4 sps -> pattern [2, 3, 2, 2, 3]
        steps_jog[st_sec + i] = 3 if (i % 5 in (1, 4)) else 2
        if 10 <= i <= 13:
            continue  # 4 missing GPS points -> dt=5s gap
        pts_jog.append({"tsSec": st_sec + i, "lat": lat, "lon": lon, "accM": 4.0, "speedMps": 4.44})
    _, stats_jog = denoise_gps_track(pts_jog, steps_by_sec=steps_jog, exercise_type="walking", enable_zupt=True)
    assert stats_jog["spikesRemoved"] == 0
    assert stats_jog["cleanMaxSpeedKmh"] >= 15.0
    assert abs(stats_jog["cleanDistanceM"] - stats_jog["rawDistanceM"]) <= 3.0

    # Case 3: Edge cold-start spike on 4,0,4,0 walking AND phase-opposed 0,4...4,0 mid-walk burst MUST stay <= 8.0 km/h
    pts_edge: list[dict[str, float | int]] = []
    steps_edge: dict[int, int] = {}
    lat = 30.39700
    for i in range(24):
        lat += 0.000040 if i <= 4 else 0.000012
        pts_edge.append({"tsSec": st_sec + i, "lat": lat, "lon": lon, "accM": 5.0, "speedMps": 1.33})
        steps_edge[st_sec + i] = 4 if (i % 2 == 0) else 0
    _, stats_edge = denoise_gps_track(pts_edge, steps_by_sec=steps_edge, exercise_type="walking", enable_zupt=True)
    assert stats_edge["spikesRemoved"] >= 1
    assert stats_edge["cleanMaxSpeedKmh"] <= 8.05

    # Case 4: Period-2 (0,6,0,6) 180 spm jog across 6s GPS dropout flanked by 0-step seconds MUST NOT trigger ZUPT!
    pts_p2: list[dict[str, float | int]] = []
    steps_p2: dict[int, int] = {}
    lat = 30.39700
    for i in range(20):
        lat += 0.000037  # ~14.8 km/h
        steps_p2[st_sec + i] = 0 if (i % 2 == 0) else 6
        if 5 <= i <= 9:
            continue  # 5 missing GPS seconds between i=4 (steps=0) and i=10 (steps=0), while 18 steps happened inside!
        pts_p2.append({"tsSec": st_sec + i, "lat": lat, "lon": lon, "accM": 4.0, "speedMps": 4.1})
    _, stats_p2 = denoise_gps_track(pts_p2, steps_by_sec=steps_p2, exercise_type="walking", enable_zupt=True)
    assert stats_p2["stationaryClamped"] == 0
    assert abs(stats_p2["cleanDistanceM"] - stats_p2["rawDistanceM"]) <= 3.0

    # Case 5: Abrupt 141 spm jog flanked by 0-step standing pauses preserves distance & doesn't inflate max speed
    pts_abrupt: list[dict[str, float | int]] = []
    steps_abrupt: dict[int, int] = {}
    lat = 30.39700
    for i in range(10):
        pts_abrupt.append({"tsSec": st_sec + i, "lat": lat, "lon": lon, "accM": 5.0, "speedMps": 0.0})
        steps_abrupt[st_sec + i] = 0
    pattern_141 = [2, 2, 3, 2, 2, 3, 2, 3]
    for i in range(10, 30):
        lat += 0.0000275  # ~11.0 km/h
        pts_abrupt.append({"tsSec": st_sec + i, "lat": lat, "lon": lon, "accM": 4.0, "speedMps": 3.06})
        steps_abrupt[st_sec + i] = pattern_141[(i - 10) % len(pattern_141)]
    for i in range(30, 40):
        pts_abrupt.append({"tsSec": st_sec + i, "lat": lat, "lon": lon, "accM": 5.0, "speedMps": 0.0})
        steps_abrupt[st_sec + i] = 0
    _, stats_abrupt = denoise_gps_track(pts_abrupt, steps_by_sec=steps_abrupt, exercise_type="walking", enable_zupt=True)
    assert stats_abrupt["spikesRemoved"] == 0
    assert stats_abrupt["stationaryClamped"] == 20
    assert 10.5 <= stats_abrupt["cleanMaxSpeedKmh"] <= 11.6


def test_v9_dist_bit15_mask_hardware_cadence_pace_and_workout_telemetry(tmp_path: Path) -> None:
    from miband_sync.xiaomi_sports import (
        analyze_workout_telemetry,
        parse_workout_details_v9,
        smooth_gps_kalman_rts,
        workout_details_to_sample_rows,
    )

    st_sec = int(datetime.fromisoformat("2026-12-19T09:38:11+08:00").timestamp())
    flags = (1 << 7) | (0x16 << 2) | 0
    fid = struct.pack("<IbBB", st_sec, 32, 9, flags)
    hdr = fid + b"\x00" + bytes.fromhex("ffbff8bffbbbbf00") + b"\x00\x00\x00"

    def _rec(step_1s: int, hr: int, dist_dm_raw: int, stride_cm: int, cad_spm: int, pace_sk: int) -> bytes:
        b = bytearray(25)
        b[0] = step_1s & 0x0F
        b[1] = hr & 0xFF
        struct.pack_into("<H", b, 6, dist_dm_raw & 0xFFFF)
        struct.pack_into("<H", b, 8, stride_cm & 0xFFFF)
        b[14] = cad_spm & 0xFF
        struct.pack_into("<H", b, 15, pace_sk & 0xFFFF)
        return bytes(b)

    # 40s brisk walk (cad 124, pace 660 s/km = 5.45 km/h, HR 118) + 1 flagged bit-15 dist_dm (0x800D -> 13 dm)
    # 50s jog (cad 172, pace 390 s/km = 9.23 km/h, HR ramps 135 -> 162, occasional 0 quantized step)
    # 80s standing recovery (cad 0, pace 0, HR recovers 160 -> 118 -> 102)
    recs = bytearray()
    for i in range(40):
        dm_raw = 0x800D if i == 10 else 15
        recs += _rec(2, 118, dm_raw, 74, 124, 660)
    for i in range(50):
        hr_j = 135 + int(27 * i / 49)
        st_j = 0 if (i % 7 == 0) else 3  # simulates firmware burst quantization zero second
        recs += _rec(st_j, hr_j, 26, 92, 172, 390)
    for i in range(80):
        # 60s drop from 162 to 118 -> HRR-60s ~ 44 bpm
        hr_r = max(100, int(round(162 - i * 0.73)))
        recs += _rec(0, hr_r, 0, 0, 0, 0)

    total_n = 170
    seg_hdr = struct.pack("<IIBIIIH", total_n, st_sec, 0x7F, 190, total_n, 210, 600)
    bin_det = _with_crc(hdr + seg_hdr + bytes(recs))
    fid_obj = ActivityFileId.from_bytes(fid)
    det = parse_workout_details_v9(fid_obj, bin_det)
    assert det is not None
    # Bit-15 flag 0x800D MUST be masked to 13 dm (total = 39*15 + 13 + 50*26 = 1898 dm = 189.8m, NOT 3466.6m!)
    assert abs(det["totalDistanceM"] - 189.8) < 0.2
    assert det["cadenceBySec"][st_sec] == 124
    assert det["cadenceBySec"][st_sec + 40] == 172
    assert det["cadenceBySec"][st_sec + 100] == 0
    assert det["samples"][40]["paceSecKm"] == 390

    # Store persistence + DB cadence lookup
    store = HealthRawStore(tmp_path / "health_raw.db")
    sample_rows = workout_details_to_sample_rows(det, device_id="miband11-test")
    assert store.upsert_sport_workout_samples(sample_rows) == total_n
    db_cad = store.get_workout_cadence_by_sec("miband11-test", st_sec * 1000)
    assert db_cad[st_sec + 40] == 172

    # 1 Hz workout telemetry analytics (from SQLite rows!)
    db_samples = store.list_sport_workout_samples("miband11-test", st_sec * 1000)
    tel = analyze_workout_telemetry(db_samples, exercise_type="walking", rhr_bpm=58.0, hr_max_bpm=190.0)
    assert tel["banisterTrimp"] > 1.5
    assert tel["edwardsTrimp"] > 2.0
    assert tel["peakEpocMlKg"] > 0.5
    assert tel["cardiacEfficiencyMPerBeat"] is not None and 0.4 <= tel["cardiacEfficiencyMPerBeat"] <= 1.8
    phase_labels = [p["label"] for p in tel["phases"]]
    assert "BRISK_WALK" in phase_labels
    assert "JOG" in phase_labels
    assert "STOP" in phase_labels
    assert tel["hrrGateReason"] == "ok"
    assert tel["hrr60"] is not None and 35.0 <= tel["hrr60"] <= 52.0

    # HRR gate MUST refuse when user keeps jogging after peak HR (no recovery window)
    no_rec = [
        {"ts_sec": st_sec + i, "heart_rate": 165 - (i // 10), "cadence_spm": 168, "pace_sec_km": 400}
        for i in range(90)
    ]
    tel_norec = analyze_workout_telemetry(no_rec, rhr_bpm=58.0, hr_max_bpm=190.0)
    assert tel_norec["hrr60"] is None
    assert tel_norec["hrrGateReason"] == "no_post_peak_recovery_window"

    # Kalman-RTS smoothing + hardware cadence denoising reduces zigzag heading jitter on jogging track
    pts_noisy = []
    lat0, lon0 = 30.39700, 120.26300
    for i in range(40):
        zig = 0.000018 if (i % 2 == 0) else -0.000018  # ±2m lateral multipath zigzag
        pts_noisy.append(
            {
                "tsSec": st_sec + 40 + i,
                "lat": lat0 + i * 0.000025,  # ~2.78 m/s = 10 km/h jog
                "lon": lon0 + zig,
                "accM": 6.0,
                "speedMps": 2.8,
            }
        )
    krts_pts, krts_stats = smooth_gps_kalman_rts(pts_noisy)
    assert len(krts_pts) == 40
    assert krts_stats["smoothHeadingJitterDeg"] < krts_stats["rawHeadingJitterDeg"] * 0.5
    clean_k, stats_k = denoise_gps_track(
        pts_noisy,
        steps_by_sec=det["stepsBySec"],
        cadence_spm_by_sec=det["cadenceBySec"],
        exercise_type="walking",
        enable_zupt=True,
        use_kalman_rts=True,
    )
    assert len(clean_k) == 40
    assert stats_k["cleanMaxSpeedKmh"] >= 9.0

    # Adversarial regressions:
    # 1) Plateau HRR-60s (60s @ 165 bpm then 70s standing rest -> 105 bpm) must pass from end of plateau
    plateau = [
        {"ts_sec": st_sec + i, "heart_rate": 165, "cadence_spm": 175, "pace_sec_km": 360}
        for i in range(60)
    ] + [
        {"ts_sec": st_sec + 60 + i, "heart_rate": max(100, 165 - i), "cadence_spm": 0, "pace_sec_km": 0}
        for i in range(70)
    ]
    tel_plat = analyze_workout_telemetry(plateau, rhr_bpm=58.0, hr_max_bpm=190.0)
    assert tel_plat["hrrGateReason"] == "ok"
    assert tel_plat["hrr60"] is not None and 52.0 <= tel_plat["hrr60"] <= 64.0

    # 2) Non-cadence continuous fast cycling (8 m/s, no steps/cadence) must NOT pass HRR gate
    cycling = [
        {"ts_sec": st_sec + i, "heart_rate": 170 if i < 30 else 166, "speed_mps": 8.0}
        for i in range(130)
    ]
    tel_cyc = analyze_workout_telemetry(cycling, exercise_type="biking", rhr_bpm=58.0, hr_max_bpm=190.0)
    assert tel_cyc["hrr60"] is None
    assert tel_cyc["hrrGateReason"] == "no_post_peak_recovery_window"

    # 3) Pause gap (10 min) splits phases cleanly & partial HR does NOT double cardiac efficiency
    gapped = [
        {"ts_sec": st_sec + i, "heart_rate": 120 if (i % 2 == 0) else None, "cadence_spm": 120, "speed_mps": 1.67}
        for i in range(60)
    ] + [
        {"ts_sec": st_sec + 660 + i, "heart_rate": 120, "cadence_spm": 120, "speed_mps": 1.67}
        for i in range(60)
    ]
    tel_gap = analyze_workout_telemetry(gapped, rhr_bpm=58.0, hr_max_bpm=190.0)
    assert len(tel_gap["phases"]) == 2
    assert all(p["durationSec"] == 60 and 5.5 <= p["avgSpeedKmh"] <= 6.5 for p in tel_gap["phases"])
    assert tel_gap["cardiacEfficiencyMPerBeat"] is not None and 0.75 <= tel_gap["cardiacEfficiencyMPerBeat"] <= 0.92

    # 4) Kalman-RTS re-syncs stationary ZUPT bout onto smoothed entry anchor (zero coordinate jump)
    pts_stop = [
        {"tsSec": st_sec + i, "lat": lat0 + i * 0.000015, "lon": lon0 + (0.00002 if i % 2 else -0.00002), "accM": 6.0, "speedMps": 1.5}
        for i in range(15)
    ] + [
        {"tsSec": st_sec + 15 + i, "lat": lat0 + 14 * 0.000015 + 0.0001, "lon": lon0, "accM": 10.0, "speedMps": 0.0}
        for i in range(10)
    ]
    steps_stop = {st_sec + i: (2 if i < 15 else 0) for i in range(25)}
    clean_stop, _ = denoise_gps_track(pts_stop, steps_by_sec=steps_stop, exercise_type="walking", enable_zupt=True, use_kalman_rts=True)
    assert abs(clean_stop[14]["lat"] - clean_stop[15]["lat"]) < 1e-9
    assert abs(clean_stop[14]["lon"] - clean_stop[15]["lon"]) < 1e-9

    # 5) All-zero non-ambulatory stream (indoor cycling v9: steps=0, dist_dm=0) MUST NOT bypass HRR gate
    indoor_cyc = [
        {"ts_sec": st_sec + i, "heart_rate": 180 if i < 100 else 165, "steps": 0, "dist_dm": 0}
        for i in range(200)
    ]
    tel_ic = analyze_workout_telemetry(indoor_cyc, exercise_type="biking_stationary", rhr_bpm=58.0, hr_max_bpm=190.0)
    assert tel_ic["hrr60"] is None
    assert tel_ic["hrrGateReason"] == "no_motion_signal_for_hrr_gate"

    # 6) Single-second 230 bpm optical HR spike on flat 125 bpm walk MUST NOT fabricate peak/HRR
    spike_walk = [
        {"ts_sec": st_sec + i, "heart_rate": 230 if i == 50 else 125, "cadence_spm": 100, "speed_mps": 1.2}
        for i in range(180)
    ]
    tel_spw = analyze_workout_telemetry(spike_walk, rhr_bpm=58.0, hr_max_bpm=190.0)
    assert tel_spw["hrr60"] is None
    assert tel_spw["hrrGateReason"] == "peak_hr_below_moderate_threshold"

    # 7) 26-second short cooldown after 200s plateau MUST NOT back peak into run and fabricate HRR-26s as HRR-60s
    short_cd = [
        {"ts_sec": st_sec + i, "heart_rate": 180, "cadence_spm": 170, "speed_mps": 3.0}
        for i in range(200)
    ] + [
        {"ts_sec": st_sec + 200 + i, "heart_rate": 180 - (i // 2), "cadence_spm": 0, "speed_mps": 0.0}
        for i in range(26)
    ]
    tel_scd = analyze_workout_telemetry(short_cd, rhr_bpm=58.0, hr_max_bpm=190.0)
    assert tel_scd["hrr60"] is None
    assert tel_scd["hrrGateReason"] == "insufficient_post_peak_duration"

    # 8) Non-finite lat/lon in one point MUST NOT poison surrounding valid points in smooth_gps_kalman_rts
    pts_nan = [
        {"tsSec": st_sec + i, "lat": float("nan") if i == 2 else (lat0 + i * 0.000015), "lon": lon0, "accM": 5.0}
        for i in range(6)
    ]
    krts_nan, _ = smooth_gps_kalman_rts(pts_nan)
    assert all(math.isfinite(krts_nan[i]["lat"]) and math.isfinite(krts_nan[i]["lon"]) for i in (0, 1, 3, 4, 5))


def test_audit_v2_xiaomi_sports_fixes(tmp_path: Path) -> None:
    """Adversarial regression suite covering external cross-model audit findings in xiaomi_sports + raw_store."""
    from miband_sync.raw_store import HealthRawStore, SportWorkoutRow, SportWorkoutSampleRow
    from miband_sync.xiaomi_sports import (
        _find_companion_bin_files,
        analyze_workout_telemetry,
        denoise_gps_track,
        parse_workout_details_v9,
        smooth_gps_kalman_rts,
        write_workout_gpx,
    )

    st_sec = 1_797_644_291

    # 1) Empty count==0 sentinel segment (middle + tail) skipped cleanly; bit-15 (1km lap flag) masked; hrBySec/strideBySec extracted
    flags = (1 << 7) | (0x16 << 2) | 0
    fid_bytes = struct.pack("<IbBB", st_sec, 32, 9, flags)
    fid = ActivityFileId.from_bytes(fid_bytes)
    header19 = fid_bytes + b"\x00" + b"\x00" * 11
    seg_hdr_real = struct.pack("<IIBIIIH", 2, st_sec, 0x7F, 3, 2, 4, 500)
    rec0 = bytearray(25)
    rec0[0] = 0x12  # 2 steps
    rec0[1] = 148   # HR
    struct.pack_into("<H", rec0, 6, 0x800D)  # bit-15 1.0km auto-lap flag + 13 dm
    struct.pack_into("<H", rec0, 8, 65)      # stride 65 cm
    rec0[14] = 140
    struct.pack_into("<H", rec0, 15, 480)
    rec1 = bytearray(rec0)
    struct.pack_into("<H", rec1, 6, 14)
    seg_hdr_empty = struct.pack("<IIBIIIH", 0, st_sec + 2, 0x7F, 0, 0, 0, 0)
    raw_v9 = header19 + seg_hdr_real + bytes(rec0) + bytes(rec1) + b"\x00\x00\x00\x00" + seg_hdr_empty
    det = parse_workout_details_v9(fid, raw_v9)
    assert det is not None
    assert len(det["segments"]) == 1
    assert det["pauseCount"] == 0
    assert det["totalDistanceM"] == 2.7  # (13 + 14) / 10
    assert det["hrBySec"] == {st_sec: 148, st_sec + 1: 148}
    assert det["strideBySec"] == {st_sec: 65, st_sec + 1: 65}

    # 2) write_workout_gpx embeds <gpxtpx:hr>, <speed>, <hAcc> & companion finder tolerates ±10s drift
    gpx_out = write_workout_gpx(
        [
            {"tsSec": st_sec, "lat": 30.397, "lon": 120.263, "alt": 12.3, "speedMps": 2.45, "accM": 3.5},
            {"tsSec": st_sec + 1, "lat": 30.39702, "lon": 120.263, "alt": 12.4, "speedMps": 2.50, "accM": 3.2},
        ],
        tmp_path / "band_soccer.gpx",
        name="足球",
        hr_by_sec={st_sec: 162, st_sec + 1: 166},
    )
    gpx_txt = gpx_out.read_text(encoding="utf-8")
    assert 'xmlns:miband="https://miband-sync.local/gpx/1"' in gpx_txt
    assert "<gpxtpx:hr>162</gpxtpx:hr>" in gpx_txt
    assert "<miband:kalmanSpeed>2.45</miband:kalmanSpeed>" in gpx_txt
    assert "<speed>" not in gpx_txt  # Must NOT emit bare <speed> that GPX parser mistakes for GNSS Doppler
    assert "<miband:hAcc>3.50</miband:hAcc>" in gpx_txt

    raw_dir = tmp_path / "raw_bin"
    raw_dir.mkdir()
    shifted_stamp = datetime.fromtimestamp(st_sec + 3, tz=timezone.utc).strftime("%Y%m%dT%H%M%S")
    (raw_dir / f"{shifted_stamp}_01_16_00_v9.bin").write_bytes(raw_v9)
    found = _find_companion_bin_files(raw_dir, fid, detail_type=0, ts_tolerance_sec=10)
    assert len(found) == 1

    # 3) Kalman-RTS defaults to True, preserves Kalman state velocity (not overwritten by raw seg/dt), and supports 10 Hz
    pts_10hz = [
        {"tsSec": float(st_sec) + i * 0.1, "lat": 30.397 + i * 0.000004, "lon": 120.263, "accM": 1.5}
        for i in range(25)
    ]
    sm_10hz, st_10hz = smooth_gps_kalman_rts(pts_10hz)
    assert st_10hz["segmentsSmoothed"] == 1
    # 0.000004 deg lat / 0.1s ≈ 4.45 m/s; old dt=max(1.0) bug distorted this by 10x!
    assert 3.5 <= sm_10hz[12]["speedMps"] <= 5.2

    pts_zig = [
        {"tsSec": st_sec + i, "lat": 30.397 + i * 0.000014, "lon": 120.263 + (0.000035 if i % 2 else -0.000035), "accM": 8.0}
        for i in range(20)
    ]
    clean_def, stats_def = denoise_gps_track(pts_zig, exercise_type="walking")
    assert stats_def["smootherMode"] == "kalman_rts"
    # Verify Kalman velocity is preserved (not overwritten by higher raw 2-point chord speed)
    assert clean_def[10]["speedMps"] is not None

    # 4) STOP phase zero-step dist_dm=78 MUST gate to 0.0 km/h (no 28.08 km/h leak), and stride_cm=85 clips 16.45 km/h jog spike
    stop_samples = [
        {"ts_sec": st_sec + i, "heart_rate": 115, "steps": 2, "cadence_spm": 118, "dist_dm": 14, "stride_cm": 70}
        for i in range(20)
    ] + [
        {
            "ts_sec": st_sec + 20 + i,
            "heart_rate": 95,
            "steps": 0,
            "cadence_spm": 0,
            "dist_dm": 78 if i == 10 else 0,
            "is_stationary": 0,
        }
        for i in range(30)
    ]
    stop_samples_clean = [dict(s, dist_dm=0 if s["ts_sec"] == st_sec + 30 else s["dist_dm"]) for s in stop_samples]
    tel_stop = analyze_workout_telemetry(stop_samples, exercise_type="walking")
    tel_stop_ref = analyze_workout_telemetry(stop_samples_clean, exercise_type="walking")
    stop_phases = [p for p in tel_stop["phases"] if p["label"] == "STOP"]
    # Zero-step dist_dm=78 MUST contribute 0.0m and never leak 28.08 km/h into STOP phase
    assert tel_stop["totalDistanceM"] == tel_stop_ref["totalDistanceM"]
    assert stop_phases and all(p["maxSpeedKmh"] < 6.5 for p in stop_phases)

    # 173 spm jog with measured 85 cm stride + single 16.45 km/h (4.57 m/s) GPS spike
    pts_jog_spike = []
    cad_map: dict[int, int] = {}
    stride_map: dict[int, int] = {}
    steps_map: dict[int, int] = {}
    lat_j = 30.397
    for i in range(20):
        lat_j += 0.000042 if i == 10 else 0.000022  # ~16.8 km/h spike vs ~8.8 km/h jog
        pts_jog_spike.append({"tsSec": st_sec + i, "lat": lat_j, "lon": 120.263, "accM": 5.0})
        cad_map[st_sec + i] = 173
        stride_map[st_sec + i] = 85
        steps_map[st_sec + i] = 3
    _, stats_js = denoise_gps_track(
        pts_jog_spike,
        steps_by_sec=steps_map,
        cadence_spm_by_sec=cad_map,
        stride_cm_by_sec=stride_map,
        exercise_type="walking",
    )
    assert stats_js["spikesRemoved"] >= 1
    assert stats_js["cleanMaxSpeedKmh"] < 13.5

    # 5) HRR-60s MUST reject peak 165 -> 48s rest -> +49s sprint re-acceleration (passes wide rec60 avg, caught ONLY by at60 gate!)
    reaccel = (
        [{"ts_sec": st_sec + i, "heart_rate": 165, "cadence_spm": 175, "speed_mps": 3.2} for i in range(20)]
        + [{"ts_sec": st_sec + 20 + i, "heart_rate": 165 - i, "cadence_spm": 0, "speed_mps": 0.0} for i in range(48)]
        + [{"ts_sec": st_sec + 68 + i, "heart_rate": 135 + i, "cadence_spm": 180, "speed_mps": 4.2} for i in range(25)]
    )
    tel_re = analyze_workout_telemetry(reaccel, exercise_type="running", rhr_bpm=58.0, hr_max_bpm=190.0)
    assert tel_re["hrr60"] is None
    assert tel_re["hrrGateReason"] == "reacceleration_during_hrr_window"
    assert tel_re["epocMethod"] == "dual_exp_hrr_proxy"
    assert tel_re["peakEpocProxyScore"] > 0.0

    # 6) Partial 60s GPS MUST NOT overwrite full 1595s Summary speed_max_kmh / distance_m in ANY arrival order,
    #    whereas full-coverage (>=85%) denoised GPS cleanly supersedes raw inflated Summary without MAX() ratchet!
    for order in (("summary_first", "gps_first")):
        st_db = HealthRawStore(tmp_path / f"order_{order}.db")
        s_row = SportWorkoutRow(
            device_id="dev1", start_ts_ms=st_sec * 1000, end_ts_ms=(st_sec + 1595) * 1000,
            duration_sec=1595, file_subtype=0x16, exercise_type="walking", title="健走",
            distance_m=798, speed_max_kmh=10.86, has_gps=0, source="band_sport",
        )
        g_partial = SportWorkoutRow(
            device_id="dev1", start_ts_ms=st_sec * 1000, end_ts_ms=(st_sec + 60) * 1000,
            duration_sec=60, file_subtype=0x16, exercise_type="walking", title="健走",
            distance_m=83, speed_max_kmh=8.31, has_gps=1, gpx_path="/tmp/p.gpx", source="band_sport",
        )
        batch = [s_row, g_partial] if order == "summary_first" else [g_partial, s_row]
        for r in batch:
            st_db.upsert_sport_workouts([r])
        got = st_db.list_sport_workouts("dev1")[0]
        assert got["distance_m"] == 798
        assert got["speed_max_kmh"] == 10.86
        assert got["has_gps"] == 1

        # Full-coverage denoised GPS (>=85%) supersedes inflated summary (no MAX lock-in)
        s_full = SportWorkoutRow(
            device_id="dev1", start_ts_ms=(st_sec + 5000) * 1000, end_ts_ms=(st_sec + 6000) * 1000,
            duration_sec=1000, file_subtype=0x16, exercise_type="walking", title="健走",
            distance_m=1066, speed_max_kmh=14.9, has_gps=0, source="band_sport",
        )
        g_full = SportWorkoutRow(
            device_id="dev1", start_ts_ms=(st_sec + 5000) * 1000, end_ts_ms=(st_sec + 5950) * 1000,
            duration_sec=950, file_subtype=0x16, exercise_type="walking", title="健走",
            distance_m=950, speed_max_kmh=11.3, has_gps=1, gpx_path="/tmp/f.gpx", source="band_sport",
        )
        for r in ([s_full, g_full] if order == "summary_first" else [g_full, s_full]):
            st_db.upsert_sport_workouts([r])
        got_f = [w for w in st_db.list_sport_workouts("dev1") if w["start_ts_ms"] == (st_sec + 5000) * 1000][0]
        assert got_f["distance_m"] == 950
        assert got_f["speed_max_kmh"] == 11.3

    # 7) Cycle-1 regression guards:
    # 7a) _resolve_workout_start_ms MUST NOT poison cadence/stride lookup with GPS-only rows (cadence_spm IS NULL)
    st_c1 = HealthRawStore(tmp_path / "cycle1_guards.db")
    st_c1.upsert_sport_workout_samples(
        [
            SportWorkoutSampleRow(device_id="dev1", workout_start_ms=st_sec * 1000, ts_sec=st_sec, lat=30.397, lon=120.263, source="band_gps"),
            SportWorkoutSampleRow(device_id="dev1", workout_start_ms=(st_sec + 2) * 1000, ts_sec=st_sec + 2, steps=2, cadence_spm=120, stride_cm=70, source="band_v9"),
        ]
    )
    assert st_c1.get_workout_cadence_by_sec("dev1", st_sec * 1000) == {st_sec + 2: 120}
    assert st_c1.get_workout_stride_by_sec("dev1", st_sec * 1000) == {st_sec + 2: 70}

    # 7b) list_sport_workouts(limit=2) MUST return the 2 NEWEST workouts in ascending order (never drop newest!)
    for idx_w in range(5):
        t_w = (st_sec + 10000 + idx_w * 3600) * 1000
        st_c1.upsert_sport_workouts(
            [
                SportWorkoutRow(
                    device_id="dev1", start_ts_ms=t_w, end_ts_ms=t_w + 1800_000,
                    duration_sec=1800, file_subtype=0x16, exercise_type="walking", title=f"W{idx_w}",
                    distance_m=1000, source="band_sport",
                )
            ]
        )
    newest2 = st_c1.list_sport_workouts("dev1", limit=2)
    assert [w["title"] for w in newest2] == ["W3", "W4"]

    # 7c) Non-ambulatory biking workout MUST preserve dist_dm when steps == 0
    bike_samples = [
        {"ts_sec": st_sec + i, "heart_rate": 132, "steps": 0, "cadence_spm": 0, "dist_dm": 55, "is_stationary": 0}
        for i in range(30)
    ]
    tel_bike = analyze_workout_telemetry(bike_samples, exercise_type="biking")
    assert tel_bike["totalDistanceM"] >= 150.0

    # 7d) Cadence-only HRR re-acceleration (no GPS speed) MUST still be rejected
    reaccel_cad = (
        [{"ts_sec": st_sec + i, "heart_rate": 166, "cadence_spm": 175} for i in range(20)]
        + [{"ts_sec": st_sec + 20 + i, "heart_rate": 166 - i, "cadence_spm": 0} for i in range(48)]
        + [{"ts_sec": st_sec + 68 + i, "heart_rate": 138 + i, "cadence_spm": 178} for i in range(20)]
    )
    tel_cad_re = analyze_workout_telemetry(reaccel_cad, exercise_type="running", rhr_bpm=58.0, hr_max_bpm=190.0)
    assert tel_cad_re["hrr60"] is None
    assert tel_cad_re["hrrGateReason"] == "reacceleration_during_hrr_window"

    # 7e) Outdoor soccer sprint (6.5 m/s = 23.4 km/h) MUST NOT be clipped to 5.0 m/s walking cap when exercise_type="soccer"
    lat_s = 30.397
    pts_soc = []
    for i in range(20):
        lat_s += (6.5 if 6 <= i <= 12 else 2.5) / 111132.0
        pts_soc.append({"tsSec": st_sec + i, "lat": lat_s, "lon": 120.263, "accM": 2.5})
    _, stats_soc = denoise_gps_track(pts_soc, exercise_type="soccer")
    assert stats_soc["cleanMaxSpeedKmh"] >= 20.0
    assert stats_soc["spikesRemoved"] == 0

    # 8) Cycle-2 regression guards:
    # 8a) smooth_gps_kalman_rts stats must be JSON-serializable (no raw set leak)
    import json as _json

    _json.dumps(st_10hz)

    # 8b) load_companion_sport_meta decodes companion v9 01_16_01_v9.bin header (NOT GPS v2!) -> resolves soccer (600)
    from miband_sync.xiaomi_sports import load_companion_sport_meta

    raw_soc_dir = tmp_path / "raw_soc_v9"
    raw_soc_dir.mkdir()
    sum_flags = (1 << 7) | (0x16 << 2) | 1
    sum_fid_bytes = struct.pack("<IbBB", st_sec, 32, 9, sum_flags)
    # Build realistic v9 0x16 summary: 8-byte prefix (7-byte fid + 1) + 13-byte v9 header (with non-zero bytes[16:20])
    # + fields at offset 8+13=21: u16 xiaomi_type=600, u32 ts_start, u32 ts_end, u32 dur
    body_soc = bytearray(sum_fid_bytes + b"\x00")  # 8 bytes prefix
    body_soc += b"\x01\x02\x03\x04\x05\x06\x07\x08\x09\x0A\x0B\x0C\x0D"  # 13 bytes v9 header (non-zero!)
    body_soc += struct.pack("<HIII", 600, st_sec, st_sec + 3600, 3600)
    body_soc += b"\x00" * 60
    import zlib as _zlib

    raw_sum_v9 = bytes(body_soc) + struct.pack("<I", _zlib.crc32(body_soc) & 0xFFFFFFFF)
    stamp_s = datetime.fromtimestamp(st_sec, tz=timezone.utc).strftime("%Y%m%dT%H%M%S")
    (raw_soc_dir / f"{stamp_s}_01_16_01_v9.bin").write_bytes(raw_sum_v9)
    # Corrupt second file to verify logger.warning never raises NameError
    (raw_soc_dir / f"{stamp_s}_01_16_00_v9.bin").write_bytes(b"\x00" * 45)
    gps_fid_v2 = ActivityFileId.from_bytes(struct.pack("<IbBB", st_sec + 2, 32, 2, (1 << 7) | (0x16 << 2) | 2))
    assert load_companion_sport_meta(raw_soc_dir, gps_fid_v2) == ("soccer", "足球")

    # 8c) Same-batch ±10s upsert_sport_workouts([summary, gps]) snaps into ONE row (not 2 duplicates)
    #     AND get_workout_exercise_type ignores GPS-only rows (xiaomi_type IS NULL)
    st_c2 = HealthRawStore(tmp_path / "cycle2_batch.db")
    g_only = SportWorkoutRow(
        device_id="dev1", start_ts_ms=(st_sec + 3) * 1000, end_ts_ms=(st_sec + 63) * 1000,
        duration_sec=60, file_subtype=0x16, exercise_type="walking", title="户外运动",
        distance_m=80, speed_max_kmh=8.0, has_gps=1, source="band_gps",
    )
    st_c2.upsert_sport_workouts([g_only])
    assert st_c2.get_workout_exercise_type("dev1", (st_sec + 3) * 1000) is None  # Must NOT return unverified GPS guess!
    st_c2_b = HealthRawStore(tmp_path / "cycle2_samebatch.db")
    s_b = SportWorkoutRow(
        device_id="dev1", start_ts_ms=st_sec * 1000, end_ts_ms=(st_sec + 1800) * 1000,
        duration_sec=1800, file_subtype=0x16, xiaomi_type=600, exercise_type="soccer", title="足球",
        distance_m=2400, speed_max_kmh=21.5, has_gps=0, source="band_sport",
    )
    g_b = SportWorkoutRow(
        device_id="dev1", start_ts_ms=(st_sec + 3) * 1000, end_ts_ms=(st_sec + 63) * 1000,
        duration_sec=60, file_subtype=0x16, exercise_type="walking", title="户外运动",
        distance_m=80, speed_max_kmh=8.0, has_gps=1, source="band_sport",
    )
    st_c2_b.upsert_sport_workouts([s_b, g_b])
    rows_b = st_c2_b.list_sport_workouts("dev1")
    assert len(rows_b) == 1
    assert rows_b[0]["distance_m"] == 2400 and rows_b[0]["speed_max_kmh"] == 21.5 and rows_b[0]["has_gps"] == 1
    assert st_c2_b.get_workout_exercise_type("dev1", (st_sec + 3) * 1000) == "soccer"

    # 8d) swimming_open_water with 6 false arm-stroke steps MUST preserve 100% of dist_dm
    swim_samples = [
        {"ts_sec": st_sec + i, "heart_rate": 140, "steps": 1 if i < 6 else 0, "cadence_spm": 0, "dist_dm": 12, "is_stationary": 0}
        for i in range(60)
    ]
    tel_swim = analyze_workout_telemetry(swim_samples, exercise_type="swimming_open_water")
    assert tel_swim["totalDistanceM"] == 72.0


def test_v3_gps_coverage_integral_and_authoritative_exercise_other(tmp_path: Path) -> None:
    """v3 regressions: Major-2 good_acc bounded coverage (0.2Hz, indoor junk, all-junk trap) & Minor-3 exercise_other."""
    from miband_sync.raw_store import SportWorkoutRow
    from miband_sync.xiaomi_sports import parse_workout_gps_with_samples

    st_sec = 1797700000

    def _build_custom_gps_v2(pts_spec: list[tuple[int, float, float, float, float]]) -> tuple[bytes, bytes]:
        flags = (1 << 7) | (0x16 << 2) | 2
        fid_b = struct.pack("<IbBB", st_sec, 32, 2, flags)
        body = bytearray(fid_b + b"\x00\x01")
        for ts_s, lat, lon, acc_m, spd_mps in pts_spec:
            spd_raw = (int(round(spd_mps * 10.0)) << 4) & 0xFFF0
            body += struct.pack("<IfffH", ts_s, lon, lat, acc_m, spd_raw)
        return fid_b, _with_crc(bytes(body))

    # 1) Mode 1: 0.2 Hz full-session valid GPS (every 5s for 1800s -> 361 valid pts) MUST qualify (>=85%)
    pts_02hz = [(st_sec + i * 5, 39.93 + i * 0.000065, 116.447, 3.0, 1.44) for i in range(361)]
    fid_b1, raw_g1 = _build_custom_gps_v2(pts_02hz)
    row_02hz, _, _, st_02hz = parse_workout_gps_with_samples(ActivityFileId.from_bytes(fid_b1), raw_g1, device_id="d1")
    assert row_02hz is not None
    assert st_02hz["validGpsCoverageSec"] == 1800
    assert row_02hz.gps_valid_sec == 1800
    assert row_02hz.duration_sec == 1800
    assert row_02hz.speed_max_kmh is not None and row_02hz.speed_max_kmh < 7.0

    # Both Summary->GPS and GPS->Summary arrival orders overwrite cold-start Summary 26.8 km/h!
    for order in ("sum_first", "gps_first"):
        db_m1 = HealthRawStore(tmp_path / f"m1_{order}.db")
        sum_row = SportWorkoutRow(
            device_id="d1", start_ts_ms=st_sec * 1000, end_ts_ms=(st_sec + 1800) * 1000,
            duration_sec=1800, file_subtype=0x16, xiaomi_type=2, exercise_type="walking", title="户外健走",
            distance_m=2600, speed_max_kmh=26.8, has_gps=0, source="sum",
        )
        seq = [sum_row, row_02hz] if order == "sum_first" else [row_02hz, sum_row]
        for item in seq:
            db_m1.upsert_sport_workouts([item])
        w1 = db_m1.list_sport_workouts("d1")[0]
        assert w1["speed_max_kmh"] < 7.0, f"0.2 Hz valid GPS failed to override 26.8 in {order}"

    # 2) Mode 2: 60s outdoor + 1535s indoor accM=300m junk + 5s outdoor MUST NOT fake 85% coverage or wipe distance
    pts_junk = (
        [(st_sec + s, 39.93 + s * 0.000012, 116.447, 3.0, 1.3) for s in range(60)]
        + [(st_sec + s, 39.93 + 60 * 0.000012 + (s % 2) * 0.0005, 116.447, 300.0, 0.0) for s in range(60, 1595)]
        + [(st_sec + s, 39.93 + 60 * 0.000012 + (s - 1595) * 0.000012, 116.447, 3.0, 1.3) for s in range(1595, 1600)]
    )
    fid_b2, raw_g2 = _build_custom_gps_v2(pts_junk)
    row_junk, _, _, st_junk = parse_workout_gps_with_samples(ActivityFileId.from_bytes(fid_b2), raw_g2, device_id="d1")
    assert row_junk is not None
    assert st_junk["validGpsCoverageSec"] == 63  # 59s + 4s (1536s dropout contributes 0s!)
    assert row_junk.gps_valid_sec == 63

    # 3) All-indoor accM=300m trap (len(good_acc) == 0 -> work=dedup fallback MUST yield validGpsCoverageSec == 0
    #    AND suppress spiderweb distance_m / speed_max_kmh completely even if Summary lacks them!)
    pts_all_junk = [(st_sec + s, 39.93 + (s % 2) * 0.0004, 116.447, 300.0, 0.0) for s in range(1600)]
    fid_b3, raw_g3 = _build_custom_gps_v2(pts_all_junk)
    row_all_junk, _, _, st_all_junk = parse_workout_gps_with_samples(ActivityFileId.from_bytes(fid_b3), raw_g3, device_id="d1")
    assert row_all_junk is not None
    assert st_all_junk["validGpsCoverageSec"] == 0
    assert row_all_junk.gps_valid_sec == 0
    assert row_all_junk.distance_m is None and row_all_junk.speed_max_kmh is None

    # 3b) Dedicated gps_valid_sec prevents revised Summary 2 from being blocked after partial GPS + Summary 1!
    db_rev = HealthRawStore(tmp_path / "m2_revised_sum.db")
    db_rev.upsert_sport_workouts([
        SportWorkoutRow(
            device_id="d1", start_ts_ms=st_sec * 1000, end_ts_ms=(st_sec + 1600) * 1000,
            duration_sec=1600, file_subtype=0x16, xiaomi_type=2, exercise_type="walking", title="户外健走",
            distance_m=None, speed_max_kmh=None, has_gps=0, source="sum1",
        ),
        row_junk,  # gps_valid_sec=63 (<85% of 1600)
    ])
    db_rev.upsert_sport_workouts([
        SportWorkoutRow(
            device_id="d1", start_ts_ms=st_sec * 1000, end_ts_ms=(st_sec + 1600) * 1000,
            duration_sec=1600, file_subtype=0x16, xiaomi_type=2, exercise_type="walking", title="户外健走",
            distance_m=4200, speed_max_kmh=11.2, has_gps=0, source="sum2",
        )
    ])
    w_rev = db_rev.list_sport_workouts("d1")[0]
    assert w_rev["distance_m"] == 4200 and w_rev["speed_max_kmh"] == 11.2

    # 3c) denoise_gps_track single-point early return includes validGpsCoverageSec & smootherMode
    _, st_one = denoise_gps_track([{"tsSec": st_sec, "lat": 39.93, "lon": 116.447, "accM": 3.0}])
    assert st_one["validGpsCoverageSec"] == 0 and st_one["smootherMode"] == "kalman_rts"

    # 3d) Cycle-2: Halftime-paused outdoor GPS (active_sec=300s, wall-clock 420s with 120s pause) MUST qualify >=85%
    #     AND preserve Summary active_sec=300 (never inflated to 420s!)
    pts_pause = (
        [(st_sec + s, 39.93 + s * 0.000018, 116.447, 4.0, 2.0) for s in range(150)]
        + [(st_sec + 270 + s, 39.93 + (150 + s) * 0.000018, 116.447, 4.0, 2.0) for s in range(150)]
    )
    fid_bp, raw_gp = _build_custom_gps_v2(pts_pause)
    row_pause, _, _, _ = parse_workout_gps_with_samples(ActivityFileId.from_bytes(fid_bp), raw_gp, device_id="d1")
    assert row_pause is not None and row_pause.gps_valid_sec == 298
    for order in ("sum_first", "gps_first"):
        db_p = HealthRawStore(tmp_path / f"pause_{order}.db")
        sum_p = SportWorkoutRow(
            device_id="d1", start_ts_ms=st_sec * 1000, end_ts_ms=(st_sec + 420) * 1000,
            duration_sec=300, file_subtype=0x16, xiaomi_type=600, exercise_type="soccer", title="足球",
            distance_m=1200, speed_max_kmh=34.0, has_gps=0, source="sum",
        )
        for item in ([sum_p, row_pause] if order == "sum_first" else [row_pause, sum_p]):
            db_p.upsert_sport_workouts([item])
        wp = db_p.list_sport_workouts("d1")[0]
        assert wp["duration_sec"] == 300  # Active duration preserved, NOT inflated to 420s!
        assert wp["speed_max_kmh"] < 15.0  # Valid paused GPS overrode 34.0 multipath spike!

    # 3d-2) Cycle-3 Major #2: Legacy 0x01 v4 Summary (has_gps=0, xiaomi_type=None, active_sec=300) + paused GPS
    for order in ("sum_first", "gps_first"):
        db_p01 = HealthRawStore(tmp_path / f"pause01_{order}.db")
        sum_p01 = SportWorkoutRow(
            device_id="d1", start_ts_ms=st_sec * 1000, end_ts_ms=(st_sec + 420) * 1000,
            duration_sec=300, file_subtype=0x01, xiaomi_type=None, exercise_type="running", title="户外跑步",
            calories=320, hr_avg=156, distance_m=1200, speed_max_kmh=28.0, has_gps=0, source="sum_v4",
        )
        for item in ([sum_p01, row_pause] if order == "sum_first" else [row_pause, sum_p01]):
            db_p01.upsert_sport_workouts([item])
        wp01 = db_p01.list_sport_workouts("d1")[0]
        assert wp01["duration_sec"] == 300 and wp01["speed_max_kmh"] < 15.0

    # 3e) Cycle-2: Mixed 100s outdoor + 1700s indoor accM=300m MUST preserve full end_ts_ms (not truncate to 99s!)
    pts_tail_junk = (
        [(st_sec + s, 39.93 + s * 0.000012, 116.447, 4.0, 1.3) for s in range(100)]
        + [(st_sec + s, 39.93 + (s % 2) * 0.0004, 116.447, 300.0, 0.0) for s in range(100, 1800)]
    )
    fid_bt, raw_gt = _build_custom_gps_v2(pts_tail_junk)
    row_tail, _, _, _ = parse_workout_gps_with_samples(ActivityFileId.from_bytes(fid_bt), raw_gt, device_id="d1")
    assert row_tail is not None
    assert row_tail.gps_valid_sec == 99
    assert row_tail.duration_sec == 1799
    assert row_tail.end_ts_ms == (st_sec + 1799) * 1000

    for label, g_row in (("mixed_junk", row_junk), ("all_junk", row_all_junk)):
        for order in ("sum_first", "gps_first"):
            db_m2 = HealthRawStore(tmp_path / f"m2_{label}_{order}.db")
            sum_r = SportWorkoutRow(
                device_id="d1", start_ts_ms=st_sec * 1000, end_ts_ms=(st_sec + 1600) * 1000,
                duration_sec=1600, file_subtype=0x16, xiaomi_type=2, exercise_type="walking", title="户外健走",
                distance_m=1850, speed_max_kmh=8.0, has_gps=0, source="sum",
            )
            for item in ([sum_r, g_row] if order == "sum_first" else [g_row, sum_r]):
                db_m2.upsert_sport_workouts([item])
            w2 = db_m2.list_sport_workouts("d1")[0]
            assert w2["distance_m"] == 1850, f"Summary distance 1850 wiped under {label}/{order}: got {w2['distance_m']}"

    # 4) Minor-3: 0x16 container with xiaomi_type=17 (Triathlon -> exercise_other) MUST trigger cross-batch re-denoise
    #    and lift the 8.0 km/h walking speed cap (preserving ~25 km/h cycling leg!)
    cfg = _cfg(tmp_path / "tri_cfg")
    store_tri = HealthRawStore(cfg.raw_db_path)
    tri_st = st_sec + 10000
    # 60s of ~7.0 m/s (~25.2 km/h) cycling leg under subtype 0x16
    lat_step = 7.0 / 111132.0
    pts_tri = [(tri_st + s, 31.23 + s * lat_step, 121.47, 3.0, 7.0) for s in range(60)]
    fid_tri_gps = struct.pack("<IbBB", tri_st, 32, 2, (1 << 7) | (0x16 << 2) | 2)
    body_tg = bytearray(fid_tri_gps + b"\x00\x01")
    for ts_s, lat, lon, acc_m, spd_mps in pts_tri:
        body_tg += struct.pack("<IfffH", ts_s, lon, lat, acc_m, (int(round(spd_mps * 10.0)) << 4) & 0xFFF0)
    raw_tri_gps = _with_crc(bytes(body_tg))

    # Build 0x16 v9 Summary with xiaomi_type=17 (铁人三项 -> exercise_other)
    fid_tri_sum = struct.pack("<IbBB", tri_st, 32, 9, (1 << 7) | (0x16 << 2) | 1)
    sum_pay = bytearray(fid_tri_sum + b"\x00" + b"\x00" * 13)
    sum_pay += struct.pack("<H", 17)  # xiaomi_type = 17 (Triathlon -> exercise_other)
    sum_pay += struct.pack("<IIII", tri_st, tri_st + 60, 60, 60)
    sum_pay += struct.pack("<I", 420)  # distance_m
    sum_pay += struct.pack("<HH", 20, 18)  # cal
    sum_pay += struct.pack("<III", 142, 140, 150)  # pace avg/max/min
    sum_pay += struct.pack("<ff", 7.0, 7.2)  # speed avg/max (m/s)
    sum_pay += struct.pack("<IHHHBBB", 0, 0, 0, 0, 150, 165, 130)
    sum_pay += b"\x00" * 20
    sum_pay += struct.pack("<fB", 2.0, 0) + struct.pack("<f", 1.0) + b"\x00" * 10
    raw_tri_sum = _with_crc(bytes(sum_pay))

    # Batch 1: GPS arrives BEFORE Summary -> defaults to 0x16 walking (8.0 km/h cap!)
    ingest_mobile_raw_bins(
        store_tri,
        cfg,
        [{"fileIdB64": base64.b64encode(fid_tri_gps).decode(), "dataB64": base64.b64encode(raw_tri_gps).decode()}],
    )
    w_before = store_tri.list_sport_workouts(cfg.device_id)[0]
    assert w_before["exercise_type"] == "walking"
    assert w_before["speed_max_kmh"] <= 8.1

    # Batch 2: 01_16_01_v9 Summary (xiaomi_type=17 -> exercise_other) arrives -> MUST trigger cross-batch re-denoise!
    ingest_mobile_raw_bins(
        store_tri,
        cfg,
        [{"fileIdB64": base64.b64encode(fid_tri_sum).decode(), "dataB64": base64.b64encode(raw_tri_sum).decode()}],
    )
    w_after = store_tri.list_sport_workouts(cfg.device_id)[0]
    assert w_after["exercise_type"] == "exercise_other"
    assert w_after["title"] == "铁人三项"
    assert w_after["speed_max_kmh"] >= 23.0  # Walking 8 km/h cap lifted!
    assert store_tri.get_workout_exercise_type(cfg.device_id, tri_st * 1000) == "exercise_other"









