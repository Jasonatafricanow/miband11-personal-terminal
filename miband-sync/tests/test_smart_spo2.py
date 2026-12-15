"""Tests for MiWear SpO2 protobuf codecs and SmartSpo2Scheduler rest-window logic."""

from __future__ import annotations

from pathlib import Path

from miband_sync.daemon import AutoPushCoordinator, AutoPushStateStore, SmartSpo2Scheduler
from miband_sync.xiaomi_proto import (
    CMD_TYPE_HEALTH,
    HEALTH_SUBTYPE_GET_SPO2,
    HEALTH_SUBTYPE_SET_SPO2,
    SPO2_MODE_ALL_DAY,
    SPO2_MODE_OFF,
    decode_command,
    decode_health_spo2,
    encode_health_get_spo2,
    encode_health_set_spo2,
)


def test_spo2_protobuf_encode_decode_roundtrip() -> None:
    get_pkt = encode_health_get_spo2()
    cmd_get = decode_command(get_pkt)
    assert cmd_get.cmd_type == CMD_TYPE_HEALTH
    assert cmd_get.subtype == HEALTH_SUBTYPE_GET_SPO2

    set_pkt = encode_health_set_spo2(
        SPO2_MODE_ALL_DAY,
        interval=90,
        all_day_capable=1,
        alarm_low_enabled=True,
        alarm_low_threshold=88,
    )
    cmd_set = decode_command(set_pkt)
    assert cmd_set.cmd_type == CMD_TYPE_HEALTH
    assert cmd_set.subtype == HEALTH_SUBTYPE_SET_SPO2
    assert cmd_set.health_bytes is not None

    cfg = decode_health_spo2(cmd_set.health_bytes)
    assert cfg == {
        "all_day_capable": 1,
        "mode": SPO2_MODE_ALL_DAY,
        "interval": 90,
        "alarm_low_enabled": True,
        "alarm_low_threshold": 88,
    }


def test_spo2_decode_real_band11_payload() -> None:
    # Real Mi Band 11 (4.100.161) GET_SPO2 response captured over SPP
    raw_health = bytes.fromhex("3a0c080110001800220408001000")
    cfg = decode_health_spo2(raw_health)
    assert cfg == {
        "all_day_capable": 1,
        "mode": SPO2_MODE_OFF,
        "interval": 0,
        "alarm_low_enabled": False,
        "alarm_low_threshold": 0,
    }


def test_smart_spo2_blocks_active_off_wrist_and_short_sedentary(tmp_path: Path) -> None:
    coord = AutoPushCoordinator(AutoPushStateStore(tmp_path / "state.json"))
    sched = SmartSpo2Scheduler(coord, awake_interval_sec=5400, window_sec=240)
    t0 = 1_800_000_000.0

    for bad_state in ("ACTIVE", "OFF_WRIST", "UNKNOWN"):
        ok, reason = sched.should_open_window({"state": bad_state, "sedentary_minutes": 40}, now_wall=t0)
        assert not ok and bad_state in reason

    ok, reason = sched.should_open_window(
        {"state": "AWAKE_SEDENTARY", "sedentary_minutes": 5, "steps": 0}, now_wall=t0
    )
    assert not ok and "sedentary_short" in reason

    ok, reason = sched.should_open_window(
        {"state": "AWAKE_SEDENTARY", "sedentary_minutes": 20, "steps": 12}, now_wall=t0
    )
    assert not ok and "recent_steps" in reason


def test_smart_spo2_pc_typing_defer_then_still_and_window_close(tmp_path: Path) -> None:
    coord = AutoPushCoordinator(AutoPushStateStore(tmp_path / "state.json"))
    sched = SmartSpo2Scheduler(
        coord,
        awake_interval_sec=5400,
        window_sec=240,
        pc_idle_prefer_sec=20,
        pc_busy_grace_sec=1200,
    )
    t0 = 1_800_000_000.0
    binfo = {"state": "AWAKE_SEDENTARY", "sedentary_minutes": 25, "steps": 0}

    # Actively typing on PC -> defers briefly to wait for natural still moment
    ok, reason = sched.should_open_window(binfo, {"idleSec": 3, "locked": False}, now_wall=t0)
    assert not ok and "pc_typing" in reason

    # User stops typing for 25s (reading/watching) -> opens immediately
    ok, reason = sched.should_open_window(binfo, {"idleSec": 25, "locked": False}, now_wall=t0 + 60)
    assert ok and "sedentary_pc_still" in reason

    sched.mark_opened(now_wall=t0 + 60)
    assert sched.window_open
    assert not sched.should_close_window(now_wall=t0 + 299)
    assert sched.should_close_window(now_wall=t0 + 300)

    sched.mark_closed(now_wall=t0 + 300, count_as_done=True)
    assert not sched.window_open

    # Cooldown enforces 90m before next awake window
    ok, reason = sched.should_open_window(binfo, {"idleSec": 60, "locked": False}, now_wall=t0 + 300 + 3000)
    assert not ok and "cooldown" in reason

    # After 90m + 20m busy grace, opens even if still typing
    ok, reason = sched.should_open_window(
        binfo, {"idleSec": 2, "locked": False}, now_wall=t0 + 300 + 5400 + 1205
    )
    assert ok and reason == "sedentary_grace"


def test_smart_spo2_sleep_interval_and_recent_manual_reading_skip(tmp_path: Path) -> None:
    coord = AutoPushCoordinator(AutoPushStateStore(tmp_path / "state.json"))
    sched = SmartSpo2Scheduler(coord, awake_interval_sec=5400, sleep_interval_sec=10800, window_sec=240)
    t0 = 1_800_000_000.0

    # Manual SpO2 measured 10 minutes ago -> skips redundant open
    ok, reason = sched.should_open_window(
        {"state": "AWAKE_SEDENTARY", "sedentary_minutes": 30, "steps": 0},
        None,
        latest_spo2_ts_ms=int((t0 - 600) * 1000),
        now_wall=t0,
    )
    assert not ok and "cooldown" in reason

    # Sleep mode uses 3h interval (10800s)
    sched.mark_closed(now_wall=t0, count_as_done=True)
    ok, _ = sched.should_open_window({"state": "SLEEP"}, None, now_wall=t0 + 7200)
    assert not ok
    ok, reason = sched.should_open_window({"state": "SLEEP"}, None, now_wall=t0 + 10805)
    assert ok and reason == "sleep_rest"


def test_smart_spo2_recovery_close_persists_across_restart(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    coord1 = AutoPushCoordinator(AutoPushStateStore(state_file))
    sched1 = SmartSpo2Scheduler(coord1, window_sec=240)
    sched1.mark_opened(now_wall=1_800_000_000.0)
    assert sched1.needs_recovery_close()

    # Simulate daemon restart / reconnect reading persisted state from disk
    coord2 = AutoPushCoordinator(AutoPushStateStore(state_file))
    sched2 = SmartSpo2Scheduler(coord2, window_sec=240)
    assert sched2.needs_recovery_close()
    sched2.mark_closed(now_wall=1_800_000_050.0, count_as_done=False)
    assert not sched2.needs_recovery_close()
    assert sched2.last_done_at == 0.0
