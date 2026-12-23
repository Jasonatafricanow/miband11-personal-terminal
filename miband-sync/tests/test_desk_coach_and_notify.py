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
    assert "番茄完成" in alert.title and "分(" in alert.title
    assert fstore.pop_due_alert(now_ts=t0 + 1505, local_day="2026-12-15") is None
    assert fstore.snapshot(now_ts=t0 + 1505)["todayPomodoros"] == 1

    # Completing 2-min break resets DeskCoach sedentary timer
    coach = DeskCoach(tmp_path)
    coach.evaluate({"state": "AWAKE_SEDENTARY", "sedentary_minutes": 40}, now_ts=t0)
    assert coach.snapshot()["sedentaryStartTs"] is not None
    coach.mark_break_taken(now_ts=t0 + 1600)
    assert coach.snapshot()["sedentaryStartTs"] is None
    fstore.record_break_done(
        active_score=82,
        walk_steps=26,
        walk_verified=True,
        step_audit="扩胸✓ 绕肩✓ 走动✓ 远眺✓",
        now_ts=t0 + 1600,
        local_day="2026-12-15",
    )
    bsnap = fstore.snapshot(now_ts=t0 + 1600)
    assert bsnap["todayBreaks"] == 1
    assert bsnap["lastBreakWalkSteps"] == 26
    assert bsnap["lastBreakWalkVerified"] is True
    assert "走动✓" in bsnap["lastBreakStepAudit"]

    # Kettlebell 2-min quick strength logging
    fstore.record_kettlebell_done(reps=42, weight_kg=16, duration_sec=120, peak_g=2.8, pace_rpm=21.0, now_ts=t0 + 2000, local_day="2026-12-15")
    ksnap = fstore.snapshot(now_ts=t0 + 2000)
    assert ksnap["todayKbSets"] == 1
    assert ksnap["todayKbReps"] == 42
    assert ksnap["todayKbVolKg"] == 672


def test_biometric_focus_score_and_cross_app_water_dirty_flag(tmp_path: Path) -> None:
    import asyncio
    import json

    from miband_sync.config import Config
    from miband_sync.daemon import HEALTH_PKG, AutoPushCoordinator, AutoPushStateStore, content_hash, handle_rpk_command
    from miband_sync.desk_coach import compute_focus_score
    from miband_sync.xiaomi_proto import RpkAppRef

    # 1. Calm seated desk focus with active PC -> high S/A score
    act_calm = [
        {"steps": 0, "heart_rate": 75 + (i % 3), "active_calories": 1 if i % 4 == 0 else 0, "raw_intensity": 1 if i % 3 == 0 else 0, "raw_kind": 1}
        for i in range(25)
    ]
    pc_deep = [{"ts": 1000 + i * 60, "locked": False, "idleSec": 10, "app": "Code.exe"} for i in range(20)]
    sc_high = compute_focus_score(planned_min=25, actual_min=25.0, activity_rows=act_calm, rhr=70, pc_rows=pc_deep, prior_scores=[80, 82])
    assert sc_high["score"] >= 90 and sc_high["grade"] == "S"
    assert sc_high["relDelta"] >= 8

    # 2. Interrupted walk-away + drowsy/low PC active -> significantly lower score
    act_bad = [
        {"steps": 15 if i % 5 == 0 else 0, "heart_rate": 58, "active_calories": 0, "raw_intensity": 0, "raw_kind": 7}
        for i in range(25)
    ]
    pc_idle = [{"ts": 1000 + i * 60, "locked": (i % 2 == 0), "idleSec": 400, "app": f"App{i%5}.exe"} for i in range(20)]
    sc_low = compute_focus_score(planned_min=25, actual_min=15.0, activity_rows=act_bad, rhr=70, pc_rows=pc_idle, prior_scores=[85])
    assert sc_low["score"] < 65 and sc_low["relDelta"] < -15

    # 3. Cross-app log_water from com.jason.focus must NOT mark HEALTH_PKG synced
    async def _run() -> None:
        cfg = Config.from_env(tmp_path)
        store = HealthRawStore(tmp_path / "health_raw.db")
        coord = AutoPushCoordinator(AutoPushStateStore(tmp_path / "ap.json"))
        old_sum = {"ok": True, "nutritionOnline": True, "water": {"count": 4, "target": 8, "remaining": 4}, "cycle": {"key": "c1"}}
        new_sum = {"ok": True, "nutritionOnline": True, "water": {"count": 5, "target": 8, "remaining": 3}, "cycle": {"key": "c1"}}
        coord.mark_synced(HEALTH_PKG, content_hash(old_sum))

        class _DummyClient:
            async def reply_rpk_json(self, _ref, _payload):
                pass

        await handle_rpk_command(
            _DummyClient(),
            store,
            cfg,
            coord,
            RpkAppRef("com.jason.focus", b"\x03"),
            json.dumps({"cmd": "log_water", "delta": 1}).encode(),
            build_health_fn=lambda _s, _c: new_sum,
        )
        # HEALTH_PKG hash must STILL need push to update WatchFace & Health QuickApp!
        assert coord.needs_push(HEALTH_PKG, content_hash(new_sum)) is True

    asyncio.run(_run())


