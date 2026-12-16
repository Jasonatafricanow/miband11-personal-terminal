"""Tests for Stage 2A/2B Mobile Bridge (Health Connect export, raw-bin uplink, RPK proxy, timeline)."""

from __future__ import annotations

import base64
import json
import struct
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from miband_sync import band_bridge
from miband_sync.config import Config
from miband_sync.desk_coach import save_pc_presence
from miband_sync.mobile_bridge import (
    append_mobile_timeline_events,
    build_day_activity_timeline,
    export_health_connect_delta,
    ingest_mobile_raw_bins,
    proxy_mobile_rpk_command,
    record_mobile_heartbeat_and_poll_outbox,
)
from miband_sync.raw_store import (
    ActivityMinuteRow,
    DailySummaryRow,
    HealthRawStore,
    SleepSessionRow,
    SleepStageRow,
)


def _cfg(tmp_path: Path) -> Config:
    return replace(
        Config.from_env(tmp_path),
        device_id="miband11-test",
        nutrition_member_id="jason",
        nutrition_webhook_url="",
        workbench_url="",
        workbench_owner_token="",
    )


def test_export_health_connect_delta_cursor_and_sleep_stages(tmp_path: Path, monkeypatch: Any) -> None:
    cfg = _cfg(tmp_path)
    store = HealthRawStore(cfg.raw_db_path)

    base_ms = int(datetime(2026, 12, 16, 0, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    store.upsert_activity_minutes(
        [
            ActivityMinuteRow("miband11-test", base_ms + i * 60_000, "2026-12-16", 10 + i, 72 + i, 98 if i == 2 else None, 40, 800, 2, None, 1, 1, "nas_ble", is_worn=1)
            for i in range(5)
        ]
    )
    sl_start = base_ms - 6 * 3600_000
    sl_wake = base_ms - 2 * 3600_000
    store.upsert_sleep_sessions(
        [
            SleepSessionRow("miband11-test", sl_start, sl_wake, sl_start, "2026-12-16", 1, 240, 60, 140, 30, 10, "nas_ble")
        ]
    )
    store.upsert_sleep_stages(
        [
            SleepStageRow("miband11-test", sl_start + 600_000, 1, "light", "nas_ble"),
            SleepStageRow("miband11-test", sl_start + 3600_000, 2, "deep", "nas_ble"),
        ]
    )
    store.upsert_daily_summaries(
        [
            DailySummaryRow("miband11-test", "2026-12-16", base_ms, 500, 62, 74, 58, 110, 98, 96, 99, 38, 30, 55, 1800, 220, 6, None, None, "nas_ble")
        ]
    )

    monkeypatch.setattr(band_bridge, "_get_json", lambda url, timeout=4.0: {})
    monkeypatch.setattr(band_bridge, "_post_json", lambda url, payload, headers=None, timeout=4.0: {})

    # Page 1: limit=3 -> returns 3 minutes + hasMore=True + deterministic recordIds
    p1 = export_health_connect_delta(store, cfg, since_ms=0, limit=3, include_diet=True)
    assert p1["ok"] is True
    assert p1["hasMore"] is True
    assert len(p1["activityMinutes"]) == 3
    assert p1["activityMinutes"][0]["recordId"] == f"miband11:min:{base_ms}"
    assert len(p1["sleepSessions"]) == 1
    assert p1["sleepSessions"][0]["recordId"] == f"miband11:sleep:{sl_start}"
    assert len(p1["sleepSessions"][0]["stages"]) == 2
    assert p1["dailySummaries"][0]["hrResting"] == 62
    assert p1["hydration"]["volumeMl"] == 0

    # Page 2: resume from nextSinceMs -> remaining 2 minutes + hasMore=False
    p2 = export_health_connect_delta(store, cfg, since_ms=p1["nextSinceMs"], limit=10, include_diet=False)
    assert p2["hasMore"] is False
    assert len(p2["activityMinutes"]) == 2
    assert p2["activityMinutes"][0]["tsMs"] == base_ms + 3 * 60_000


def test_mobile_rpk_proxy_and_raw_bin_uplink_and_heartbeat(tmp_path: Path, monkeypatch: Any) -> None:
    from miband_sync import daemon as _daemon, mobile_bridge as _mb

    cfg = _cfg(tmp_path)
    store = HealthRawStore(cfg.raw_db_path)
    monkeypatch.setattr(band_bridge, "_get_json", lambda url, timeout=4.0: {})
    monkeypatch.setattr(band_bridge, "_post_json", lambda url, payload, headers=None, timeout=4.0: {})
    monkeypatch.setattr(_mb, "build_workbench_summary", lambda _c: {"ok": False})
    monkeypatch.setattr(_daemon, "build_workbench_summary", lambda _c: {"ok": False})

    # 1. RPK proxy: log_water + focus_state reuses daemon.handle_rpk_command
    r_wat = proxy_mobile_rpk_command(
        store,
        cfg,
        package_id="com.jason.healthband",
        payload={"cmd": "log_water", "delta": 1},
    )
    assert r_wat["ok"] is True
    assert r_wat["reply"] is not None
    assert r_wat["reply"]["water"]["count"] == 1
    assert r_wat["wireBytes"] <= 1750

    r_foc = proxy_mobile_rpk_command(
        store,
        cfg,
        package_id="com.jason.focus",
        payload={"cmd": "focus_state"},
    )
    assert r_foc["ok"] is True
    assert r_foc["reply"]["kind"] == "focus_state"
    assert r_foc["reply"]["waterCnt"] == 1

    # 2. Raw-bin uplink saves verbatim .bin to raw_bin/ (valid minimal 1-min v4 DailyDetails: bitmap bit 4 = HR)
    ts_sec = int(datetime(2026, 12, 16, 1, 0, 0, tzinfo=timezone.utc).timestamp())
    fid_raw = struct.pack("<IbBB", ts_sec, 32, 4, 0)
    # 7B fileId + 1B pad + 2B bitmap (group 4 HR valid = 0x0800) + 1B hr=78
    sample_bin = fid_raw + b"\x00" + b"\x08\x00" + bytes([78])
    up = ingest_mobile_raw_bins(
        store,
        cfg,
        [{"fileIdB64": base64.b64encode(fid_raw).decode(), "dataB64": base64.b64encode(sample_bin).decode()}],
    )
    assert up["ok"] is True
    assert len(up["savedFiles"]) == 1
    assert (cfg.data_dir / "raw_bin" / up["savedFiles"][0]).is_file()

    # 3. Mobile heartbeat records vivo X Fold5 host state & polls outbox
    hb = record_mobile_heartbeat_and_poll_outbox(
        store,
        cfg,
        {"host": "vivo-X-Fold5", "appVersion": "1.3.0", "connected": True, "battery": 99},
    )
    assert hb["ok"] is True
    assert hb["mobileHost"]["host"] == "vivo-X-Fold5"
    assert hb["mobileHost"]["battery"] == 99
    assert isinstance(hb["commands"], list)


def test_day_activity_timeline_fuses_sleep_outing_pc_and_walk(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    store = HealthRawStore(cfg.raw_db_path)

    # Sleep 01:00 -> 07:00 CST
    sl_s = int(datetime.fromisoformat("2026-12-16T01:00:00+08:00").timestamp() * 1000)
    sl_e = int(datetime.fromisoformat("2026-12-16T07:00:00+08:00").timestamp() * 1000)
    store.upsert_sleep_sessions(
        [SleepSessionRow("miband11-test", sl_s, sl_e, sl_s, "2026-12-16", 1, 360, 80, 210, 60, 10, "nas_ble")]
    )

    # Phone WiFi exit 08:28 -> breakfast place -> WiFi enter 08:52 CST
    out_s = int(datetime.fromisoformat("2026-12-16T08:28:00+08:00").timestamp() * 1000)
    eat_t = int(datetime.fromisoformat("2026-12-16T08:35:00+08:00").timestamp() * 1000)
    out_e = int(datetime.fromisoformat("2026-12-16T08:52:00+08:00").timestamp() * 1000)
    res_ev = append_mobile_timeline_events(
        cfg,
        [
            {"tsMs": out_s, "kind": "wifi_home_exit", "wifiSsid": "HomeWiFi"},
            {"tsMs": out_s + 60_000, "kind": "activity", "activity": "WALKING"},
            {"tsMs": eat_t, "kind": "geofence_enter", "place": "早餐店"},
            {"tsMs": out_e, "kind": "wifi_home_enter", "wifiSsid": "HomeWiFi"},
        ],
    )
    assert res_ev["accepted"] == 4

    # Band steps during outing + standalone afternoon walk (14:10..14:15, 150 steps)
    walk_base = int(datetime.fromisoformat("2026-12-16T14:10:00+08:00").timestamp() * 1000)
    store.upsert_activity_minutes(
        [
            ActivityMinuteRow("miband11-test", out_s + 120_000, "2026-12-16", 65, 96, None, 42, 4500, 8, None, 2, 2, "nas_ble", is_worn=1),
            *[
                ActivityMinuteRow("miband11-test", walk_base + i * 60_000, "2026-12-16", 35, 102, None, 40, 2500, 4, None, 2, 2, "nas_ble", is_worn=1)
                for i in range(5)
            ],
        ]
    )

    # PC active work 09:05 -> 10:05 CST
    pc_base = datetime.fromisoformat("2026-12-16T09:05:00+08:00").timestamp()
    for i in range(0, 61, 5):
        save_pc_presence(cfg.data_dir, {"host": "PC", "active": True, "idleSec": 5, "locked": False, "app": "Code.exe"}, now_ts=pc_base + i * 60)

    tl = build_day_activity_timeline(store, cfg, date_str="2026-12-16")
    assert tl["ok"] is True
    kinds = [s["kind"] for s in tl["segments"]]
    assert "sleep_main" in kinds
    assert "outing" in kinds
    assert "desk_work" in kinds
    assert "walk" in kinds
    outing = next(s for s in tl["segments"] if s["kind"] == "outing")
    assert outing["start"] == "08:28" and outing["end"] == "08:52"
    assert "早餐店" in outing["title"]
    assert outing["steps"] == 65


def test_v6_sleep_hrv_manual_samples_and_schema_v2_alignment(tmp_path: Path, monkeypatch: Any) -> None:
    import zlib
    from zoneinfo import ZoneInfo
    from miband_sync.desk_coach import FocusSessionStore
    from miband_sync.raw_store import MindfulnessSessionRow
    from miband_sync.xiaomi_health import (
        ActivityFileId,
        commit_parsed_files,
        parse_activity_file,
    )

    cfg = _cfg(tmp_path)
    store = HealthRawStore(cfg.raw_db_path)
    tz = ZoneInfo("Asia/Shanghai")

    # 1. Build realistic Mi Band 11 SleepDetails v6 binary with 24B v6 HRV header + inline0 (HR) + inline1 (10-min HRV)
    bed_sec = int(datetime.fromisoformat("2026-12-15T06:30:00+08:00").timestamp())
    wake_sec = int(datetime.fromisoformat("2026-12-15T09:50:00+08:00").timestamp())
    # file_id: ts, tz_qtr=32, version=6, flags=(0<<7)|(0x08<<2)|1 = 0x21
    fid_sl_raw = struct.pack("<IbBB", bed_sec, 32, 6, 0x21)
    v6_hdr = bytes.fromhex("dffff4") + bytes([1]) + struct.pack("<II", bed_sec, wake_sec)
    v6_hdr += bytes([0]) + b"\x00" * 9 + struct.pack("<II", bed_sec, wake_sec)
    # 24B v6 extra header at offset 38..62: avg=55, med=52, p10=37, p90=70, ts50=wake_sec, max=88, min=34
    v6_hdr += struct.pack("<6HI4H", 55, 0, 52, 37, 70, 0, wake_sec, 88, 34, 0, 0)
    assert len(fid_sl_raw) + 1 + len(v6_hdr) == 62
    # inline0 (HR): unit=60, cnt=3, ts0=bed_sec
    inline0 = struct.pack("<HHI", 60, 3, bed_sec) + bytes([60, 58, 62])
    # inline1 (10-min HRV RMSSD in ms): unit=600, cnt=4, ts0=bed_sec+600 -> [88, 0, 52, 34]
    inline1 = struct.pack("<HHI", 600, 4, bed_sec + 600) + struct.pack("<4H", 88, 0, 52, 34)
    # Minimal type-16 summary packet with magic fbfafcff
    pkt16_payload = bytes([0]) + struct.pack(">HHHHH", 200, 10, 110, 20, 70) + bytes([0, 0])
    pkt16 = b"\xfb\xfa\xfc\xff" + bytes([13]) + struct.pack("<q", wake_sec) + bytes([0, 16, 0, len(pkt16_payload)]) + pkt16_payload
    body_sl = fid_sl_raw + b"\x00" + v6_hdr + inline0 + inline1 + pkt16
    raw_sl = body_sl + struct.pack("<I", zlib.crc32(body_sl) & 0xFFFFFFFF)

    pf_sl = parse_activity_file(ActivityFileId.from_bytes(fid_sl_raw), raw_sl, device_id=cfg.device_id, tz=tz)
    assert len(pf_sl.sleep_sessions) == 1
    assert pf_sl.sleep_sessions[0].hrv_avg == 55
    assert pf_sl.sleep_sessions[0].hrv_min == 34
    assert pf_sl.sleep_sessions[0].hrv_max == 88
    assert [h.hrv_ms for h in pf_sl.hrv_samples] == [88, 52, 34]

    # 2. Build ManualSamples (00_06_00_v2) with SpO2=97 (0x12) and HR=74 (0x11)
    man_ts = int(datetime.fromisoformat("2026-12-16T09:10:00+08:00").timestamp())
    fid_man_raw = struct.pack("<IbBB", man_ts, 32, 2, (0x06 << 2))
    body_man = fid_man_raw + b"\x00" + struct.pack("<IBB", man_ts, 0x12, 97) + struct.pack("<IBB", man_ts + 5, 0x11, 74)
    raw_man = body_man + struct.pack("<I", zlib.crc32(body_man) & 0xFFFFFFFF)
    pf_man = parse_activity_file(ActivityFileId.from_bytes(fid_man_raw), raw_man, device_id=cfg.device_id, tz=tz)
    assert len(pf_man.manual_samples) == 2

    counts = commit_parsed_files(store, [pf_sl, pf_man], source="nas_ble")
    assert counts["hrv_samples"] == 3
    assert counts["manual_samples"] == 2

    # 3. Populate 15-min bucket split test: 5 minutes inside 09:00..09:04, then query since 09:02
    b0_ms = int(datetime.fromisoformat("2026-12-16T09:00:00+08:00").timestamp() * 1000)
    store.upsert_activity_minutes(
        [
            ActivityMinuteRow(cfg.device_id, b0_ms + i * 60_000, "2026-12-16", 100, 70 + i, None, 35, 7000, 4, None, 2, 2, "nas_ble", is_worn=1)
            for i in range(5)
        ]
    )
    # Daily summary reports 680 steps vs 500 minute steps -> reconcile delta = 180
    store.upsert_daily_summaries(
        [DailySummaryRow(cfg.device_id, "2026-12-16", b0_ms + 300_000, 680, 61, 72, 58, 95, 98, 96, 99, 36, 28, 48, 1850, 210, 4, None, None, "nas_ble")]
    )
    # Record 1 kettlebell workout + 1 official breathing mindfulness session + 2 water drinks (then 1 undo)
    FocusSessionStore(cfg.data_dir).record_kettlebell_done(
        reps=40, weight_kg=16, duration_sec=120, now_ts=b0_ms / 1000.0 + 600, local_day="2026-12-16"
    )
    store.upsert_mindfulness_sessions(
        [MindfulnessSessionRow(cfg.device_id, b0_ms + 1200_000, b0_ms + 1320_000, 120, "band_breathing", "breathing", 74, 65)]
    )
    band_bridge.record_water_drink(cfg.data_dir, "sleep:1", delta=1, tz=tz)
    band_bridge.record_water_drink(cfg.data_dir, "sleep:1", delta=1, tz=tz)
    band_bridge.record_water_drink(cfg.data_dir, "sleep:1", delta=-1, tz=tz)

    # Mock Nutrition-Tracker-MCP snapshot + household
    def _fake_get(url: str, timeout: float = 4.0) -> Any:
        if url.endswith("/api/snapshot"):
            return {
                "date": "2026-12-16",
                "profile": {"height_cm": 168, "bmr": 1644, "weight_kg": 73.85, "ewma_weight_kg": 73.85, "updated_at": "2026-12-15T08:00:00Z"},
                "today": {"intake_kcal": 480, "scale_weight_kg": 73.6, "weight_measured_at": "2026-12-16T01:00:00Z"},
                "meals": [
                    {"id": "m_001", "date": "2026-12-16", "slot": "早餐", "name": "牛肉面", "weight_g": 350, "p": 24, "c": 68, "f": 12, "created_at": "2026-12-16T00:42:00Z", "kcal": None}
                ],
                "history": [],
            }
        if url.endswith("/api/household"):
            return {"members": [{"memberId": "jason", "latest": {"weightTrendKg": 73.85}}]}
        return {}

    monkeypatch.setattr(band_bridge, "_get_json", _fake_get)
    monkeypatch.setattr(band_bridge, "_post_json", lambda url, payload, headers=None, timeout=4.0: {})

    # Query starting mid-bucket (since 09:02) -> activityMinutes returns 09:03,09:04,
    # BUT heartRateBuckets returns ALL 5 samples (09:00..09:04) so nothing is truncated!
    exp = export_health_connect_delta(
        store,
        replace(cfg, nutrition_webhook_url="http://127.0.0.1:3456/api/health-webhook"),
        since_ms=b0_ms + 2 * 60_000,
        sleep_since_ms=0,
        hrv_since_ms=0,
        limit=10,
        include_diet=True,
    )
    assert exp["schemaVersion"] == 2
    assert len(exp["activityMinutes"]) == 2
    assert len(exp["heartRateBuckets"]) == 1
    assert len(exp["heartRateBuckets"][0]["samples"]) == 5
    assert [h["hrvMs"] for h in exp["hrvSamples"]] == [88, 52, 34]
    assert exp["sleepSessions"][0]["hrvAvg"] == 55
    assert exp["dailySummaries"][0]["bandSteps"] == 680
    assert exp["dailySummaries"][0]["minuteStepsSum"] == 500
    assert exp["dailySummaries"][0]["stepsReconcileDelta"] == 180
    assert any(m["kind"] == "spo2" and m["value"] == 97 for m in exp["manualSamples"])
    assert len(exp["hydrationDaily"]) == 1 and exp["hydrationDaily"][0]["volumeMl"] == 250
    assert len(exp["nutritionMeals"]) == 1
    assert exp["nutritionMeals"][0]["recordId"] == "miband11:meal:m_001"
    assert exp["nutritionMeals"][0]["proteinG"] == 24.0
    assert exp["bodyProfile"]["heightCm"] == 168.0
    assert exp["bodyProfile"]["bmr"] == 1644
    assert exp["bodyProfile"]["weightKg"] == 73.6
    assert len(exp["workouts"]) == 1 and exp["workouts"][0]["exerciseType"] == "strength_training"
    assert len(exp["mindfulnessSessions"]) == 1 and exp["mindfulnessSessions"][0]["sessionType"] == "breathing"
