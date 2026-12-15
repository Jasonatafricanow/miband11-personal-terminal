"""Tests for DailyDetails v4 g2/g6 parsing, 4-state wrist classifier, MiWear notifications, and DeskCoach."""

from __future__ import annotations

import struct
import zlib
from pathlib import Path
from zoneinfo import ZoneInfo

from miband_sync.desk_coach import DeskCoach, load_pc_presence, save_pc_presence
from miband_sync.raw_store import ActivityMinuteRow, DailySummaryRow, HealthRawStore
from miband_sync.xiaomi_health import ActivityFileId, parse_daily_details
from miband_sync.xiaomi_proto import (
    CMD_TYPE_NOTIFICATION,
    NOTIF_SUBTYPE_SEND,
    decode_command,
    encode_notification_push,
    fields_dict,
)


def _build_v4_daily_details_bin(ts_sec: int, minutes: list[tuple[int, int, int, int, int]]) -> bytes:
    """Build a synthetic Mi Band 11 DailyDetails v4 binary matching header `fffff8cfffff`.

    Each tuple in `minutes`: (steps, kcal, hr, g2, g6).
    """
    fid_bytes = struct.pack("<IbBB", ts_sec, 32, 4, 0)  # type=0, subtype=0, detail=0, v4
    hdr = bytes.fromhex("fffff8cfffff")
    body = bytearray(fid_bytes + b"\x00" + hdr)
    for steps, kcal, hr, g2, g6 in minutes:
        # group0(16b: steps in low 14 bits), group1(8b: kcal in low 6 bits), group2(8b: g2)
        body += struct.pack("<HBB", steps & 0x3FFF, kcal & 0x3F, g2 & 0xFF)
        # group3(16b: dist=0), group4(8b: hr), group5(8b: energy=0), group6(16b: g6)
        body += struct.pack("<HBBH", 0, hr & 0xFF, 0, g6 & 0xFFFF)
        # group7(8b: spo2=0), group8(8b: stress=0), group9(16b: 0), group10(16b: 0)
        body += struct.pack("<BBHH", 0, 0, 0, 0)
    crc = zlib.crc32(body) & 0xFFFFFFFF
    return bytes(body) + struct.pack("<I", crc)


def test_parse_v4_extracts_raw_kind_intensity_and_is_worn() -> None:
    ts = 1_797_300_000
    # Minute 0: Sleep (g2=7<<5=224, g6=0<<10 | 228 = 228)
    # Minute 1: Awake desk micro-motion (g2=1<<5=32, g6=2<<10 | 228 = 2276, kcal=1)
    # Minute 2: Off-wrist/charging (g2=7<<5=224, g6=0)
    raw = _build_v4_daily_details_bin(
        ts,
        [
            (0, 0, 58, 224, 228),
            (0, 1, 79, 32, (2 << 10) | 228),
            (0, 0, 0, 224, 0),
        ],
    )
    fid = ActivityFileId.from_bytes(raw[:7])
    rows = parse_daily_details(fid, raw, device_id="dev1", tz=ZoneInfo("Asia/Shanghai"))
    assert len(rows) == 3

    assert rows[0].raw_kind == 7 and rows[0].raw_intensity == 0 and rows[0].is_worn == 1
    assert rows[1].raw_kind == 1 and rows[1].raw_intensity == 2 and rows[1].is_worn == 1 and rows[1].active_calories == 1
    assert rows[2].raw_kind == 7 and rows[2].raw_intensity == 0 and rows[2].is_worn == 0


def test_four_state_classifier_distinguishes_sleep_desk_active_offwrist(tmp_path: Path) -> None:
    store = HealthRawStore(tmp_path / "health_raw.db")
    now_ms = 1_797_300_000_000
    store.upsert_daily_summaries(
        [
            DailySummaryRow(
                "dev1", "2026-12-15", now_ms, 100, 70, 78, 56, 110, None, None, None, None, None, None, 50, 50, 2, None, 5, "nas_ble"
            )
        ]
    )

    # 1. Off-wrist charging (is_worn=0, HR missing)
    store.upsert_activity_minutes(
        [
            ActivityMinuteRow("dev1", now_ms - i * 60_000, "2026-12-15", 0, None, None, None, 0, 0, None, 0, 7, "nas_ble", is_worn=0)
            for i in range(1, 16)
        ]
    )
    st_off = store.classify_band_activity_state("dev1", now_ms=now_ms)
    assert st_off["state"] == "OFF_WRIST"
    assert store.is_band_recently_idle("dev1", now_ms=now_ms) is True

    # 2. True sleep (worn=1, kind=7, intensity=0, HR=58, kcal=0)
    t2 = now_ms + 3600_000
    store.upsert_activity_minutes(
        [
            ActivityMinuteRow("dev1", t2 - i * 60_000, "2026-12-15", 0, 58, None, None, 0, 0, None, 0, 7, "nas_ble", is_worn=1)
            for i in range(1, 20)
        ]
    )
    st_slp = store.classify_band_activity_state("dev1", now_ms=t2)
    assert st_slp["state"] == "SLEEP"
    assert store.is_band_recently_idle("dev1", now_ms=t2) is True

    # 3. Awake zero-step desk work (worn=1, kind=1, intensity=1, HR=78, kcal>0) -> NOT idle/sleep!
    t3 = t2 + 3600_000
    store.upsert_activity_minutes(
        [
            ActivityMinuteRow(
                "dev1", t3 - i * 60_000, "2026-12-15", 0, 78, None, None, 0, 1 if i % 4 == 0 else 0, None, 1 if i % 3 == 0 else 0, 1, "nas_ble", is_worn=1
            )
            for i in range(1, 65)
        ]
    )
    st_desk = store.classify_band_activity_state("dev1", now_ms=t3)
    assert st_desk["state"] == "AWAKE_SEDENTARY"
    assert st_desk["sedentary_minutes"] >= 45
    assert store.is_band_recently_idle("dev1", now_ms=t3) is False