def test_stress_awareness_tiers_hash_jitter_and_focus_scoring(tmp_path: Path) -> None:
    from miband_sync.daemon import content_hash
    from miband_sync.desk_coach import compute_focus_score

    store = HealthRawStore(tmp_path / "health_raw.db")
    t0 = 1_797_350_000_000

    # 1. Empty store -> level none
    assert store.get_latest_stress("dev1", now_ms=t0)["level"] == "none"

    # 2. Insert calm (42), warn (66), high (81) stress readings and check tier mapping
    store.upsert_activity_minutes(
        [
            ActivityMinuteRow("dev1", t0 - 180_000, "2026-12-15", 0, 72, None, 42, 0, 0, None, 1, 1, "nas_ble", is_worn=1),
            ActivityMinuteRow("dev1", t0 - 120_000, "2026-12-15", 0, 76, None, 66, 0, 0, None, 1, 1, "nas_ble", is_worn=1),
        ]
    )
    st_warn = store.get_latest_stress("dev1", now_ms=t0)
    assert st_warn["value"] == 66 and st_warn["level"] == "warn" and st_warn["recMin"] == 15

    store.upsert_activity_minutes(
        [ActivityMinuteRow("dev1", t0 - 60_000, "2026-12-15", 0, 84, None, 81, 0, 0, None, 1, 1, "nas_ble", is_worn=1)]
    )
    st_high = store.get_latest_stress("dev1", now_ms=t0)
    assert st_high["value"] == 81 and st_high["level"] == "high" and "放松" in st_high["watchHint"]

    # 3. Volatile numeric stress jitter must NOT change content_hash, while tier transitions DO!
    s_a = {"ok": True, "sleep": {"hours": 7.5, "rhr": 62, "stress": 45, "stressAvg": 44, "stressLevel": "calm", "stressHint": "松弛"}}
    s_b = {"ok": True, "sleep": {"hours": 7.5, "rhr": 62, "stress": 48, "stressAvg": 45, "stressLevel": "calm", "stressHint": "松弛"}}
    s_c = {"ok": True, "sleep": {"hours": 7.5, "rhr": 62, "stress": 78, "stressAvg": 55, "stressLevel": "high", "stressHint": "需呼吸放松"}}
    assert content_hash(s_a) == content_hash(s_b)
    assert content_hash(s_a) != content_hash(s_c)

    # 4. High stress (>=75) triggers early DeskCoach relax alert at >=35 min (bypassing flow deferral)
    coach = DeskCoach(tmp_path, sedentary_min=55, flow_max_min=70, flow_pause_idle_sec=25, cooldown_min=45)
    t_sec = t0 / 1000.0
    save_pc_presence(tmp_path, {"host": "ThinkPad", "idleSec": 3, "locked": False, "app": "Code.exe"}, now_ts=t_sec)
    alert = coach.evaluate(
        {"state": "AWAKE_SEDENTARY", "sedentary_minutes": 38},
        now_ts=t_sec,
        wb_summary={"ok": True, "nowSlot": {"id": "t1", "title": "写代码"}},
        water_state={"remaining": 4},
        stress_info=st_high,
        local_day="2026-12-15",
    )
    assert alert is not None and alert.reason == "high_stress" and "压力偏高(81)" in alert.title

    # 5. Focus score penalizes sustained high stress & adds relax diagnosis
    act_hi = [
        {"steps": 0, "heart_rate": 78, "active_calories": 1 if i % 4 == 0 else 0, "raw_intensity": 1 if i % 3 == 0 else 0, "raw_kind": 1, "stress": 80}
        for i in range(20)
    ]
    act_lo = [dict(r, stress=42) for r in act_hi]
    sc_hi_s = compute_focus_score(planned_min=20, actual_min=20.0, activity_rows=act_hi, rhr=66)
    sc_lo_s = compute_focus_score(planned_min=20, actual_min=20.0, activity_rows=act_lo, rhr=66)
    assert sc_lo_s["score"] > sc_hi_s["score"]
    assert "压力偏高" in sc_hi_s["summary"]


