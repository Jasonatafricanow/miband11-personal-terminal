"""Tests for Mi Band 11 TYPE_SPORTS binary parsers, GPX track export, and Layer A auto-workouts."""

from __future__ import annotations

import base64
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

    # Build noisy GPS track: 10s outdoor walk (with 1 doorway multipath spike at t+3!)
    # + 12s indoor stationary spider-web drift (±18m random jumps while steps==0!)
    # + 8s walk home
    pts: list[dict] = []
    lat0, lon0 = 31.23000, 121.47000
    for i in range(10):
        lat = lat0 + i * 0.000012  # ~1.33 m/s = 4.8 km/h
        lon = lon0
        if i == 3:
            lat += 0.00040  # ~44m 1-second doorway multipath spike (~160 km/h!)
        pts.append({"tsSec": st_sec + i, "lat": lat, "lon": lon, "alt": 10.0, "speedMps": 3.0 if i == 3 else 1.3, "accM": 5.5})
    shop_lat = lat0 + 9 * 0.000012
    for i in range(12):
        # Indoor low-signal GPS bouncing ±18m every second while user sits still (steps==0)
        jitter = 0.00016 if (i % 2 == 0) else -0.00016
        pts.append({"tsSec": st_sec + 15 + i, "lat": shop_lat + jitter, "lon": lon0 + jitter, "alt": 10.0, "speedMps": 2.8, "accM": 14.0})
    for i in range(8):
        pts.append({"tsSec": st_sec + 27 + i, "lat": shop_lat + (i + 1) * 0.000012, "lon": lon0, "alt": 10.0, "speedMps": 1.3, "accM": 5.0})

    clean, stats = denoise_gps_track(pts, steps_by_sec=det["stepsBySec"], exercise_type="walking")
    assert stats["stationaryClamped"] == 12
    assert stats["spikesRemoved"] >= 1
    assert stats["cleanMaxSpeedKmh"] <= 9.0
    assert stats["rawDistanceM"] > 250.0  # polluted by indoor spider-web + doorway spike
    assert stats["cleanDistanceM"] < 60.0  # true walking displacement (~24m)
    # Every indoor stationary point locked cleanly onto the anchor coordinate
    indoor = [p for p in clean if st_sec + 15 <= p["tsSec"] < st_sec + 27]
    assert len(indoor) == 12
    assert len({(round(p["lat"], 7), round(p["lon"], 7)) for p in indoor}) == 1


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

    # Build minimal walking summary v22 with raw polluted maxSpeed = 10.86 km/h
    flags_sum = (1 << 7) | (0x16 << 2) | 1
    fid_sum = struct.pack("<IbBB", st_sec, 32, 22, flags_sum)
    # Upload GPS BEFORE Details & Summary to prove order-independence!
    res = ingest_mobile_raw_bins(
        store,
        cfg,
        [
            {"fileIdB64": base64.b64encode(fid_gps).decode(), "dataB64": base64.b64encode(bin_gps).decode()},
            {"fileIdB64": base64.b64encode(fid_det).decode(), "dataB64": base64.b64encode(bin_det).decode()},
        ],
    )
    assert res["ok"] is True
    rows = store.list_sport_workouts(cfg.device_id)
    assert len(rows) == 1
    assert rows[0]["exercise_type"] == "walking"
    assert rows[0]["speed_max_kmh"] is not None and rows[0]["speed_max_kmh"] <= 9.0
    assert rows[0]["gpx_path"] and Path(rows[0]["gpx_path"]).is_file()

