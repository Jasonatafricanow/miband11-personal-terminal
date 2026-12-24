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
        nutrition_member_id="owner",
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
    from miband_sync import daemon as _daemon
    from miband_sync import mobile_bridge as _mb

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
            return {"members": [{"memberId": "owner", "latest": {"weightTrendKg": 73.85}}]}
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


def test_mobile_ota_outbox_version_gate_artifact_and_results(tmp_path):
    from miband_sync.mobile_bridge import (
        MOBILE_OUTBOX_FILE,
        pop_mobile_outbox_commands,
        read_mobile_artifact_json,
        record_mobile_command_result,
    )

    cfg = _cfg(tmp_path)
    (cfg.data_dir / "rpk").mkdir(parents=True, exist_ok=True)
    rpk_bytes = b"PK\x03\x04fake-rpk-payload"
    (cfg.data_dir / "rpk" / "com.jason.focus.debug.0.2.10.rpk").write_bytes(rpk_bytes)

    # Artifact endpoint: valid + path traversal rejection
    art = read_mobile_artifact_json(cfg, "com.jason.focus.debug.0.2.10.rpk")
    assert art["ok"] is True and art["size"] == len(rpk_bytes)
    assert base64.b64decode(art["dataB64"]) == rpk_bytes
    assert read_mobile_artifact_json(cfg, "../authkey.txt")["ok"] is False
    assert read_mobile_artifact_json(cfg, "authkey.txt")["ok"] is False

    # Outbox version gating: v1.4.3 must NOT pop OTA commands; v1.4.4 pops them atomically
    (cfg.data_dir / MOBILE_OUTBOX_FILE).write_text(
        json.dumps(
            {
                "commands": [
                    {
                        "type": "install_rpk",
                        "id": "job-focus-0210",
                        "packageId": "com.jason.focus",
                        "versionCode": 12,
                        "filename": "com.jason.focus.debug.0.2.10.rpk",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    assert pop_mobile_outbox_commands(cfg.data_dir, app_version="1.4.3") == []
    popped = pop_mobile_outbox_commands(cfg.data_dir, app_version="1.4.4")
    assert len(popped) == 1 and popped[0]["id"] == "job-focus-0210"
    assert pop_mobile_outbox_commands(cfg.data_dir, app_version="1.4.4") == []

    # Result recording
    r = record_mobile_command_result(cfg, {"id": "job-focus-0210", "type": "install_rpk", "ok": True, "detail": "done"})
    assert r["ok"] is True and r["count"] == 1


def test_day_activity_timeline_7source_fusion_and_non_overlapping_desk_work(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import zlib

    from miband_sync.desk_coach import FocusSessionStore
    from miband_sync.raw_store import MindfulnessSessionRow

    cfg = replace(_cfg(tmp_path), nutrition_webhook_url="http://127.0.0.1:3456/api/health-webhook")
    store = HealthRawStore(cfg.raw_db_path)

    def _ms(iso: str) -> int:
        return int(datetime.fromisoformat(iso).timestamp() * 1000)

    # 1. Sleep with HRV (11:30 -> 17:00)
    sl_s, sl_e = _ms("2026-12-16T11:30:00+08:00"), _ms("2026-12-16T17:00:00+08:00")
    store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                cfg.device_id,
                sl_s,
                sl_e,
                sl_s,
                "2026-12-16",
                1,
                330,
                70,
                200,
                50,
                10,
                "mobile_spp",
                hrv_avg=54,
                hrv_min=30,
                hrv_max=92,
            )
        ]
    )

    # 2. High HR Alert binary (`00_09_00_v2.bin`) at 06:40..06:50 (>120 bpm, peak 150)
    hr_s_sec = _ms("2026-12-16T06:40:00+08:00") // 1000
    hr_e_sec = _ms("2026-12-16T06:50:00+08:00") // 1000
    fid_hr = struct.pack("<IbBB", hr_s_sec, 32, 2, (0x09 << 2))
    samples = struct.pack("<IB", hr_s_sec, 128) + struct.pack("<IB", hr_s_sec + 300, 150) + struct.pack("<IB", hr_e_sec, 132)
    body_hr = fid_hr + b"\x00" + struct.pack("<IIBBH", hr_s_sec, hr_e_sec, 1, 120, 3) + samples
    raw_hr = body_hr + struct.pack("<I", zlib.crc32(body_hr) & 0xFFFFFFFF)
    raw_dir = cfg.data_dir / "raw_bin"
    raw_dir.mkdir(parents=True, exist_ok=True)
    (raw_dir / "20261215T160001_00_09_00_v2.bin").write_bytes(raw_hr)

    # 3. Native Breathing mindfulness at 11:21..11:24 (106 -> 76 bpm)
    br_s, br_e = _ms("2026-12-16T11:21:00+08:00"), _ms("2026-12-16T11:23:36+08:00")
    store.upsert_mindfulness_sessions(
        [MindfulnessSessionRow(cfg.device_id, br_s, br_e, 156, "band_breathing", "breathing", 106, 76)]
    )

    # 4. Kettlebell workout at 18:00..18:03
    kb_end_sec = _ms("2026-12-16T18:03:00+08:00") / 1000.0
    FocusSessionStore(cfg.data_dir).record_kettlebell_done(
        reps=40, weight_kg=16, duration_sec=180, now_ts=kb_end_sec, local_day="2026-12-16"
    )

    # 5. Phone Wi-Fi Outing 08:25 -> 09:15 (should fuse 08:42 + 08:52 breakfast, NOT 03:50 snack!)
    append_mobile_timeline_events(
        cfg,
        [
            {"tsMs": _ms("2026-12-16T08:25:00+08:00"), "kind": "wifi_home_exit"},
            {"tsMs": _ms("2026-12-16T09:15:00+08:00"), "kind": "wifi_home_enter"},
        ],
    )

    # 6. Nutrition meals: 03:50 late-night snack (biological date 12-15!) + 08:42 & 08:52 breakfast
    monkeypatch.setattr(
        "miband_sync.mobile_bridge.fetch_health_connect_nutrition_bundle",
        lambda _c, days=3: {
            "meals": [
                {
                    "mealId": "m_snack",
                    "date": "2026-12-15",
                    "slot": "加餐",
                    "name": "清汤瘦肉丸",
                    "kcal": 312,
                    "createdAtMs": _ms("2026-12-16T03:50:00+08:00"),
                },
                {
                    "mealId": "m_bf1",
                    "date": "2026-12-16",
                    "slot": "早餐",
                    "name": "红汤肉丝青菜面",
                    "kcal": 475,
                    "createdAtMs": _ms("2026-12-16T08:42:00+08:00"),
                },
                {
                    "mealId": "m_bf2",
                    "date": "2026-12-16",
                    "slot": "早餐",
                    "name": "煎饺",
                    "kcal": 276,
                    "createdAtMs": _ms("2026-12-16T08:52:00+08:00"),
                },
            ],
            "bodyProfile": None,
        },
    )

    # 7. PC active continuously from 03:00 to 07:30 (must split cleanly around 03:50 meal and 06:40 HR alert!)
    pc_t0 = datetime.fromisoformat("2026-12-16T03:00:00+08:00").timestamp()
    for m in range(0, 271, 4):
        save_pc_presence(cfg.data_dir, {"host": "PC", "active": True, "idleSec": 10, "locked": False}, now_ts=pc_t0 + m * 60)

    tl = build_day_activity_timeline(store, cfg, date_str="2026-12-16")
    assert tl["ok"] is True
    segs = tl["segments"]
    def by_kind(k: str) -> list[dict]:
        return [s for s in segs if s["kind"] == k]

    # Sleep includes HRV
    assert len(by_kind("sleep_main")) == 1
    assert "HRV 54ms" in by_kind("sleep_main")[0]["title"]

    # Outing absorbed 08:42+08:52 breakfast (751 kcal); only 03:50 snack remains standalone meal!
    outings = by_kind("outing")
    assert len(outings) == 1
    assert "红汤肉丝青菜面+煎饺" in outings[0]["title"]
    assert outings[0]["kcal"] == 751
    meals = by_kind("meal")
    assert len(meals) == 1
    assert "清汤瘦肉丸" in meals[0]["title"] and meals[0]["kcal"] == 312

    # Breathing, HR Alert, Workout all present
    assert len(by_kind("breathing")) == 1 and "106→76" in by_kind("breathing")[0]["title"]
    assert len(by_kind("hr_alert")) == 1 and by_kind("hr_alert")[0]["maxHr"] == 150
    assert len(by_kind("workout")) == 1 and "壶铃" in by_kind("workout")[0]["title"]

    # Desk work must NEVER overlap meal or hr_alert (split into 3 disjoint blocks: 03:00-03:50, 04:02-06:40, 06:50-07:30)
    desks = by_kind("desk_work")
    assert len(desks) == 3
    non_desk = [s for s in segs if s["kind"] != "desk_work"]
    for d in desks:
        for o in non_desk:
            assert d["endTsMs"] <= o["startTsMs"] or d["startTsMs"] >= o["endTsMs"]

    # Summary matches
    sm = tl["summary"]
    assert sm["mealCount"] == 2
    assert sm["intakeKcal"] == 1063
    assert sm["hrAlertCount"] == 1
    assert sm["sleepMin"] == 330
    assert sm["outingMin"] == 50
    assert sm["deskWorkMin"] > 200


def test_day_timeline_car_bt_driving_splits_outing_and_returns_live(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    store = HealthRawStore(cfg.raw_db_path)

    def _ms(iso: str) -> int:
        return int(datetime.fromisoformat(iso).timestamp() * 1000)

    append_mobile_timeline_events(
        cfg,
        [
            {"tsMs": _ms("2026-12-16T08:15:00+08:00"), "kind": "wifi_home_exit"},
            {"tsMs": _ms("2026-12-16T08:16:00+08:00"), "kind": "car_bt_connect", "place": "我的车"},
            {"tsMs": _ms("2026-12-16T08:34:00+08:00"), "kind": "car_bt_disconnect", "place": "我的车"},
            {"tsMs": _ms("2026-12-16T09:10:00+08:00"), "kind": "car_bt_connect", "place": "我的车"},
            {"tsMs": _ms("2026-12-16T09:26:00+08:00"), "kind": "car_bt_disconnect", "place": "我的车"},
            {"tsMs": _ms("2026-12-16T09:27:00+08:00"), "kind": "wifi_home_enter"},
        ],
    )
    store.upsert_activity_minutes(
        [
            ActivityMinuteRow(cfg.device_id, _ms("2026-12-16T09:30:00+08:00"), "2026-12-16", 12, 78, 98, 35, 900, 1, None, 1, 1, "mobile_spp", is_worn=1)
        ]
    )
    tl = build_day_activity_timeline(store, cfg, date_str="2026-12-16")
    drives = [s for s in tl["segments"] if s["kind"] == "driving"]
    outings = [s for s in tl["segments"] if s["kind"] == "outing"]
    assert len(drives) == 2
    assert len(outings) == 1
    assert outings[0]["start"] == "08:34" and outings[0]["end"] == "09:10"
    assert tl["summary"]["drivingMin"] == 34
    assert tl["live"]["hr"] == 78 and tl["live"]["spo2"] == 98


def test_main_sleep_cycle_water_rollover_preserves_daily_hc_and_resets_live(tmp_path: Path) -> None:
    from zoneinfo import ZoneInfo

    from miband_sync.band_bridge import load_water_daily_summary, sync_water_state_cycle
    from miband_sync.desk_coach import _load_water_state

    tz = ZoneInfo("Asia/Shanghai")
    today_str = datetime.now(tz).strftime("%Y-%m-%d")
    # Simulate stale pre-sleep water_state.json (7 cups from old cycle, before water_events.jsonl existed)
    (tmp_path / "water_state.json").write_text(
        json.dumps(
            {
                "cycleKey": "sleep:1797217200",
                "count": 7,
                "target": 8,
                "remaining": 1,
                "updatedAt": f"{today_str}T02:52:01Z",
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "sleep_cycle_state.json").write_text(
        json.dumps({"key": "sleep:1797412080", "resetCalendarDate": today_str}),
        encoding="utf-8",
    )

    # Even BEFORE sync_water_state_cycle runs, DeskCoach must not read stale cycle water
    dc_wat = _load_water_state(tmp_path)
    assert dc_wat["count"] == 0 and dc_wat["remaining"] == 8

    # Roll water_state.json to new main-sleep cycle -> live resets to 0/8 while daily HC keeps 7 cups!
    rolled = sync_water_state_cycle(tmp_path, "sleep:1797412080", tz=tz)
    assert rolled["count"] == 0 and rolled["remaining"] == 8
    on_disk = json.loads((tmp_path / "water_state.json").read_text(encoding="utf-8"))
    assert on_disk["cycleKey"] == "sleep:1797412080" and on_disk["count"] == 0

    daily = load_water_daily_summary(tmp_path, tz=tz, days=7)
    assert any(d["dayDate"] == today_str and d["count"] == 7 and d["volumeMl"] == 1750 for d in daily)


def test_mobile_heartbeat_launch_rpk_autoclose_and_stuck_spo2_guard(tmp_path: Path, monkeypatch: Any) -> None:
    import time as _time

    from miband_sync import daemon as _daemon
    from miband_sync import mobile_bridge as _mb
    from miband_sync.daemon import AutoPushCoordinator, AutoPushStateStore, SmartSpo2Scheduler

    cfg = _cfg(tmp_path)
    store = HealthRawStore(cfg.raw_db_path)
    monkeypatch.setattr(band_bridge, "_get_json", lambda url, timeout=4.0: {})
    monkeypatch.setattr(band_bridge, "_post_json", lambda url, payload, headers=None, timeout=4.0: {})
    monkeypatch.setattr(_mb, "build_workbench_summary", lambda _c: {"ok": False})
    monkeypatch.setattr(_daemon, "build_workbench_summary", lambda _c: {"ok": False})

    now_ms = int(_time.time() * 1000)
    # Seed awake sedentary band minutes + 2 recent SpO2 ticks (proving band is stuck in 10-min mode=2!)
    rows = []
    for i in range(20):
        ts_m = now_ms - (20 - i) * 60_000
        sp = 96 if i in (8, 18) else None
        rows.append(
            ActivityMinuteRow(
                cfg.device_id, ts_m, datetime.now(cfg.tzinfo).strftime("%Y-%m-%d"),
                0, 82, sp, 35, 0, 1, None, 1, 1, "mobile_spp", is_worn=1,
            )
        )
    store.upsert_activity_minutes(rows)

    # Mark SpO2 window closed 15 min ago in auto_push_state.json
    st = AutoPushStateStore(cfg.data_dir / "auto_push_state.json")
    coord = AutoPushCoordinator(st)
    sched = SmartSpo2Scheduler(coord)
    sched.mark_closed(now_wall=_time.time() - 900.0)

    hb1 = record_mobile_heartbeat_and_poll_outbox(
        store, cfg, {"host": "V2436A", "appVersion": "1.4.6", "connected": True, "battery": 88}
    )
    cmds1 = hb1["commands"]
    # 1. Self-healing stuck SpO2 guard forces mode=0
    assert any(c.get("type") == "set_spo2_mode" and c.get("mode") == 0 and c.get("reason") == "stuck_all_day_guard" for c in cmds1)
    # 2. Watchface refresh uses `launch_rpk` (NOT broken `push_rpk`) and arms mobile autoClose
    assert any(c.get("type") == "launch_rpk" and c.get("packageId") == "com.jason.healthband" for c in cmds1)
    assert not any(c.get("type") == "push_rpk" for c in cmds1)

    # 3. Immediate second heartbeat within 5-min cooldown must NOT spam launch_rpk or stuck_all_day_guard
    hb2 = record_mobile_heartbeat_and_poll_outbox(
        store, cfg, {"host": "V2436A", "appVersion": "1.4.6", "connected": True, "battery": 88}
    )
    assert not any(c.get("type") == "launch_rpk" for c in hb2["commands"])
    assert not any(c.get("reason") == "stuck_all_day_guard" for c in hb2["commands"])

    # 4. When QuickApp wakes and sends get_summary, proxy replies with autoClose=True and marks synced!
    rep = proxy_mobile_rpk_command(store, cfg, package_id="com.jason.healthband", payload={"cmd": "get_summary"})
    assert rep["ok"] is True
    assert rep["reply"]["autoClose"] is True
    # One-shot consumed: a manual get_summary right after must NOT autoClose!
    rep2 = proxy_mobile_rpk_command(store, cfg, package_id="com.jason.healthband", payload={"cmd": "get_summary"})
    assert rep2["reply"].get("autoClose") is not True


def test_desk_coach_blocks_offline_sleep_and_away_and_caps_focus_launch(tmp_path: Path) -> None:
    from miband_sync.desk_coach import DeskCoach

    coach = DeskCoach(tmp_path, sedentary_min=55, cooldown_min=45)
    t0 = 1_797_400_000.0

    # 1. PC offline (None) + afternoon light sleep (HR=72, slp_k=0.09, mot=0.14) -> MUST block!
    a_slp = coach.evaluate(
        {
            "state": "AWAKE_SEDENTARY",
            "sedentary_minutes": 90,
            "steps": 0,
            "kcal": 2,
            "hr_mean": 72.0,
            "rhr_ref": 66,
            "sleep_hr_cap": 73,
            "sleep_kind_ratio": 0.09,
            "motion_ratio": 0.14,
        },
        now_ts=t0,
        pc_presence=None,
        local_day="2026-12-16",
    )
    assert a_slp is None

    # 2. Away from home -> MUST block!
    a_away = coach.evaluate(
        {
            "state": "AWAKE_SEDENTARY",
            "sedentary_minutes": 90,
            "steps": 0,
            "kcal": 8,
            "hr_mean": 88.0,
            "rhr_ref": 66,
            "sleep_kind_ratio": 0.0,
            "motion_ratio": 0.25,
        },
        now_ts=t0 + 1800,
        pc_presence=None,
        away_from_home=True,
        local_day="2026-12-16",
    )
    assert a_away is None

    # 3. PC actively working: 3 consecutive unacknowledged alerts -> 3rd sets launch_focus=False!
    pc_active = {"ts": t0 + 3600, "active": True, "idleSec": 10, "locked": False}
    awake_band = {
        "state": "AWAKE_SEDENTARY",
        "sedentary_minutes": 65,
        "steps": 0,
        "kcal": 10,
        "hr_mean": 85.0,
        "rhr_ref": 66,
        "sleep_kind_ratio": 0.0,
        "motion_ratio": 0.25,
    }
    a1 = coach.evaluate(awake_band, now_ts=t0 + 7200, pc_presence=pc_active, local_day="2026-12-16")
    assert a1 is not None and a1.launch_focus is True
    a2 = coach.evaluate(awake_band, now_ts=t0 + 7200 + 3000, pc_presence=pc_active, local_day="2026-12-16")
    assert a2 is not None and a2.launch_focus is True
    a3 = coach.evaluate(awake_band, now_ts=t0 + 7200 + 3000 + 4500, pc_presence=pc_active, local_day="2026-12-16")
    assert a3 is not None and a3.launch_focus is False


def test_v6_sleep_hdr_len_17_and_v4_is_worn_biometric_reconcile() -> None:
    import zlib
    from zoneinfo import ZoneInfo

    from miband_sync.xiaomi_health import ActivityFileId, parse_activity_file

    tz = ZoneInfo("Asia/Shanghai")

    # 1. Mi Band 11 v6 SleepDetails with real hdr_len=17 (must decode stages & deep/light/rem!)
    bed_sec = int(datetime.fromisoformat("2026-12-16T11:30:00+08:00").timestamp())
    wake_sec = int(datetime.fromisoformat("2026-12-16T16:26:00+08:00").timestamp())
    fid_sl = struct.pack("<IbBB", bed_sec, 32, 6, 0x21)
    v6_hdr = bytes.fromhex("dffff4") + bytes([1]) + struct.pack("<II", bed_sec, wake_sec)
    v6_hdr += bytes([0]) + b"\x00" * 9 + struct.pack("<II", bed_sec, wake_sec)
    v6_hdr += struct.pack("<6HI4H", 55, 0, 55, 21, 81, 0, wake_sec, 81, 21, 0, 0)
    pkt16_payload = bytes.fromhex("1600b700710094002000031600")
    pkt16 = b"\xfb\xfa\xfc\xff" + bytes([17]) + struct.pack("<q", bed_sec) + bytes([0, 16, 0, 13]) + pkt16_payload
    body_sl = fid_sl + b"\x00" + v6_hdr + pkt16
    raw_sl = body_sl + struct.pack("<I", zlib.crc32(body_sl) & 0xFFFFFFFF)
    pf_sl = parse_activity_file(ActivityFileId.from_bytes(fid_sl), raw_sl, device_id="miband11-test", tz=tz)
    assert len(pf_sl.sleep_sessions) == 1
    assert pf_sl.sleep_sessions[0].total_min == 183
    assert pf_sl.sleep_sessions[0].light_min == 148
    assert pf_sl.sleep_sessions[0].rem_min == 32
    assert pf_sl.sleep_sessions[0].deep_min == 3

    # 2. Mi Band 11 v4 DailyDetails where g6_low10 == 0 after BT switchover, yet HR=84 & SpO2=96 -> is_worn=1!
    t0 = int(datetime.fromisoformat("2026-12-16T20:50:00+08:00").timestamp())
    fid_v4 = struct.pack("<IbBB", t0, 32, 4, 0x00)
    # Real 16B record from 20:50 (g6=0x0400 -> ri=1, low10=0; hr=0x4a=74; spo2=0x5f=95)
    rec_worn = bytes.fromhex("0000010000004a0000045f0000000000")
    # Truly off-wrist record (g6=0, hr=0, spo2=0, stress=0, steps=0)
    rec_off = bytes.fromhex("000000e0000000000000000000000000")
    body_v4 = fid_v4 + b"\x00" + bytes.fromhex("fffff8cfffff") + rec_worn + rec_off
    raw_v4 = body_v4 + struct.pack("<I", zlib.crc32(body_v4) & 0xFFFFFFFF)
    pf_v4 = parse_activity_file(ActivityFileId.from_bytes(fid_v4), raw_v4, device_id="miband11-test", tz=tz)
    assert len(pf_v4.activity_minutes) == 2
    assert pf_v4.activity_minutes[0].heart_rate == 74
    assert pf_v4.activity_minutes[0].spo2 == 95
    assert pf_v4.activity_minutes[0].is_worn == 1
    assert pf_v4.activity_minutes[1].heart_rate is None
    assert pf_v4.activity_minutes[1].is_worn == 0


def test_mobile_timeline_dedupe_and_workout_subsumed_outing_fusion(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from miband_sync.raw_store import SportWorkoutRow

    cfg = _cfg(tmp_path)
    store = HealthRawStore(cfg.raw_db_path)

    t_exit = int(datetime.fromisoformat("2026-12-17T08:01:36+08:00").timestamp() * 1000)
    t_enter = int(datetime.fromisoformat("2026-12-17T08:26:07+08:00").timestamp() * 1000)
    t_meal = int(datetime.fromisoformat("2026-12-17T08:12:00+08:00").timestamp() * 1000)
    w_start = int(datetime.fromisoformat("2026-12-17T08:01:27+08:00").timestamp() * 1000)
    w_end = int(datetime.fromisoformat("2026-12-17T08:28:03+08:00").timestamp() * 1000)

    # 1. Duplicate wifi_home_exit/enter retries must be deduplicated cleanly
    r1 = append_mobile_timeline_events(
        cfg,
        [
            {"tsMs": t_exit, "kind": "wifi_home_exit", "label": "离开家"},
            {"tsMs": t_exit, "kind": "wifi_home_exit", "label": "离开家"},
        ],
    )
    assert r1["accepted"] == 1 and r1["deduped"] == 1
    r2 = append_mobile_timeline_events(
        cfg,
        [
            {"tsMs": t_exit, "kind": "wifi_home_exit", "label": "离开家"},
            {"tsMs": t_enter, "kind": "wifi_home_enter", "label": "回到家"},
        ],
    )
    assert r2["accepted"] == 1 and r2["deduped"] == 1
    lines = (cfg.data_dir / "mobile_timeline.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2

    # 2. Native outdoor walk covers the entire 08:01..08:26 outing + breakfast meal ->
    #    no stacked duplicate `outing` row, meal fused into `workout`, outingMin == 0.
    store.upsert_sport_workouts(
        [
            SportWorkoutRow(
                device_id=cfg.device_id,
                start_ts_ms=w_start,
                end_ts_ms=w_end,
                duration_sec=1596,
                file_subtype=0x16,
                xiaomi_type=2,
                exercise_type="walking",
                title="户外健走",
                calories=92,
                distance_m=798,
                steps=1535,
                hr_avg=118,
                hr_min=94,
                hr_max=149,
                pace_avg_sec_km=2000,
                speed_max_kmh=6.1,
                has_gps=1,
                gpx_path=None,
                source="mobile_spp",
            )
        ]
    )
    monkeypatch.setattr(
        "miband_sync.mobile_bridge.fetch_health_connect_nutrition_bundle",
        lambda _cfg, days=3: {
            "meals": [
                {
                    "mealId": "101",
                    "createdAtMs": t_meal,
                    "slot": "早餐",
                    "name": "杂粮煎饼",
                    "kcal": 440,
                }
            ]
        },
    )
    tl = build_day_activity_timeline(store, cfg, date_str="2026-12-17")
    workouts = [s for s in tl["segments"] if s["kind"] == "workout"]
    outings = [s for s in tl["segments"] if s["kind"] == "outing"]
    meals = [s for s in tl["segments"] if s["kind"] == "meal"]
    assert len(workouts) == 1
    assert len(outings) == 0
    assert len(meals) == 0
    assert "户外健走" in workouts[0]["title"]
    assert "早餐" in workouts[0]["title"] and "440 kcal" in workouts[0]["title"]
    assert workouts[0]["kcal"] == 440
    assert tl["summary"]["outingMin"] == 0


def test_battery_history_logs_changes_hourly_anchors_and_notif_deltas(tmp_path: Path, monkeypatch) -> None:
    from miband_sync.mobile_bridge import (
        BATTERY_HISTORY_FILE,
        record_mobile_heartbeat_and_poll_outbox,
        summarize_battery_history,
    )

    cfg = Config.from_env(tmp_path)
    store = HealthRawStore(tmp_path / "health_raw.db")
    monkeypatch.setattr("miband_sync.mobile_bridge.build_workbench_summary", lambda _c: {"ok": False})

    t0 = 1_797_500_000.0
    # 1. Initial point at 96%
    record_mobile_heartbeat_and_poll_outbox(
        store,
        cfg,
        {"host": "Phone", "appVersion": "1.4.14", "connected": True, "battery": 96, "notifCount": 10, "notifSuppressed": 5},
        now_ts=t0,
    )
    # 2. Same battery 3m later -> NOT appended (zero log bloat)
    record_mobile_heartbeat_and_poll_outbox(
        store,
        cfg,
        {"host": "Phone", "appVersion": "1.4.14", "connected": True, "battery": 96, "notifCount": 12, "notifSuppressed": 14},
        now_ts=t0 + 180.0,
    )
    # 3. Hourly anchor at +3600s with same 96% -> appended with notifDelta=+5, suppressedDelta=+20
    record_mobile_heartbeat_and_poll_outbox(
        store,
        cfg,
        {"host": "Phone", "appVersion": "1.4.14", "connected": True, "battery": 96, "notifCount": 15, "notifSuppressed": 25},
        now_ts=t0 + 3600.0,
    )
    # 4. Battery drops to 95% at +7200s (after phone service restarted & counter reset to 3)
    record_mobile_heartbeat_and_poll_outbox(
        store,
        cfg,
        {"host": "Phone", "appVersion": "1.4.14", "connected": True, "battery": 95, "notifCount": 3, "notifSuppressed": 9},
        now_ts=t0 + 7200.0,
    )

    lines = (tmp_path / BATTERY_HISTORY_FILE).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    recs = [json.loads(ln) for ln in lines]
    assert [r["reason"] for r in recs] == ["initial", "hourly", "battery_change"]
    assert recs[1]["notifDelta"] == 5 and recs[1]["suppressedDelta"] == 20
    # Counter reset (15 -> 3) cleanly counts +3 instead of negative delta
    assert recs[2]["notifDelta"] == 3 and recs[2]["suppressedDelta"] == 9

    summary = summarize_battery_history(tmp_path, lookback_hours=24.0, now_ts=t0 + 7260.0)
    assert summary["points"] == 3
    assert summary["startBattery"] == 96 and summary["latestBattery"] == 95
    assert summary["dropPct"] == 1
    assert summary["elapsedHours"] == 2.0
    assert summary["drainRatePctPerHr"] == 0.5
    assert summary["notifForwarded"] == 8
    assert summary["notifSuppressed"] == 29


def test_timeline_bed_rest_adaptive_hr_and_phone_screen_split(tmp_path: Path, monkeypatch) -> None:
    from miband_sync.desk_coach import PC_PRESENCE_HISTORY_FILE
    from miband_sync.mobile_bridge import append_mobile_timeline_events, build_day_activity_timeline
    from miband_sync.raw_store import ActivityMinuteRow, SleepSessionRow

    cfg = Config.from_env(tmp_path)
    store = HealthRawStore(tmp_path / "health_raw.db")
    monkeypatch.setattr(
        "miband_sync.mobile_bridge.fetch_health_connect_nutrition_bundle",
        lambda _c, days=3: {"meals": []},
    )

    day = "2026-12-17"
    t0 = int(datetime.fromisoformat(f"{day}T00:00:00+08:00").timestamp() * 1000)
    rows: list[ActivityMinuteRow] = []

    def _act(m: int, *, hr: int, steps: int = 0, stress: int = 20, raw_intensity: int = 0, raw_kind: int = 1) -> ActivityMinuteRow:
        return ActivityMinuteRow(
            device_id=cfg.device_id,
            ts_ms=t0 + m * 60_000,
            local_date=day,
            steps=steps,
            heart_rate=hr,
            spo2=None,
            stress=stress,
            distance_cm=0,
            active_calories=0,
            energy=0,
            raw_intensity=raw_intensity,
            raw_kind=raw_kind,
            source="mobile_spp",
            is_worn=1,
        )

    # 02:00..05:00 sleep (HR 64, steps 0, int 0, kind 7)
    for m in range(120, 300):
        rows.append(_act(m, hr=64, stress=18, raw_intensity=0, raw_kind=7))
    store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id=cfg.device_id,
                start_ts_ms=t0 + 120 * 60_000,
                wakeup_ts_ms=t0 + 300 * 60_000,
                into_bed_ts_ms=t0 + 120 * 60_000,
                wake_date=day,
                total_min=180,
                deep_min=45,
                light_min=100,
                rem_min=35,
                awake_min=0,
                is_awake=0,
                source="mobile_spp",
            )
        ]
    )

    # 09:00..11:00 PC desk work (HR 90, steps 0)
    pc_lines = []
    for m in range(540, 660):
        rows.append(_act(m, hr=90, stress=36, raw_intensity=1 if m % 4 == 0 else 0, raw_kind=1))
        pc_lines.append(json.dumps({"ts": (t0 + m * 60_000) / 1000.0, "active": True, "locked": False, "idleSec": 10}))
    (tmp_path / PC_PRESENCE_HISTORY_FILE).write_text("\n".join(pc_lines) + "\n", encoding="utf-8")

    # 12:00..13:00 bed rest: first 30m scrolling phone (HR 74, int=1 every 4m), next 30m quiet eyes-closed (HR 67, int=0)
    for m in range(720, 750):
        rows.append(_act(m, hr=74, stress=22, raw_intensity=1 if m % 4 == 0 else 0, raw_kind=1))
    for m in range(750, 780):
        rows.append(_act(m, hr=67, stress=19, raw_intensity=0, raw_kind=1))

    # 15:00..15:30 upright sitting away from PC with desk-level HR 89 -> must NOT be mislabeled bed_rest!
    for m in range(900, 930):
        rows.append(_act(m, hr=89, stress=34, raw_intensity=1 if m % 3 == 0 else 0, raw_kind=1))

    store.upsert_activity_minutes(rows)

    # Case 1: Without phone screen telemetry -> detects single 60m bed_rest, excludes 15:00 HR=89 sitting
    tl1 = build_day_activity_timeline(store, cfg, date_str=day)
    beds1 = [s for s in tl1["segments"] if s["kind"] == "bed_rest"]
    assert len(beds1) == 1
    assert beds1[0]["start"] == "12:00" and beds1[0]["end"] == "13:00"
    assert tl1["summary"]["bedRestMin"] == 60

    # Case 2: With phone screen_on 12:00..12:30 -> splits cleanly into `卧床刷手机` + `闭目静休`!
    append_mobile_timeline_events(
        cfg,
        [
            {"tsMs": t0 + 720 * 60_000, "kind": "phone_screen_on", "label": "screen"},
            {"tsMs": t0 + 750 * 60_000, "kind": "phone_screen_off", "label": "screen"},
        ],
    )
    tl2 = build_day_activity_timeline(store, cfg, date_str=day)
    beds2 = [s for s in tl2["segments"] if s["kind"] == "bed_rest"]
    assert len(beds2) == 2
    assert beds2[0]["restSubKind"] == "bed_phone"
    assert "卧床刷手机" in beds2[0]["title"]
    assert beds2[0]["phoneScreenMin"] == 30
    assert beds2[1]["restSubKind"] == "bed_quiet"
    assert "闭目静休" in beds2[1]["title"]
    assert beds2[1]["phoneScreenMin"] == 0
    assert tl2["summary"]["bedRestMin"] == 60
    assert tl2["summary"]["bedPhoneMin"] == 30


def test_timeline_bed_phone_anti_false_positive_guards(tmp_path: Path, monkeypatch) -> None:
    """Guard against missed screen_off ghost spans, high-HR nap ceiling blowup, sparse PC use, and walk bridging."""
    from miband_sync.desk_coach import PC_PRESENCE_HISTORY_FILE
    from miband_sync.mobile_bridge import append_mobile_timeline_events, build_day_activity_timeline
    from miband_sync.raw_store import ActivityMinuteRow, DailySummaryRow, SleepSessionRow

    cfg = Config.from_env(tmp_path)
    store = HealthRawStore(tmp_path / "health_raw.db")
    monkeypatch.setattr(
        "miband_sync.mobile_bridge.fetch_health_connect_nutrition_bundle",
        lambda _c, days=3: {"meals": []},
    )

    day = "2026-12-22"
    t0 = int(datetime.fromisoformat(f"{day}T00:00:00+08:00").timestamp() * 1000)

    # Multi-day personal RHR baseline = 58 bpm
    store.upsert_daily_summaries(
        [
            DailySummaryRow(
                device_id=cfg.device_id,
                day_date=f"2026-12-{d:02d}",
                ts_ms=t0 - (22 - d) * 86_400_000,
                steps=2000,
                hr_resting=58,
                hr_avg=76,
                hr_min=55,
                hr_max=120,
                spo2_avg=96,
                spo2_min=95,
                spo2_max=99,
                stress_avg=28,
                stress_min=15,
                stress_max=45,
                calories=1900,
                active_calories=250,
                standing=8,
                recovery_hours=0,
                vitality_current=0,
                source="mobile_spp",
            )
            for d in range(16, 22)
        ]
    )

    def _act(m: int, *, hr: int, steps: int = 0, raw_intensity: int = 0, raw_kind: int = 1) -> ActivityMinuteRow:
        return ActivityMinuteRow(
            device_id=cfg.device_id,
            ts_ms=t0 + m * 60_000,
            local_date=day,
            steps=steps,
            heart_rate=hr,
            spo2=None,
            stress=24,
            distance_cm=0,
            active_calories=0,
            energy=0,
            raw_intensity=raw_intensity,
            raw_kind=raw_kind,
            source="mobile_spp",
            is_worn=1,
        )

    rows: list[ActivityMinuteRow] = []
    # 1) 07:00..08:20 anomalous high-HR nap (HR 78) — must NOT inflate bed_hr_ceil to 90 bpm
    for m in range(420, 500):
        rows.append(_act(m, hr=78, raw_kind=7))
    store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id=cfg.device_id,
                start_ts_ms=t0 + 420 * 60_000,
                wakeup_ts_ms=t0 + 500 * 60_000,
                into_bed_ts_ms=t0 + 420 * 60_000,
                wake_date=day,
                total_min=80,
                deep_min=12,
                light_min=60,
                rem_min=8,
                awake_min=0,
                is_awake=0,
                source="algo_calibrated",
            )
        ]
    )

    # 2) 12:00..13:00 quiet supine rest (HR 68) during an orphaned screen_on (11:00 ON -> 15:00 ON -> 15:05 OFF)
    for m in range(720, 780):
        rows.append(_act(m, hr=68))

    # 3) 16:00..17:00 genuine bed_phone (HR 70) split by a 25-step walking burst at 16:30
    for m in range(960, 1020):
        rows.append(_act(m, hr=70, steps=25 if m == 990 else 0, raw_intensity=2 if m == 990 else 0))

    # 4) 20:00..21:00 upright sitting with phone (HR 82) + sparse PC heartbeats (every 9 min, below 10m desk block)
    pc_lines = []
    for m in range(1200, 1260):
        rows.append(_act(m, hr=82))
        if m % 9 == 0:
            pc_lines.append(
                json.dumps({"ts": (t0 + m * 60_000) / 1000.0, "active": True, "locked": False, "idleSec": 5})
            )
    # Also add sparse PC heartbeats inside a low-HR 22:00..22:30 window to prove PC presence blocks bed_rest directly
    for m in range(1320, 1350):
        rows.append(_act(m, hr=70))
        if m in (1325, 1335, 1345):
            pc_lines.append(
                json.dumps({"ts": (t0 + m * 60_000) / 1000.0, "active": True, "locked": False, "idleSec": 5})
            )
    (tmp_path / PC_PRESENCE_HISTORY_FILE).write_text("\n".join(pc_lines) + "\n", encoding="utf-8")

    store.upsert_activity_minutes(rows)

    append_mobile_timeline_events(
        cfg,
        [
            # Missed screen_off at 11:00 -> fresh ON at 15:00 must NOT smear screen-on across 12:00..13:00
            {"tsMs": t0 + 660 * 60_000, "kind": "phone_screen_on", "label": "screen"},
            {"tsMs": t0 + 900 * 60_000, "kind": "phone_screen_on", "label": "screen"},
            {"tsMs": t0 + 905 * 60_000, "kind": "phone_screen_off", "label": "screen"},
            # Real paired screen-on across 16:00..17:00
            {"tsMs": t0 + 960 * 60_000, "kind": "phone_screen_on", "label": "screen"},
            {"tsMs": t0 + 1020 * 60_000, "kind": "phone_screen_off", "label": "screen"},
            # Real paired screen-on during upright PC/chair sitting 20:00..21:00
            {"tsMs": t0 + 1200 * 60_000, "kind": "phone_screen_on", "label": "screen"},
            {"tsMs": t0 + 1260 * 60_000, "kind": "phone_screen_off", "label": "screen"},
        ],
    )

    tl = build_day_activity_timeline(store, cfg, date_str=day)
    beds = [s for s in tl["segments"] if s["kind"] == "bed_rest"]

    # 12:00..13:00 must be bed_quiet with 0 ghost screen minutes (NOT bed_phone!)
    noon_beds = [s for s in beds if s["start"] == "12:00"]
    assert len(noon_beds) == 1
    assert noon_beds[0]["restSubKind"] == "bed_quiet"
    assert noon_beds[0]["phoneScreenMin"] == 0

    # 16:00..17:00 must be split cleanly into 2 segments around the 16:30 25-step walk (steps=0 each)
    pm_beds = [s for s in beds if s["start"] >= "16:00" and s["end"] <= "17:00"]
    assert len(pm_beds) == 2
    assert all(s["restSubKind"] == "bed_phone" and s["steps"] == 0 for s in pm_beds)

    # 20:00..21:00 (HR 82 despite HR=78 nap) and 22:00..22:30 (sparse PC active every 10m) must NOT be bed_rest
    assert not any(s["start"] >= "20:00" for s in beds)


def test_timeline_audit_edge_cases_cross_midnight_walk_pc_and_rhr(tmp_path: Path, monkeypatch) -> None:
    """Cover cross-midnight screen pairing, 2m split walk, PC idleSec anchor, high-RHR cap, and 120d PC archive."""
    from miband_sync.desk_coach import (
        PC_PRESENCE_BLOCKS_FILE,
        PC_PRESENCE_HISTORY_FILE,
        _archive_pruned_pc_spans,
        load_pc_presence_window,
    )
    from miband_sync.mobile_bridge import append_mobile_timeline_events, build_day_activity_timeline
    from miband_sync.raw_store import ActivityMinuteRow, DailySummaryRow, SleepSessionRow

    cfg = Config.from_env(tmp_path)
    store = HealthRawStore(tmp_path / "health_raw.db")
    monkeypatch.setattr(
        "miband_sync.mobile_bridge.fetch_health_connect_nutrition_bundle",
        lambda _c, days=3: {"meals": []},
    )

    day = "2026-12-22"
    t0 = int(datetime.fromisoformat(f"{day}T00:00:00+08:00").timestamp() * 1000)

    def _act(m: int, *, hr: int, steps: int = 0, raw_kind: int = 1) -> ActivityMinuteRow:
        return ActivityMinuteRow(
            device_id=cfg.device_id,
            ts_ms=t0 + m * 60_000,
            local_date=day if m < 1440 else "2026-12-23",
            steps=steps,
            heart_rate=hr,
            spo2=None,
            stress=22,
            distance_cm=0,
            active_calories=0,
            energy=0,
            raw_intensity=1 if steps > 0 else 0,
            raw_kind=raw_kind,
            source="mobile_spp",
            is_worn=1,
        )

    rows: list[ActivityMinuteRow] = []
    # Main sleep 01:00..04:30 (HR 64)
    for m in range(60, 270):
        rows.append(_act(m, hr=64, raw_kind=7))
    store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id=cfg.device_id,
                start_ts_ms=t0 + 60 * 60_000,
                wakeup_ts_ms=t0 + 270 * 60_000,
                into_bed_ts_ms=t0 + 60 * 60_000,
                wake_date=day,
                total_min=210,
                deep_min=40,
                light_min=140,
                rem_min=30,
                awake_min=0,
                is_awake=0,
                source="algo_calibrated",
            )
        ]
    )

    # 1) 12:00..12:52 bed_phone split by 2-minute 14+14=28 step walk at 12:25..12:26 -> must emit 2 clean segments!
    for m in range(720, 772):
        rows.append(_act(m, hr=69, steps=14 if m in (745, 746) else 0))

    # 2) PC unlocked walk-away at 17:19 (heartbeat polled at 17:23 with idleSec=240 -> last input 17:19)
    #    followed by genuine bed_phone 17:21..17:50 -> onset must NOT be delayed to 17:25!
    for m in range(1041, 1070):
        rows.append(_act(m, hr=69))
    (tmp_path / PC_PRESENCE_HISTORY_FILE).write_text(
        json.dumps({"ts": (t0 + 1043 * 60_000) / 1000.0, "active": True, "locked": False, "idleSec": 240}) + "\n",
        encoding="utf-8",
    )

    # 3) Cross-midnight bed_phone 23:05..24:00 (+ extra 00:00 row on next day!) paired with 00:08 OFF next day
    for m in range(1385, 1441):
        rows.append(_act(m, hr=68))
    store.upsert_activity_minutes(rows)

    append_mobile_timeline_events(
        cfg,
        [
            {"tsMs": t0 + 720 * 60_000, "kind": "phone_screen_on", "label": "screen"},
            {"tsMs": t0 + 772 * 60_000, "kind": "phone_screen_off", "label": "screen"},
            {"tsMs": t0 + 1041 * 60_000, "kind": "phone_screen_on", "label": "screen"},
            {"tsMs": t0 + 1070 * 60_000, "kind": "phone_screen_off", "label": "screen"},
            # Cross-midnight paired screen session: 23:02 ON -> next day 00:08 OFF
            {"tsMs": t0 + 1382 * 60_000, "kind": "phone_screen_on", "label": "screen"},
            {"tsMs": t0 + 1448 * 60_000, "kind": "phone_screen_off", "label": "screen"},
        ],
    )

    tl = build_day_activity_timeline(store, cfg, date_str=day)
    beds = [s for s in tl["segments"] if s["kind"] == "bed_rest"]

    # 2-minute 14+14 walk split into two valid bed_phone segments (neither dropped!)
    noon_beds = [s for s in beds if "12:00" <= s["start"] < "13:00"]
    assert len(noon_beds) == 2
    assert all(s["restSubKind"] == "bed_phone" and s["steps"] == 0 for s in noon_beds)

    # PC walk-away anchored to ts - idleSec (17:19 + 2m = 17:21) -> starts at 17:21, not 17:25!
    pm_beds = [s for s in beds if s["start"] == "17:21"]
    assert len(pm_beds) == 1
    assert pm_beds[0]["phoneScreenMin"] <= pm_beds[0]["durationMin"]

    # Cross-midnight session stays bed_phone with full ~55m screen time & ends at 00:00 (not 00:01!)
    late_beds = [s for s in beds if s["start"] == "23:05"]
    assert len(late_beds) == 1
    assert late_beds[0]["end"] == "00:00"
    assert late_beds[0]["restSubKind"] == "bed_phone"
    assert late_beds[0]["phoneScreenMin"] == 55
    assert late_beds[0]["phoneScreenMin"] <= late_beds[0]["durationMin"]

    # 4) Durable PC archive survives raw ring-buffer pruning
    old_t0 = t0 - 10 * 86_400_000
    dropped = [
        json.dumps({"ts": (old_t0 + (600 + i) * 60_000) / 1000.0, "active": True, "locked": False, "idleSec": 10})
        for i in range(25)
    ]
    _archive_pruned_pc_spans(tmp_path, dropped)
    assert (tmp_path / PC_PRESENCE_BLOCKS_FILE).is_file()
    restored = load_pc_presence_window(tmp_path, old_t0 / 1000.0, (old_t0 + 86_400_000) / 1000.0)
    assert len(restored) >= 10

    # 5) High-RHR user (RHR=75, sleep HR=76) still detects genuine supine rest at HR=83 (not blinded by 80 cap)
    hi_dir = tmp_path / "hi_rhr"
    hi_dir.mkdir()
    hi_cfg = Config.from_env(hi_dir)
    hi_store = HealthRawStore(hi_dir / "health_raw.db")
    hi_store.upsert_daily_summaries(
        [
            DailySummaryRow(
                device_id=hi_cfg.device_id,
                day_date=f"2026-12-{d:02d}",
                ts_ms=t0 - (22 - d) * 86_400_000,
                steps=1500,
                hr_resting=75,
                hr_avg=86,
                hr_min=72,
                hr_max=130,
                spo2_avg=97,
                spo2_min=96,
                spo2_max=99,
                stress_avg=25,
                stress_min=15,
                stress_max=40,
                calories=1900,
                active_calories=200,
                standing=8,
                recovery_hours=0,
                vitality_current=0,
                source="mobile_spp",
            )
            for d in range(16, 22)
        ]
    )
    hi_rows = [
        ActivityMinuteRow(
            device_id=hi_cfg.device_id,
            ts_ms=t0 + m * 60_000,
            local_date=day,
            steps=0,
            heart_rate=76 if 60 <= m < 270 else 83,
            spo2=None,
            stress=20,
            distance_cm=0,
            active_calories=0,
            energy=0,
            raw_intensity=0,
            raw_kind=7 if 60 <= m < 270 else 1,
            source="mobile_spp",
            is_worn=1,
        )
        for m in list(range(60, 270)) + list(range(800, 845))
    ]
    hi_store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id=hi_cfg.device_id,
                start_ts_ms=t0 + 60 * 60_000,
                wakeup_ts_ms=t0 + 270 * 60_000,
                into_bed_ts_ms=t0 + 60 * 60_000,
                wake_date=day,
                total_min=210,
                deep_min=40,
                light_min=140,
                rem_min=30,
                awake_min=0,
                is_awake=0,
                source="algo_calibrated",
            )
        ]
    )
    hi_store.upsert_activity_minutes(hi_rows)
    hi_tl = build_day_activity_timeline(hi_store, hi_cfg, date_str=day)
    assert any(s["kind"] == "bed_rest" and s["start"] == "13:20" for s in hi_tl["segments"])