def test_desk_coach_cross_instance_break_reset_no_time_travel_and_pc_away(tmp_path: Path) -> None:
    """Regression: external mark_break_taken() must NOT be clobbered by long-lived daemon DeskCoach,
    must clamp sedentaryStartTs >= lastBreakTs even if stale band history still reports 120m,
    must reset on PC away (locked / idle>=240s), and must back off repeated alerts."""
    t0 = 1_797_370_000.0
    daemon_coach = DeskCoach(tmp_path, sedentary_min=55, cooldown_min=45)
    save_pc_presence(tmp_path, {"host": "PC", "idleSec": 5, "locked": False}, now_ts=t0)

    # 1. Initial alert fires at 55m seated (seed_back caps at sedentary_min=55)
    a1 = daemon_coach.evaluate({"state": "AWAKE_SEDENTARY", "sedentary_minutes": 60}, now_ts=t0, local_day="2026-12-16")
    assert a1 is not None and a1.seated_min == 55

    # 2. Separate instance (like daemon.py RPK handler) marks break taken 2 minutes later
    t_brk = t0 + 120
    DeskCoach(tmp_path).mark_break_taken(now_ts=t_brk)

    # 3. Long-lived daemon_coach evaluates 5 min later while stale band DB still reports 120m seated
    t_after = t_brk + 300
    save_pc_presence(tmp_path, {"host": "PC", "idleSec": 5, "locked": False}, now_ts=t_after)
    assert daemon_coach.evaluate({"state": "AWAKE_SEDENTARY", "sedentary_minutes": 120}, now_ts=t_after, local_day="2026-12-16") is None
    snap = daemon_coach.snapshot()
    assert snap["lastBreakTs"] == round(t_brk, 1)
    # sedentaryStartTs MUST NOT time-travel earlier than lastBreakTs!
    assert snap["sedentaryStartTs"] is not None and float(snap["sedentaryStartTs"]) >= t_brk
    assert daemon_coach.current_seated_minutes(band_state={"state": "AWAKE_SEDENTARY", "sedentary_minutes": 120}, now_ts=t_after) == 5

    # 4. At 46 min after break (past old 45m alert cooldown, but < 55m since break) -> STILL must not fire!
    t_46 = t_brk + 46 * 60
    save_pc_presence(tmp_path, {"host": "PC", "idleSec": 5, "locked": False}, now_ts=t_46)
    assert daemon_coach.evaluate({"state": "AWAKE_SEDENTARY", "sedentary_minutes": 160}, now_ts=t_46, local_day="2026-12-16") is None

    # 5. At 56 min after break -> fires cleanly with seated_min == 56 (NOT 170!)
    t_56 = t_brk + 56 * 60
    save_pc_presence(tmp_path, {"host": "PC", "idleSec": 5, "locked": False}, now_ts=t_56)
    a2 = daemon_coach.evaluate({"state": "AWAKE_SEDENTARY", "sedentary_minutes": 170}, now_ts=t_56, local_day="2026-12-16")
    assert a2 is not None and a2.seated_min == 56

    # 6. User steps away from PC (idleSec=300) while band state is UNKNOWN -> resets sedentaryStartTs!
    t_away = t_56 + 600
    save_pc_presence(tmp_path, {"host": "PC", "idleSec": 300, "locked": False}, now_ts=t_away)
    assert daemon_coach.evaluate({"state": "UNKNOWN", "sedentary_minutes": 0}, now_ts=t_away, local_day="2026-12-16") is None
    assert daemon_coach.snapshot()["sedentaryStartTs"] is None