def test_notification_push_wire_encoding() -> None:
    wire = encode_notification_push(
        "久坐 58 分钟 · 起身动动",
        "站起来走 2 分钟，顺手喝杯水",
        app_name="办公护航",
        notif_id=42,
        timestamp="20261215T173500",
    )
    cmd = decode_command(wire)
    assert cmd.cmd_type == CMD_TYPE_NOTIFICATION
    assert cmd.subtype == NOTIF_SUBTYPE_SEND
    assert cmd.notification_bytes is not None
    n_f = fields_dict(cmd.notification_bytes)
    n2_f = fields_dict(n_f[3][0][1])
    n3_f = fields_dict(n2_f[1][0][1])
    assert n3_f[2][0][1].decode("utf-8") == "办公护航"
    assert n3_f[3][0][1].decode("utf-8") == "久坐 58 分钟 · 起身动动"
    assert n3_f[5][0][1].decode("utf-8") == "站起来走 2 分钟，顺手喝杯水"
    assert n3_f[6][0][1].decode("utf-8") == "20261215T173500"
    assert n3_f[7][0][1] == 42


def test_desk_coach_flow_protection_hydration_and_sleep_guard(tmp_path: Path) -> None:
    coach = DeskCoach(tmp_path, sedentary_min=55, flow_max_min=70, flow_pause_idle_sec=25, cooldown_min=45)
    t0 = 1_797_300_000.0

    # Save active PC presence (actively typing, idleSec=5)
    save_pc_presence(tmp_path, {"host": "ThinkPad", "idleSec": 5, "locked": False, "app": "Code.exe"}, now_ts=t0)
    assert load_pc_presence(tmp_path, now_ts=t0 + 10) is not None

    # 1. Never alert during SLEEP even if PC wasn't locked
    assert coach.evaluate({"state": "SLEEP", "sedentary_minutes": 90}, now_ts=t0) is None

    # 2. Seated 58 min while actively typing on a WorkBench NOW task -> deferred by flow protection (<70m)
    wb_now = {"ok": True, "nowSlot": {"id": "t1", "title": "审计项目"}}
    alert_flow = coach.evaluate(
        {"state": "AWAKE_SEDENTARY", "sedentary_minutes": 58},
        now_ts=t0 + 10,
        wb_summary=wb_now,
        water_state={"count": 3, "target": 8, "remaining": 5},
        local_day="2026-12-15",
    )
    assert alert_flow is None

    # 3. User pauses keyboard for 30s (>= 25s) at 59 min -> fires immediately with hydration prompt!
    save_pc_presence(tmp_path, {"host": "ThinkPad", "idleSec": 30, "locked": False, "app": "Code.exe"}, now_ts=t0 + 70)
    alert_fire = coach.evaluate(
        {"state": "AWAKE_SEDENTARY", "sedentary_minutes": 59},
        now_ts=t0 + 70,
        wb_summary=wb_now,
        water_state={"count": 3, "target": 8, "remaining": 5},
        local_day="2026-12-15",
    )
    assert alert_fire is not None
    assert "久坐" in alert_fire.title
    assert "还差 5 杯" in alert_fire.body
    assert alert_fire.reason == "pc_band_fused"

    # 4. Within 45-min cooldown -> suppressed
    assert (
        coach.evaluate(
            {"state": "AWAKE_SEDENTARY", "sedentary_minutes": 75},
            now_ts=t0 + 600,
            wb_summary=wb_now,
            water_state={"remaining": 5},
            local_day="2026-12-15",
        )
        is None
    )

    # 5. User stands/walks -> resets sedentary timer cleanly
    assert coach.evaluate({"state": "ACTIVE", "sedentary_minutes": 0}, now_ts=t0 + 900) is None
    assert coach.snapshot()["sedentaryStartTs"] is None


def test_focus_pomodoro_due_alert_and_break_resets_desk_coach(tmp_path: Path) -> None:
    from miband_sync.desk_coach import FocusSessionStore

    t0 = 1_797_310_000.0
    fstore = FocusSessionStore(tmp_path)
    snap = fstore.start_pomodoro(25, title="写架构文档", task_id="task-1", now_ts=t0, local_day="2026-12-15")
    assert snap["active"] is not None
    assert snap["active"]["remainSec"] == 1500

    # Before end -> not due
    assert fstore.pop_due_alert(now_ts=t0 + 1400, local_day="2026-12-15") is None
    # At end -> fires once, increments todayPomodoros & clears active
    alert = fstore.pop_due_alert(now_ts=t0 + 1501, local_day="2026-12-15")
    assert alert is not None
    assert alert.reason == "pomodoro_done"
    assert "25分钟" in alert.title
    assert fstore.pop_due_alert(now_ts=t0 + 1505, local_day="2026-12-15") is None
    assert fstore.snapshot(now_ts=t0 + 1505)["todayPomodoros"] == 1

    # Completing 2-min break resets DeskCoach sedentary timer
    coach = DeskCoach(tmp_path)
    coach.evaluate({"state": "AWAKE_SEDENTARY", "sedentary_minutes": 40}, now_ts=t0)
    assert coach.snapshot()["sedentaryStartTs"] is not None
    coach.mark_break_taken(now_ts=t0 + 1600)
    assert coach.snapshot()["sedentaryStartTs"] is None
    fstore.record_break_done(active_score=82, now_ts=t0 + 1600, local_day="2026-12-15")
    assert fstore.snapshot(now_ts=t0 + 1600)["todayBreaks"] == 1
