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