def test_fetch_activity_files_paginates_past_10_file_band_cap(tmp_path: Path) -> None:
    """Regression: Mi Band 11 caps FETCH_TODAY at 10 un-acked IDs. With ack_archived=True,
    archived old chunks must be ACKed so page 2 drains newer live chunks while keeping
    the newest live (<20m) chunk un-acked."""
    import asyncio
    import struct
    import time as _time

    from miband_sync.xiaomi_health import ActivityFileId
    from miband_sync.xiaomi_v2 import XiaomiBleV2Client

    now_sec = int(_time.time())

    def _mk_fid(ts_sec: int) -> ActivityFileId:
        raw = struct.pack("<IBBB", ts_sec, 0, 0, 4)
        fid = ActivityFileId.from_bytes(raw)
        assert fid.is_valid
        return fid

    # Page 1: 10 old chunks from 4h..1h ago; Page 2: 2 recent chunks (30m ago + 2m ago live)
    page1_fids = [_mk_fid(now_sec - (14 - i) * 900) for i in range(10)]
    live_fid = _mk_fid(now_sec - 120)
    page2_fids = [_mk_fid(now_sec - 1800), live_fid]

    raw_dir = tmp_path / "raw_bin"
    raw_dir.mkdir()
    # Pre-archive first 8 chunks on disk (simulating skip_existing_past)
    for f in page1_fids[:8]:
        (raw_dir / f.filename).write_bytes(b"\x01\x02\x03\x04")

    acked: list[bytes] = []
    client = object.__new__(XiaomiBleV2Client)
    client._health_today_ev = asyncio.Event()
    client._health_past_ev = asyncio.Event()
    client._activity_file_ev = asyncio.Event()
    client._health_today_ids = []
    client._health_past_ids = []
    client._activity_last_file = None

    class _DummyAsm:
        def reset(self) -> None:
            pass

    client._activity_assembler = _DummyAsm()
    remaining_today = list(page1_fids) + list(page2_fids)

    async def _fake_send(cmd_bytes: bytes, encrypted: bool = True) -> None:
        from miband_sync.xiaomi_proto import (
            HEALTH_SUBTYPE_FETCH_ACK,
            HEALTH_SUBTYPE_FETCH_PAST,
            HEALTH_SUBTYPE_FETCH_REQUEST,
            HEALTH_SUBTYPE_FETCH_TODAY,
            decode_command,
            fields_dict,
        )

        cmd = decode_command(cmd_bytes)
        if cmd.subtype == HEALTH_SUBTYPE_FETCH_TODAY:
            client._health_today_ids = [f for f in remaining_today if f.raw not in acked][:10]
            client._health_today_ev.set()
        elif cmd.subtype == HEALTH_SUBTYPE_FETCH_PAST:
            client._health_past_ids = []
            client._health_past_ev.set()
        elif cmd.subtype == HEALTH_SUBTYPE_FETCH_REQUEST:
            fid_raw = fields_dict(cmd.health_bytes)[2][0][1]
            client._activity_last_file = (ActivityFileId.from_bytes(fid_raw), b"\xaa\xbb\xcc\xdd")
            client._activity_file_ev.set()
        elif cmd.subtype == HEALTH_SUBTYPE_FETCH_ACK:
            fid_raw = fields_dict(cmd.health_bytes)[3][0][1]
            acked.append(fid_raw)

    client._send_command = _fake_send

    res = asyncio.run(
        client.fetch_activity_files(
            raw_bin_dir=raw_dir,
            ack_on_device=False,
            ack_archived=True,
            skip_existing_past=True,
        )
    )
    fetched_raws = {f.raw for f, _ in res}
    # Page 2's live chunk MUST have been reached and downloaded!
    assert live_fid.raw in fetched_raws
    # All 10 old page-1 chunks (both pre-archived and newly downloaded) were ACKed to unblock page 2
    for f in page1_fids:
        assert f.raw in acked
    # Newest live (<20m) chunk MUST stay un-acked so live minutes continue appending safely!
    assert live_fid.raw not in acked


def test_desk_coach_stays_silent_during_light_rem_sleep_with_kind1_and_hr70(tmp_path: Path) -> None:
    """Regression test reproducing 2026-12-16 11:30..16:26 sleep: kind=1/7 alternating, inten=0, hr=62..71, rhr=73."""
    store = HealthRawStore(tmp_path / "health_raw.db")
    base_ms = 1_797_392_400_000  # 11:40 CST
    store.upsert_daily_summaries(
        [
            DailySummaryRow(
                "dev1", "2026-12-16", base_ms, 1998, 73, 76, 58, 108, 98, 96, 99, 36, 25, 50, 217, 213, 4, None, 10, "nas_ble"
            )
        ]
    )
    # 90 minutes of light/REM sleep: alternating kind=1 & kind=7, zero steps, zero kcal, inten=0, HR 62..71
    rows = []
    for i in range(90):
        kind = 7 if i % 3 == 0 else 1
        hr = 63 + (i % 9)  # 63..71 bpm (avg ~67, peaking at 71 during REM)
        rows.append(
            ActivityMinuteRow("dev1", base_ms + i * 60_000, "2026-12-16", 0, hr, None, None, 0, 0, None, 0, kind, "nas_ble", is_worn=1)
        )
    store.upsert_activity_minutes(rows)

    st = store.classify_band_activity_state("dev1", now_ms=base_ms + 90 * 60_000)
    assert st["state"] == "SLEEP"

    # Even if an extreme REM blip temporarily hits HR=74 with 0 motion and pc_working=False, DeskCoach MUST stay silent!
    coach = DeskCoach(tmp_path, sedentary_min=55, flow_max_min=70, cooldown_min=45)
    assert (
        coach.evaluate(
            {"state": "AWAKE_SEDENTARY", "sedentary_minutes": 180, "sleep_kind_ratio": 0.25, "motion_ratio": 0.0},
            now_ts=(base_ms + 90 * 60_000) / 1000.0,
            pc_presence={"active": False, "locked": True, "idleSec": 1800},
            local_day="2026-12-16",
        )
        is None
    )
    assert (
        coach.evaluate(
            {"state": "AWAKE_SEDENTARY", "sedentary_minutes": 180, "sleep_kind_ratio": 0.0, "motion_ratio": 0.02},
            now_ts=(base_ms + 95 * 60_000) / 1000.0,
            pc_presence=None,
            local_day="2026-12-16",
        )
        is None
    )


def test_low_rhr_sleep_hysteresis_and_pc_away_suppress_desk_coach(tmp_path: Path) -> None:
    """Regression for 2026-12-16 (rhr=58): brief toss/turn or low-RHR sleep must stay SLEEP,
    extended PC idle/locked must never fire desk alerts right after falling asleep, and waking up
    must never back-date seated minutes across the sleep window."""
    store = HealthRawStore(tmp_path / "health_raw.db")
    base_ms = 1_797_391_800_000  # 2026-12-16 11:30 CST
    store.upsert_daily_summaries(
        [
            DailySummaryRow(
                "dev1", "2026-12-16", base_ms, 1998, 58, 81, 57, 154, 96, 95, 98, 31, 5, 44, 269, 263, 10, None, 20, "nas_ble"
            )
        ]
    )

    # 1. 60 min of real sleep with rhr=58, HR=61..67, alternating kind=7/1 -> MUST classify as SLEEP
    rows = []
    for i in range(60):
        kind = 7 if (i % 4 != 0) else 1
        hr = 61 + (i % 7)
        rows.append(
            ActivityMinuteRow("dev1", base_ms + i * 60_000, "2026-12-16", 0, hr, None, None, 0, 0, None, 0, kind, "nas_ble", is_worn=1)
        )
    # 2. Brief 25-min light-sleep / toss-and-turn segment (kind=1, steps=0, kcal=2, hr=64, 2 ticks of ri=1)
    for i in range(60, 85):
        ri = 1 if i in (65, 78) else 0
        kcal = 1 if i in (65, 78) else 0
        rows.append(
            ActivityMinuteRow("dev1", base_ms + i * 60_000, "2026-12-16", 0, 64, None, None, 0, kcal, None, ri, 1, "nas_ble", is_worn=1)
        )
    store.upsert_activity_minutes(rows)

    st_toss = store.classify_band_activity_state("dev1", now_ms=base_ms + 85 * 60_000)
    assert st_toss["state"] == "SLEEP"
    assert st_toss["sleep_signal"] is True
    assert store.is_band_recently_idle("dev1", now_ms=base_ms + 85 * 60_000) is True

    # 3. Genuine wake-up at +85..+115 min: HR rises to 80, active wrist motion & kcal -> exits SLEEP
    wake_rows = [
        ActivityMinuteRow(
            "dev1", base_ms + i * 60_000, "2026-12-16", 0, 81, None, None, 0, 1 if i % 3 == 0 else 0, None, 1 if i % 3 == 0 else 0, 1, "nas_ble", is_worn=1
        )
        for i in range(85, 115)
    ]
    store.upsert_activity_minutes(wake_rows)
    st_awake = store.classify_band_activity_state("dev1", now_ms=base_ms + 115 * 60_000)
    assert st_awake["state"] == "AWAKE_SEDENTARY"

    # 4. Extended PC idle (>=10m) right after falling asleep (sliding window still shows AWAKE_SEDENTARY) -> silent & resets at >=15m
    coach = DeskCoach(tmp_path, sedentary_min=55, flow_max_min=70, cooldown_min=45)
    t_fall = (base_ms + 5 * 60_000) / 1000.0
    assert (
        coach.evaluate(
            {"state": "AWAKE_SEDENTARY", "sedentary_minutes": 60, "sleep_kind_ratio": 0.03, "motion_ratio": 0.22, "hr_mean": 73.5},
            now_ts=t_fall,
            pc_presence={"active": False, "locked": False, "idleSec": 3100},
            local_day="2026-12-16",
        )
        is None
    )
    assert coach.snapshot()["sedentaryStartTs"] is None

    # 5. After SLEEP is seen, waking up must NOT inherit 180m fake sedentary time from pre-wake history
    t_slp = (base_ms + 85 * 60_000) / 1000.0
    assert coach.evaluate(st_toss, now_ts=t_slp, pc_presence={"active": False, "locked": False, "idleSec": 9000}, local_day="2026-12-16") is None
    assert coach.snapshot().get("lastSleepTs") == round(t_slp, 1)

    t_just_woke = t_slp + 10 * 60
    assert (
        coach.evaluate(
            {"state": "AWAKE_SEDENTARY", "sedentary_minutes": 180, "sleep_kind_ratio": 0.0, "motion_ratio": 0.25, "hr_mean": 80.0},
            now_ts=t_just_woke,
            pc_presence={"active": True, "locked": False, "idleSec": 5},
            local_day="2026-12-16",
        )
        is None
    )
    assert coach.current_seated_minutes(now_ts=t_just_woke) == 10


def test_calibrate_sleep_session_persists_and_blocks_auto_sync_overwrite(tmp_path: Path) -> None:
    """Calibrating a truncated sleep session (e.g. 11:30..16:26 -> 11:30..17:08) must preserve HRV
    and prevent subsequent automatic BLE syncs from reverting the calibrated record."""
    from miband_sync.raw_store import SleepSessionRow

    store = HealthRawStore(tmp_path / "health_raw.db")
    st_ms = 1_797_391_800_000   # 2026-12-16 11:30:00+08
    trunc_ms = 1_797_409_560_000  # 2026-12-16 16:26:00+08
    real_ms = 1_797_412_080_000   # 2026-12-16 17:08:00+08

    store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id="dev1",
                start_ts_ms=st_ms,
                wakeup_ts_ms=trunc_ms,
                into_bed_ts_ms=st_ms - 60_000,
                wake_date="2026-12-16",
                is_awake=1,
                total_min=296,
                deep_min=3,
                light_min=148,
                rem_min=32,
                awake_min=113,
                source="nas_ble",
                hrv_avg=55,
                hrv_min=21,
                hrv_max=81,
            )
        ]
    )

    cal = store.calibrate_sleep_session(
        "dev1",
        start_ts_ms=st_ms,
        wakeup_ts_ms=real_ms,
        wake_date="2026-12-16",
        total_min=338,
        clear_stages=True,
    )
    assert cal["wakeup_ts_ms"] == real_ms
    assert cal["total_min"] == 338
    assert cal["source"] == "manual_calibrated"
    assert cal["hrv_avg"] == 55
    assert cal["deep_min"] is None

    # Subsequent automatic BLE sync re-sending truncated 16:26 session MUST NOT overwrite calibration!
    store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id="dev1",
                start_ts_ms=st_ms,
                wakeup_ts_ms=trunc_ms,
                into_bed_ts_ms=st_ms - 60_000,
                wake_date="2026-12-16",
                is_awake=1,
                total_min=296,
                deep_min=3,
                light_min=148,
                rem_min=32,
                awake_min=113,
                source="nas_ble",
                hrv_avg=55,
                hrv_min=21,
                hrv_max=81,
            )
        ]
    )
    rows = store.query_sleep_sessions(since="2026-12-16", device_id="dev1")
    assert len(rows) == 1
    assert rows[0]["wakeup_ts_ms"] == real_ms
    assert rows[0]["total_min"] == 338
    assert rows[0]["source"] == "manual_calibrated"


def test_desk_coach_survives_reading_pause_and_short_walk_tail_lag(tmp_path: Path) -> None:
    """Regression for 2026-12-17: 5-9 min reading pause at unlocked PC must NOT stamp lastSleepTs
    or wipe sedentaryStartTs, and a brief 34-step water trip >10m ago must NOT lock bandState=ACTIVE for 30m."""
    store = HealthRawStore(tmp_path / "health_raw.db")
    base_ms = 1_797_438_000_000
    # 30m window: brief 34-step trip at minute 3-6, then 22 straight seated minutes (0 steps, HR=82)
    rows = []
    for i in range(28):
        st = 12 if i == 3 else (22 if i == 6 else 0)
        rows.append(
            ActivityMinuteRow(
                "dev1",
                base_ms + i * 60_000,
                "2026-12-17",
                st,
                82,
                None,
                36,
                0,
                1 if i % 4 == 0 else 0,
                None,
                1 if i % 3 == 0 else 0,
                1,
                "nas_ble",
                is_worn=1,
            )
        )
    store.upsert_activity_minutes(rows)

    # 21 minutes after the 34-step trip -> MUST already be AWAKE_SEDENTARY (not stuck on ACTIVE!)
    st_now = store.classify_band_activity_state("dev1", now_ms=base_ms + 28 * 60_000)
    assert st_now["state"] == "AWAKE_SEDENTARY"
    assert st_now["sedentary_minutes"] >= 15

    # DeskCoach with unlocked PC experiencing a 6-min reading pause (idleSec=359) at minute 30 -> MUST NOT reset or stamp lastSleepTs!
    coach = DeskCoach(tmp_path, sedentary_min=55, flow_max_min=70, cooldown_min=45)
    t0 = base_ms / 1000.0
    assert (
        coach.evaluate(
            {"state": "AWAKE_SEDENTARY", "sedentary_minutes": 10, "motion_ratio": 0.25, "hr_mean": 82.0},
            now_ts=t0,
            pc_presence={"active": True, "locked": False, "idleSec": 10},
            local_day="2026-12-17",
        )
        is None
    )
    anchor = coach.snapshot()["sedentaryStartTs"]
    assert anchor is not None

    # 6-min reading pause (idleSec=359, low wrist motion=0.05) -> timer preserved, lastSleepTs NOT stamped!
    assert (
        coach.evaluate(
            {"state": "AWAKE_SEDENTARY", "sedentary_minutes": 35, "motion_ratio": 0.05, "hr_mean": 72.0, "steps": 0, "kcal": 1},
            now_ts=t0 + 25 * 60,
            pc_presence={"active": False, "locked": False, "idleSec": 359},
            local_day="2026-12-17",
        )
        is None
    )
    snap_mid = coach.snapshot()
    assert snap_mid["sedentaryStartTs"] == anchor
    assert snap_mid.get("lastSleepTs") is None

    # At 56 min seated -> fires DeskCoach prompt reliably!
    fired = coach.evaluate(
        {"state": "AWAKE_SEDENTARY", "sedentary_minutes": 56, "motion_ratio": 0.2, "hr_mean": 82.0},
        now_ts=t0 + 56 * 60,
        pc_presence={"active": True, "locked": False, "idleSec": 30},
        local_day="2026-12-17",
    )
    assert fired is not None
    assert "久坐" in fired.title


def test_timeline_captures_guided_desk_breaks_and_in_desk_standup_bursts(tmp_path: Path) -> None:
    """Desk work timeline must split around guided Focus breaks and deterministic >=20-step stand-up bursts."""
    from datetime import datetime

    from miband_sync.config import Config
    from miband_sync.desk_coach import FocusSessionStore
    from miband_sync.mobile_bridge import build_day_activity_timeline

    tz = ZoneInfo("Asia/Shanghai")
    cfg = Config.from_env(tmp_path)
    store = HealthRawStore(cfg.raw_db_path)
    day_dt = datetime(2026, 12, 16, 0, 0, tzinfo=tz)

    # Continuous PC desk work from 19:00 to 21:00 (every 2 min)
    for m in range(0, 121, 2):
        ts = (day_dt.timestamp() + (19 * 60 + m) * 60)
        save_pc_presence(tmp_path, {"host": "PC", "active": True, "idleSec": 10, "locked": False, "app": "Code.exe"}, now_ts=ts)

    # Guided 2-min stretch break at 19:50..19:52 via FocusSessionStore
    brk_end_ts = day_dt.timestamp() + (19 * 60 + 52) * 60
    FocusSessionStore(tmp_path).record_break_done(
        active_score=74,
        walk_steps=18,
        walk_verified=True,
        step_audit="舒展✓ 绕臂✓ 走动✓ 静稳✓",
        now_ts=brk_end_ts,
        local_day="2026-12-16",
    )

    # Unlogged 35-step stand-up water trip at 20:30..20:32
    act_rows = []
    for m in range(120):
        ts_ms = int((day_dt.timestamp() + (19 * 60 + m) * 60) * 1000)
        st = 20 if m == 90 else (15 if m == 91 else 0)
        act_rows.append(
            ActivityMinuteRow(cfg.device_id, ts_ms, "2026-12-16", st, 80, None, 35, 0, 1 if st else 0, None, 1 if st else 0, 1, "nas_ble", is_worn=1)
        )
    store.upsert_activity_minutes(act_rows)

    tl = build_day_activity_timeline(store, cfg, date_str="2026-12-16")
    breaks = [s for s in tl["segments"] if s["kind"] == "desk_break"]
    desks = [s for s in tl["segments"] if s["kind"] == "desk_work"]
    assert len(breaks) == 2
    assert any("起身拉伸" in b["title"] and "74%" in b["title"] for b in breaks)
    assert any("久坐起身活动" in b["title"] and "35步" in b["title"] for b in breaks)
    # The 2-hour desk block is cleanly split into 3 desk_work slices around the 2 desk breaks!
    assert len(desks) == 3
    assert tl["summary"]["deskBreakCount"] == 2


def test_desk_coach_resets_after_pc_away_break_even_with_zero_wrist_steps(tmp_path: Path) -> None:
    """Reproduces 2026-12-17 08:35->09:12..09:21 (idle=526s)->09:34 false 58-min alert."""
    coach = DeskCoach(tmp_path, sedentary_min=55, flow_max_min=70, cooldown_min=45)
    t0 = 1_797_467_700.0  # 08:35

    # Sit at PC for 37 min (08:35..09:12)
    save_pc_presence(tmp_path, {"host": "PC", "idleSec": 10, "locked": False, "app": "chrome.exe"}, now_ts=t0)
    assert (
        coach.evaluate(
            {"state": "AWAKE_SEDENTARY", "sedentary_minutes": 10, "motion_ratio": 0.2, "hr_mean": 92.0},
            now_ts=t0,
            local_day="2026-12-17",
        )
        is None
    )

    # User steps away from PC for ~8.8 min (09:12..09:21, idle reaches 526s) and moves around indoors (steps=0, int=2)
    for m in range(1, 9):
        save_pc_presence(
            tmp_path,
            {"host": "PC", "idleSec": 45 + m * 60, "locked": False, "app": "Weixin.exe"},
            now_ts=t0 + (37 + m) * 60,
        )
    # User sits back down at 09:21:31 (t_ret = t0 + 46.5m)
    t_ret = t0 + 46 * 60 + 30
    save_pc_presence(tmp_path, {"host": "PC", "idleSec": 18, "locked": False, "app": "Weixin.exe"}, now_ts=t_ret + 18)

    # 12.5 minutes later (09:34, 59 min after 08:35!): DeskCoach MUST NOT fire a false 58-min alert!
    t_check = t_ret + 12.5 * 60
    save_pc_presence(tmp_path, {"host": "PC", "idleSec": 20, "locked": False, "app": "Weixin.exe"}, now_ts=t_check)
    alert_12m = coach.evaluate(
        {
            "state": "AWAKE_SEDENTARY",
            "sedentary_minutes": 59,  # band pedometer saw steps=0 -> tries to back-date to 08:35!
            "motion_ratio": 0.2,
            "hr_mean": 98.0,
            "last_active_ts": t0 + 41 * 60,  # 09:16 int=2 indoor movement
        },
        now_ts=t_check,
        local_day="2026-12-17",
    )
    assert alert_12m is None
    assert coach.current_seated_minutes(now_ts=t_check) <= 14

    # 56 minutes after sitting back down (10:17) -> NOW fires genuinely at ~56 min!
    t_due = t_ret + 56 * 60
    save_pc_presence(tmp_path, {"host": "PC", "idleSec": 15, "locked": False, "app": "chrome.exe"}, now_ts=t_due)
    alert_due = coach.evaluate(
        {"state": "AWAKE_SEDENTARY", "sedentary_minutes": 100, "motion_ratio": 0.2, "hr_mean": 95.0},
        now_ts=t_due,
        local_day="2026-12-17",
    )
    assert alert_due is not None
    assert 54 <= alert_due.seated_min <= 58


