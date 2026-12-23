"""Tests for MiWear SpO2 protobuf codecs and SmartSpo2Scheduler rest-window logic."""

from __future__ import annotations

from pathlib import Path

import pytest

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


def test_smart_spo2_defaults_and_save_preserves_sibling_meta(tmp_path: Path) -> None:
    coord = AutoPushCoordinator(AutoPushStateStore(tmp_path / "state.json"))
    coord.set_meta_section(SmartSpo2Scheduler.META_KEY, {"lastRecoveryCloseAt": 12345.0})
    sched = SmartSpo2Scheduler(coord)
    assert sched.awake_interval_sec == 10800.0
    assert sched.sleep_interval_sec == 9000.0
    assert sched.elevated_awake_interval_sec == 3600.0
    assert sched.elevated_sleep_interval_sec == 2700.0

    sched.mark_opened(now_wall=1_800_000_000.0)
    sched.mark_closed(now_wall=1_800_000_240.0)
    meta = coord.get_meta_section(SmartSpo2Scheduler.META_KEY)
    assert meta["lastRecoveryCloseAt"] == 12345.0
    assert len(meta["windowHistory"]) == 1


def test_smart_spo2_low_spo2_15min_retest_no_infinite_loop_and_motion_gate(tmp_path: Path) -> None:
    coord = AutoPushCoordinator(AutoPushStateStore(tmp_path / "state.json"))
    sched = SmartSpo2Scheduler(coord)
    t0 = 1_800_000_000.0
    binfo = {"state": "AWAKE_SEDENTARY", "sedentary_minutes": 25, "steps": 0}

    # Normal reading 20 min ago -> blocked by 3h normal cooldown
    ok, reason = sched.should_open_window(
        binfo,
        None,
        latest_spo2_ts_ms=int((t0 - 1200) * 1000),
        latest_spo2_value=97,
        latest_spo2_resting=True,
        now_wall=t0,
    )
    assert not ok and "cooldown" in reason

    # Non-resting motion artifact (92% while walking) -> must NOT trigger 15m retest
    ok, reason = sched.should_open_window(
        binfo,
        None,
        latest_spo2_ts_ms=int((t0 - 1000) * 1000),
        latest_spo2_value=92,
        latest_spo2_resting=False,
        now_wall=t0,
    )
    assert not ok and "cooldown" in reason

    # Resting 93% 10 min ago -> still inside 15m retest cooldown
    low_ts_ms = int((t0 - 600) * 1000)
    ok, reason = sched.should_open_window(
        binfo,
        None,
        latest_spo2_ts_ms=low_ts_ms,
        latest_spo2_value=93,
        latest_spo2_resting=True,
        now_wall=t0,
    )
    assert not ok and "cooldown" in reason

    # Resting 93% 16 min ago -> triggers ONE 15m confirmation retest
    t_ret = t0 + 360.0
    ok, reason = sched.should_open_window(
        binfo,
        None,
        latest_spo2_ts_ms=low_ts_ms,
        latest_spo2_value=93,
        latest_spo2_resting=True,
        now_wall=t_ret,
    )
    assert ok and reason == "low_spo2_retest(93%)"

    # Mark retest opened & closed WITHOUT any new sample arriving -> MUST NOT loop on same low_ts_ms!
    sched.mark_opened(now_wall=t_ret, retest_for_ts_ms=low_ts_ms)
    sched.mark_closed(now_wall=t_ret + 240.0, count_as_done=True)
    ok2, reason2 = sched.should_open_window(
        binfo,
        None,
        latest_spo2_ts_ms=low_ts_ms,
        latest_spo2_value=93,
        latest_spo2_resting=True,
        now_wall=t_ret + 240.0 + 1000.0,
    )
    assert not ok2 and "cooldown" in reason2


def test_smart_spo2_manual_sick_mode_and_expiry(tmp_path: Path) -> None:
    coord = AutoPushCoordinator(AutoPushStateStore(tmp_path / "state.json"))
    sched = SmartSpo2Scheduler(coord)
    t0 = 1_800_000_000.0

    snap = sched.set_manual_sick_mode(True, duration_hours=24.0, note="fever", now_wall=t0)
    assert snap["tier"] == "elevated"
    assert snap["mode"] == "sick_manual"
    assert snap["effectiveSleepIntervalSec"] == 2700
    assert snap["effectiveAwakeIntervalSec"] == 3600

    sched.mark_closed(now_wall=t0, count_as_done=True)
    # Sleep after 46m -> opens in sick_manual tier
    ok, reason = sched.should_open_window({"state": "SLEEP"}, None, now_wall=t0 + 2760.0)
    assert ok and reason == "sleep_rest_sick_manual"

    # After 24h expiry -> reverts cleanly to normal 2.5h sleep interval
    t_exp = t0 + 24.0 * 3600.0 + 10.0
    sched.mark_closed(now_wall=t_exp, count_as_done=True)
    assert sched.active_tier(now_wall=t_exp) == ("normal", "normal")
    ok_short, _ = sched.should_open_window({"state": "SLEEP"}, None, now_wall=t_exp + 3000.0)
    assert not ok_short
    ok_norm, reason_norm = sched.should_open_window({"state": "SLEEP"}, None, now_wall=t_exp + 9050.0)
    assert ok_norm and reason_norm == "sleep_rest"


def test_detect_low_spo2_status_anti_artifact_and_confirmation() -> None:
    from miband_sync.smart_spo2 import detect_low_spo2_status

    now = 1_800_000_000.0
    # Two readings only 2 min apart (same compressed wrist posture) must NOT self-confirm
    same_win = [
        {"tsMs": int((now - 60) * 1000), "spo2": 93, "resting": True},
        {"tsMs": int((now - 180) * 1000), "spo2": 93, "resting": True},
    ]
    st0 = detect_low_spo2_status(same_win, now_ts=now)
    assert st0["pendingConfirmation"] is True
    assert st0["confirmedLow"] is False

    # Two readings 16 min apart <= 94% -> CONFIRMED hypoxemia
    spaced = [
        {"tsMs": int((now - 60) * 1000), "spo2": 92, "resting": True},
        {"tsMs": int((now - 1020) * 1000), "spo2": 93, "resting": True},
    ]
    st1 = detect_low_spo2_status(spaced, now_ts=now)
    assert st1["confirmedLow"] is True
    assert st1["confirmReason"] == "consecutive_low_spo2"

    # Follow-up reading recovers to 97% -> clears pending & confirmed immediately
    recovered = [
        {"tsMs": int((now - 30) * 1000), "spo2": 97, "resting": True},
        {"tsMs": int((now - 960) * 1000), "spo2": 93, "resting": True},
    ]
    st2 = detect_low_spo2_status(recovered, now_ts=now)
    assert st2["pendingConfirmation"] is False
    assert st2["confirmedLow"] is False

    # Severe <= 91% resting reading confirms immediately
    severe = [{"tsMs": int((now - 120) * 1000), "spo2": 90, "resting": True}]
    st3 = detect_low_spo2_status(severe, now_ts=now)
    assert st3["confirmedLow"] is True
    assert st3["confirmReason"] == "severe_low_spo2"


def test_mobile_spo2_step_no_false_stuck_guard_after_15m_retest_and_catches_runaway(tmp_path: Path) -> None:
    from datetime import datetime

    from miband_sync.config import Config
    from miband_sync.raw_store import ActivityMinuteRow, HealthRawStore
    from miband_sync.smart_spo2 import evaluate_mobile_spo2_step

    cfg = Config.from_env(tmp_path)
    store = HealthRawStore(cfg.raw_db_path)
    coord = AutoPushCoordinator(AutoPushStateStore(cfg.data_dir / "auto_push_state.json"))
    sched = SmartSpo2Scheduler(coord)

    t0 = 1_800_000_000.0
    ld = datetime.fromtimestamp(t0, tz=cfg.tzinfo).strftime("%Y-%m-%d")

    # 1. Legitimate normal window [t0, t0+240] yielded 93% at t0+210,
    #    followed by 15m retest [t0+1140, t0+1380] yielding 97% at t0+1260.
    sched.mark_opened(now_wall=t0)
    sched.mark_closed(now_wall=t0 + 240.0)
    sched.mark_opened(now_wall=t0 + 1140.0, retest_for_ts_ms=int((t0 + 210.0) * 1000))
    sched.mark_closed(now_wall=t0 + 1380.0)
    store.upsert_activity_minutes(
        [
            ActivityMinuteRow(cfg.device_id, int((t0 + 210) * 1000), ld, 0, 74, 93, 30, 0, 0, None, 1, 1, "spp", is_worn=1),
            ActivityMinuteRow(cfg.device_id, int((t0 + 1260) * 1000), ld, 0, 72, 97, 28, 0, 0, None, 1, 1, "spp", is_worn=1),
        ]
    )

    # Evaluate at t0+1685 (both samples are inside 25m lookback AND since_last_done=305s >= 300s!)
    cmds, snap = evaluate_mobile_spo2_step(
        store,
        cfg,
        coord,
        {"state": "AWAKE_SEDENTARY", "sedentary_minutes": 30, "steps": 0},
        None,
        now_ts=t0 + 1685.0,
    )
    assert not any(c.get("reason") == "stuck_all_day_guard" for c in cmds)
    assert snap["tier"] == "normal"
    assert snap["confirmedLowSpo2"] is False

    # 2. Now band truly gets stuck in ALL_DAY mode and emits 2 unscheduled samples at t0+1860 & t0+2460
    store.upsert_activity_minutes(
        [
            ActivityMinuteRow(cfg.device_id, int((t0 + 1860) * 1000), ld, 0, 74, 96, 30, 0, 0, None, 1, 1, "spp", is_worn=1),
            ActivityMinuteRow(cfg.device_id, int((t0 + 2460) * 1000), ld, 0, 74, 96, 30, 0, 0, None, 1, 1, "spp", is_worn=1),
        ]
    )
    cmds_runaway, _ = evaluate_mobile_spo2_step(
        store,
        cfg,
        coord,
        {"state": "AWAKE_SEDENTARY", "sedentary_minutes": 30, "steps": 0},
        None,
        now_ts=t0 + 2520.0,
    )
    assert any(c.get("mode") == 0 and c.get("reason") == "stuck_all_day_guard" for c in cmds_runaway)


def test_zero_drain_physiological_vigilance_auto_escalation_and_healthy_recovery(tmp_path: Path) -> None:
    from datetime import datetime, timedelta

    from miband_sync.config import Config
    from miband_sync.raw_store import ActivityMinuteRow, HealthRawStore, SleepSessionRow
    from miband_sync.smart_spo2 import evaluate_physiological_vigilance, set_spo2_manual_mode

    cfg = Config.from_env(tmp_path)
    store = HealthRawStore(cfg.raw_db_path)
    coord = AutoPushCoordinator(AutoPushStateStore(cfg.data_dir / "auto_push_state.json"))
    sched = SmartSpo2Scheduler(coord)

    # Seed 5 healthy baseline nights (HR ~62 bpm, HRV ~56 ms) + Day 6 febrile night (HR 71 bpm, HRV 34 ms)
    base_day = datetime(2026, 12, 10, 7, 0, tzinfo=cfg.tzinfo)
    sleep_rows: list[SleepSessionRow] = []
    act_rows: list[ActivityMinuteRow] = []
    specs = [
        (0, 62, 58),
        (1, 61, 55),
        (2, 63, 57),
        (3, 62, 54),
        (4, 62, 56),
        (5, 71, 34),  # Febrile night: +9 bpm HR & strongly suppressed HRV!
    ]
    for offset_d, hr_val, hrv_val in specs:
        wk_dt = base_day + timedelta(days=offset_d)
        st_dt = wk_dt - timedelta(hours=6)
        wd = wk_dt.strftime("%Y-%m-%d")
        st_ms = int(st_dt.timestamp() * 1000)
        wk_ms = int(wk_dt.timestamp() * 1000)
        sleep_rows.append(
            SleepSessionRow(
                device_id=cfg.device_id,
                start_ts_ms=st_ms,
                wakeup_ts_ms=wk_ms,
                into_bed_ts_ms=st_ms,
                wake_date=wd,
                is_awake=1,
                total_min=360,
                deep_min=70,
                light_min=220,
                rem_min=65,
                awake_min=5,
                hrv_avg=hrv_val,
                source="algo_calibrated",
            )
        )
        for m in range(0, 120, 2):
            ts_m = st_ms + m * 60_000
            act_rows.append(
                ActivityMinuteRow(
                    cfg.device_id, ts_m, wd, 0, hr_val, None, 20, 0, 0, None, 1, 1, "spp", is_worn=1
                )
            )
    store.upsert_sleep_sessions(sleep_rows)
    store.upsert_activity_minutes(act_rows)

    now_sick = (base_day + timedelta(days=5, hours=3)).timestamp()
    snap = evaluate_physiological_vigilance(store, cfg, sched, now_ts=now_sick, force=True)
    assert snap["tier"] == "elevated"
    assert snap["mode"] == "elevated_auto"
    assert "sleep_hr_elevated" in snap["reasons"]
    assert "hrv_suppressed" in snap["reasons"]
    assert snap["effectiveSleepIntervalSec"] == 2700
    # Hold expiry must be anchored to evidence_ts + 36h (NOT drifting forward!)
    expected_until = (base_day + timedelta(days=5)).timestamp() + 36.0 * 3600.0
    assert abs(float(snap["untilEpoch"]) - expected_until) < 5.0

    # Manual override to normal clears auto & snoozes re-triggering for 12h
    res_norm = set_spo2_manual_mode(store, cfg, mode="normal", now_ts=now_sick + 60.0)
    assert res_norm["ok"] is True
    assert res_norm["scheduler"]["mode"] == "normal"

    # Mode="auto" removes snooze and immediately re-detects the elevated physiology
    res_auto = set_spo2_manual_mode(store, cfg, mode="auto", now_ts=now_sick + 120.0)
    assert res_auto["ok"] is True
    assert res_auto["scheduler"]["mode"] == "elevated_auto"

    # Now add Day 7 full healthy sleep (360m, HR 62, HRV 57) -> early healthy-night recovery!
    wk7 = base_day + timedelta(days=6)
    st7 = wk7 - timedelta(hours=6)
    wd7 = wk7.strftime("%Y-%m-%d")
    store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id=cfg.device_id,
                start_ts_ms=int(st7.timestamp() * 1000),
                wakeup_ts_ms=int(wk7.timestamp() * 1000),
                into_bed_ts_ms=int(st7.timestamp() * 1000),
                wake_date=wd7,
                is_awake=1,
                total_min=360,
                deep_min=75,
                light_min=215,
                rem_min=65,
                awake_min=5,
                hrv_avg=57,
                source="algo_calibrated",
            )
        ]
    )
    store.upsert_activity_minutes(
        [
            ActivityMinuteRow(
                cfg.device_id,
                int(st7.timestamp() * 1000) + m * 60_000,
                wd7,
                0,
                62,
                None,
                20,
                0,
                0,
                None,
                1,
                1,
                "spp",
                is_worn=1,
            )
            for m in range(0, 120, 2)
        ]
    )
    coord_reload = AutoPushCoordinator(AutoPushStateStore(cfg.data_dir / "auto_push_state.json"))
    sched_reload = SmartSpo2Scheduler(coord_reload)
    now_rec = (wk7 + timedelta(hours=2)).timestamp()
    snap_rec = evaluate_physiological_vigilance(store, cfg, sched_reload, now_ts=now_rec, force=True)
    assert snap_rec["tier"] == "normal"
    assert snap_rec["mode"] == "normal"


def test_nocturnal_rr_elevation_and_cache(tmp_path: Path, monkeypatch: object) -> None:
    from datetime import datetime, timedelta

    from miband_sync import smart_spo2 as _ss
    from miband_sync.config import Config
    from miband_sync.raw_store import ActivityMinuteRow, HealthRawStore, SleepSessionRow

    cfg = Config.from_env(tmp_path)
    (cfg.data_dir / "raw_bin").mkdir(parents=True, exist_ok=True)
    store = HealthRawStore(cfg.raw_db_path)
    coord = AutoPushCoordinator(AutoPushStateStore(cfg.data_dir / "auto_push_state.json"))
    sched = SmartSpo2Scheduler(coord)

    base_day = datetime(2026, 12, 10, 7, 0, tzinfo=cfg.tzinfo)
    rr_by_start: dict[int, float] = {}
    calls = {"n": 0}

    # 4 healthy baseline nights (RR 11.6, HR 62) + 1 sick night (RR 14.2 = +2.6, HR 69 = +7)
    for offset_d, hr_v, rr_v in [(0, 62, 11.5), (1, 61, 11.7), (2, 63, 11.6), (3, 62, 11.8), (4, 69, 14.2)]:
        wk_dt = base_day + timedelta(days=offset_d)
        st_dt = wk_dt - timedelta(hours=6)
        wd = wk_dt.strftime("%Y-%m-%d")
        st_ms, wk_ms = int(st_dt.timestamp() * 1000), int(wk_dt.timestamp() * 1000)
        rr_by_start[st_ms] = rr_v
        store.upsert_sleep_sessions(
            [
                SleepSessionRow(
                    device_id=cfg.device_id,
                    start_ts_ms=st_ms,
                    wakeup_ts_ms=wk_ms,
                    into_bed_ts_ms=st_ms,
                    wake_date=wd,
                    is_awake=1,
                    total_min=360,
                    deep_min=70,
                    light_min=220,
                    rem_min=65,
                    awake_min=5,
                    hrv_avg=55,
                    source="algo_calibrated",
                )
            ]
        )
        store.upsert_activity_minutes(
            [
                ActivityMinuteRow(
                    cfg.device_id, st_ms + m * 60_000, wd, 0, hr_v, None, 20, 0, 0, None, 1, 1, "spp", is_worn=1
                )
                for m in range(0, 120, 2)
            ]
        )

    def _fake_v6(_raw_dir: Path, st_ms: int, _wk_ms: int) -> dict:
        calls["n"] += 1
        rr_v = rr_by_start.get(st_ms, 12.0)
        smin = st_ms // 60_000
        return {"ibiByMin": {smin + i: {"sqi": 0.9, "respRateBpm": rr_v} for i in range(40)}}

    monkeypatch.setattr(_ss, "load_v6_highfreq_for_window", _fake_v6)  # type: ignore[attr-defined]
    now_t = (base_day + timedelta(days=4, hours=2)).timestamp()
    snap = _ss.evaluate_physiological_vigilance(store, cfg, sched, now_ts=now_t, force=True)
    assert snap["mode"] == "elevated_auto"
    assert "nocturnal_rr_elevated" in snap["reasons"]
    assert "sleep_hr_elevated" in snap["reasons"]
    assert calls["n"] == 5

    # Second eval within 30m must hit spo2_rr_cache.json with ZERO v6 rescans!
    _ss.evaluate_physiological_vigilance(store, cfg, sched, now_ts=now_t + 60.0, force=True)
    assert calls["n"] == 5


def test_single_phys_trigger_stays_normal_and_severe_spo2_overrides_snooze(tmp_path: Path) -> None:
    from datetime import datetime, timedelta

    from miband_sync.config import Config
    from miband_sync.raw_store import ActivityMinuteRow, HealthRawStore, SleepSessionRow
    from miband_sync.smart_spo2 import evaluate_physiological_vigilance, set_spo2_manual_mode

    cfg = Config.from_env(tmp_path)
    store = HealthRawStore(cfg.raw_db_path)
    coord = AutoPushCoordinator(AutoPushStateStore(cfg.data_dir / "auto_push_state.json"))
    sched = SmartSpo2Scheduler(coord)

    # 5 normal nights + 1 night with ONLY elevated HR (+7 bpm) while HRV stays healthy -> 1 signal stays NORMAL!
    base_day = datetime(2026, 12, 10, 7, 0, tzinfo=cfg.tzinfo)
    for offset_d, hr_v in [(0, 62), (1, 61), (2, 63), (3, 62), (4, 62), (5, 69)]:
        wk_dt = base_day + timedelta(days=offset_d)
        st_dt = wk_dt - timedelta(hours=6)
        wd = wk_dt.strftime("%Y-%m-%d")
        st_ms, wk_ms = int(st_dt.timestamp() * 1000), int(wk_dt.timestamp() * 1000)
        store.upsert_sleep_sessions(
            [
                SleepSessionRow(
                    device_id=cfg.device_id,
                    start_ts_ms=st_ms,
                    wakeup_ts_ms=wk_ms,
                    into_bed_ts_ms=st_ms,
                    wake_date=wd,
                    is_awake=1,
                    total_min=360,
                    deep_min=70,
                    light_min=220,
                    rem_min=65,
                    awake_min=5,
                    hrv_avg=56,
                    source="algo_calibrated",
                )
            ]
        )
        store.upsert_activity_minutes(
            [
                ActivityMinuteRow(
                    cfg.device_id, st_ms + m * 60_000, wd, 0, hr_v, None, 20, 0, 0, None, 1, 1, "spp", is_worn=1
                )
                for m in range(0, 120, 2)
            ]
        )

    now_t = (base_day + timedelta(days=5, hours=2)).timestamp()
    snap1 = evaluate_physiological_vigilance(store, cfg, sched, now_ts=now_t, force=True)
    assert snap1["mode"] == "normal"
    assert snap1["signals"]["physTriggerCount"] == 1

    # Add ONE resting 93% SpO2 reading -> 1 phys trigger + 1 low SpO2 escalates to elevated_auto!
    wd_now = datetime.fromtimestamp(now_t, tz=cfg.tzinfo).strftime("%Y-%m-%d")
    store.upsert_activity_minutes(
        [
            ActivityMinuteRow(
                cfg.device_id, int((now_t - 600) * 1000), wd_now, 0, 74, 93, 25, 0, 0, None, 1, 1, "spp", is_worn=1
            )
        ]
    )
    snap2 = evaluate_physiological_vigilance(store, cfg, sched, now_ts=now_t, force=True)
    assert snap2["mode"] == "elevated_auto"
    assert "low_spo2_with_phys_signal" in snap2["reasons"]

    # User manually forces normal (12h auto snooze), then a severe 90% resting SpO2 lands -> MUST override snooze!
    set_spo2_manual_mode(store, cfg, mode="normal", now_ts=now_t + 30.0)
    store.upsert_activity_minutes(
        [
            ActivityMinuteRow(
                cfg.device_id, int((now_t + 120) * 1000), wd_now, 0, 78, 90, 25, 0, 0, None, 1, 1, "spp", is_worn=1
            )
        ]
    )
    coord2 = AutoPushCoordinator(AutoPushStateStore(cfg.data_dir / "auto_push_state.json"))
    sched2 = SmartSpo2Scheduler(coord2)
    snap3 = evaluate_physiological_vigilance(store, cfg, sched2, now_ts=now_t + 180.0, force=False)
    assert snap3["mode"] == "elevated_auto"
    assert snap3["confirmedLowSpo2"] is True
    assert "consecutive_low_spo2" in snap3["reasons"]


def test_web_console_spo2_mode_and_status_endpoints(tmp_path: Path) -> None:
    import json as _json
    import threading
    import urllib.error
    import urllib.request
    from dataclasses import replace
    from http.server import ThreadingHTTPServer

    from miband_sync.config import Config
    from miband_sync.raw_store import HealthRawStore
    from miband_sync.web_console import make_console_handler

    cfg = replace(Config.from_env(tmp_path), ingest_token="tok-spo2-test")
    store = HealthRawStore(cfg.raw_db_path)
    base_handler = make_console_handler(cfg, store)

    class _RemoteHandler(base_handler):  # type: ignore[misc,valid-type]
        def _is_loopback_client(self) -> bool:
            return False

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _RemoteHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{port}"
        # 1. Unauthorized GET must fail 401
        with pytest.raises(urllib.error.HTTPError) as exc_401:
            urllib.request.urlopen(f"{base}/api/mobile/spo2/status", timeout=3)
        assert exc_401.value.code == 401
        assert len(exc_401.value.read()) > 0

        hdr = {"Authorization": "Bearer tok-spo2-test", "Content-Type": "application/json"}
        # 2. Authorized POST mode=sick
        req = urllib.request.Request(
            f"{base}/api/mobile/spo2/mode",
            data=_json.dumps({"mode": "sick", "hours": 36, "note": "sore throat"}).encode("utf-8"),
            headers=hdr,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            body = _json.loads(resp.read().decode("utf-8"))
        assert body["ok"] is True
        assert body["scheduler"]["mode"] == "sick_manual"
        assert body["scheduler"]["effectiveSleepIntervalSec"] == 2700

        # 3. Authorized GET status confirms sick_manual
        req_get = urllib.request.Request(f"{base}/api/mobile/spo2/status", headers=hdr, method="GET")
        with urllib.request.urlopen(req_get, timeout=3) as resp:
            st = _json.loads(resp.read().decode("utf-8"))
        assert st["ok"] is True
        assert st["scheduler"]["mode"] == "sick_manual"
        assert st["scheduler"]["manualNote"] == "sore throat"

        # 4. Authorized POST mode=normal clears back to normal
        req_off = urllib.request.Request(
            f"{base}/api/mobile/spo2/mode",
            data=_json.dumps({"mode": "normal"}).encode("utf-8"),
            headers=hdr,
            method="POST",
        )
        with urllib.request.urlopen(req_off, timeout=3) as resp:
            body_off = _json.loads(resp.read().decode("utf-8"))
        assert body_off["ok"] is True
        assert body_off["scheduler"]["mode"] == "normal"

        # 5. Reject NaN / negative / boolean hours (400)
        for bad_hours in ("NaN", "Infinity", -5, 0, True):
            req_bad = urllib.request.Request(
                f"{base}/api/mobile/spo2/mode",
                data=_json.dumps({"mode": "sick", "hours": bad_hours}).encode("utf-8"),
                headers=hdr,
                method="POST",
            )
            with pytest.raises(urllib.error.HTTPError) as exc_400:
                urllib.request.urlopen(req_bad, timeout=3)
            assert exc_400.value.code == 400
            assert len(exc_400.value.read()) > 0
    finally:
        srv.shutdown()
        srv.server_close()


def test_c1_concurrent_coordinator_and_vigilance_never_clobber_window_open_or_sick(tmp_path: Path) -> None:
    import threading

    from miband_sync.config import Config
    from miband_sync.smart_spo2 import get_spo2_scheduler_readonly_summary

    cfg = Config.from_env(tmp_path)
    st_path = cfg.data_dir / "auto_push_state.json"

    # Thread A loads coordinator before Thread B opens a SpO2 window & enables sick mode
    coord_a = AutoPushCoordinator(AutoPushStateStore(st_path))
    sched_a = SmartSpo2Scheduler(coord_a)

    coord_b = AutoPushCoordinator(AutoPushStateStore(st_path))
    sched_b = SmartSpo2Scheduler(coord_b)
    t0 = 1_800_000_000.0
    sched_b.mark_opened(now_wall=t0)
    sched_b.set_manual_sick_mode(True, duration_hours=24.0, note="chills", now_wall=t0)

    # Thread A now performs stale-holder writes (`arm_mobile_auto_close`, `mark_synced`, `update_vigilance_state`)
    coord_a.arm_mobile_auto_close("com.jason.healthband", now_wall=t0 + 5.0)
    coord_a.mark_synced("com.jason.healthband", "abc123")
    sched_a.update_vigilance_state(
        reasons=[],
        elevated_until=None,
        evidence_ts=None,
        confirmed_low_spo2=False,
        confirmed_low_summary="",
        last_signals={},
        now_wall=t0 + 6.0,
    )

    # Verify disk STILL has windowOpen=True AND sick_manual (zero clobber!)
    sched_verify = SmartSpo2Scheduler(AutoPushCoordinator(AutoPushStateStore(st_path)))
    assert sched_verify.window_open is True
    assert sched_verify.active_tier(now_wall=t0 + 10.0) == ("elevated", "sick_manual")
    assert sched_verify.manual_sick_note == "chills"

    # Verify readonly summary exposes NO private note/signals and writes nothing
    ro = get_spo2_scheduler_readonly_summary(cfg, now_ts=t0 + 10.0)
    assert ro["mode"] == "sick_manual"
    assert ro["windowOpen"] is True
    assert "manualNote" not in ro and "signals" not in ro

    # Parallel multi-thread stress write check (no tmp collision / no JSON corruption)
    errors: list[Exception] = []

    def _worker(idx: int) -> None:
        try:
            c = AutoPushCoordinator(AutoPushStateStore(st_path))
            for k in range(15):
                c.update_meta_section("stress", {f"w{idx}": k})
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert not errors


def test_m1_m2_m3_m4_adversarial_regressions(tmp_path: Path, monkeypatch: object) -> None:
    from datetime import datetime, timedelta

    from miband_sync import smart_spo2 as _ss
    from miband_sync.config import Config
    from miband_sync.raw_store import ActivityMinuteRow, HealthRawStore, SleepSessionRow

    cfg = Config.from_env(tmp_path)
    (cfg.data_dir / "raw_bin").mkdir(parents=True, exist_ok=True)
    store = HealthRawStore(cfg.raw_db_path)
    coord = AutoPushCoordinator(AutoPushStateStore(cfg.data_dir / "auto_push_state.json"))
    sched = SmartSpo2Scheduler(coord)

    t0 = 1_800_000_000.0
    ld = datetime.fromtimestamp(t0, tz=cfg.tzinfo).strftime("%Y-%m-%d")

    # M1a: Delayed offline close (2 hours late) caps windowHistory to 270s so runaway ALL_DAY is caught!
    sched.mark_opened(now_wall=t0)
    sched.mark_closed(now_wall=t0 + 7200.0)
    assert sched.window_history[-1][1] <= t0 + 270.1
    store.upsert_activity_minutes(
        [
            ActivityMinuteRow(cfg.device_id, int((t0 + 6600) * 1000), ld, 0, 74, 96, 30, 0, 0, None, 1, 1, "spp", is_worn=1),
            ActivityMinuteRow(cfg.device_id, int((t0 + 7200) * 1000), ld, 0, 74, 96, 30, 0, 0, None, 1, 1, "spp", is_worn=1),
        ]
    )
    cmds_m1, _ = _ss.evaluate_mobile_spo2_step(
        store,
        cfg,
        coord,
        {"state": "AWAKE_SEDENTARY", "sedentary_minutes": 30, "steps": 0},
        None,
        now_ts=t0 + 7550.0,
    )
    assert any(c.get("reason") == "stuck_all_day_guard" for c in cmds_m1)

    # M1b: 2 authorized samples in normal window + 1 authorized sample in 15m retest (3 total, 0 unscheduled) -> NO false guard!
    cfg2 = Config.from_env(tmp_path / "m1b")
    store2 = HealthRawStore(cfg2.raw_db_path)
    coord2 = AutoPushCoordinator(AutoPushStateStore(cfg2.data_dir / "auto_push_state.json"))
    sched2 = SmartSpo2Scheduler(coord2)
    sched2.mark_opened(now_wall=t0)
    sched2.mark_closed(now_wall=t0 + 240.0)
    sched2.mark_opened(now_wall=t0 + 1140.0, retest_for_ts_ms=int((t0 + 200) * 1000))
    sched2.mark_closed(now_wall=t0 + 1380.0)
    store2.upsert_activity_minutes(
        [
            ActivityMinuteRow(cfg2.device_id, int((t0 + 140) * 1000), ld, 0, 74, 93, 30, 0, 0, None, 1, 1, "spp", is_worn=1),
            ActivityMinuteRow(cfg2.device_id, int((t0 + 200) * 1000), ld, 0, 74, 93, 30, 0, 0, None, 1, 1, "spp", is_worn=1),
            ActivityMinuteRow(cfg2.device_id, int((t0 + 1260) * 1000), ld, 0, 72, 97, 28, 0, 0, None, 1, 1, "spp", is_worn=1),
        ]
    )
    cmds_m1b, _ = _ss.evaluate_mobile_spo2_step(
        store2,
        cfg2,
        coord2,
        {"state": "AWAKE_SEDENTARY", "sedentary_minutes": 30, "steps": 0},
        None,
        now_ts=t0 + 1700.0,
    )
    assert not any(c.get("reason") == "stuck_all_day_guard" for c in cmds_m1b)

    # M2: Normal 98% arriving <15m after a 93% eval must IMMEDIATELY cancel pending retest (no bogus retest!)
    cfg3 = Config.from_env(tmp_path / "m2")
    store3 = HealthRawStore(cfg3.raw_db_path)
    coord3 = AutoPushCoordinator(AutoPushStateStore(cfg3.data_dir / "auto_push_state.json"))
    store3.upsert_activity_minutes(
        [ActivityMinuteRow(cfg3.device_id, int(t0 * 1000), ld, 0, 72, 93, 25, 0, 0, None, 1, 1, "spp", is_worn=1)]
    )
    _ss.evaluate_mobile_spo2_step(
        store3, cfg3, coord3, {"state": "AWAKE_SEDENTARY", "sedentary_minutes": 30, "steps": 0}, None, now_ts=t0 + 120.0
    )
    # Normal 98% arrives at t0 + 480
    store3.upsert_activity_minutes(
        [ActivityMinuteRow(cfg3.device_id, int((t0 + 480) * 1000), ld, 0, 72, 98, 25, 0, 0, None, 1, 1, "spp", is_worn=1)]
    )
    cmds_m2, snap_m2 = _ss.evaluate_mobile_spo2_step(
        store3, cfg3, coord3, {"state": "AWAKE_SEDENTARY", "sedentary_minutes": 30, "steps": 0}, None, now_ts=t0 + 960.0
    )
    assert not any(c.get("mode") == 2 for c in cmds_m2)
    assert snap_m2["signals"]["spo2"]["pendingConfirmation"] is False

    # M3a: Single severe 90% still triggers ONE 15m retest AND escalates; manual normal dismisses THAT same 90%!
    cfg4 = Config.from_env(tmp_path / "m3")
    store4 = HealthRawStore(cfg4.raw_db_path)
    coord4 = AutoPushCoordinator(AutoPushStateStore(cfg4.data_dir / "auto_push_state.json"))
    store4.upsert_activity_minutes(
        [ActivityMinuteRow(cfg4.device_id, int(t0 * 1000), ld, 0, 76, 90, 25, 0, 0, None, 1, 1, "spp", is_worn=1)]
    )
    cmds_m3, snap_m3 = _ss.evaluate_mobile_spo2_step(
        store4, cfg4, coord4, {"state": "SLEEP"}, None, now_ts=t0 + 960.0
    )
    assert snap_m3["mode"] == "elevated_auto"
    assert any(c.get("mode") == 2 and c.get("reason") == "low_spo2_retest(90%)" for c in cmds_m3)

    # Dismiss via mode="normal" -> subsequent forced eval must NOT re-escalate on the SAME old 90% reading!
    _ss.set_spo2_manual_mode(store4, cfg4, mode="normal", now_ts=t0 + 1200.0)
    sched4 = SmartSpo2Scheduler(AutoPushCoordinator(AutoPushStateStore(cfg4.data_dir / "auto_push_state.json")))
    snap_after_dismiss = _ss.evaluate_physiological_vigilance(store4, cfg4, sched4, now_ts=t0 + 2200.0, force=True)
    assert snap_after_dismiss["mode"] == "normal"

    # Minor #6: Intervening normal 96% <5m before a second 93% must break consecutive confirmation!
    st_intervene = _ss.detect_low_spo2_status(
        [
            {"tsMs": int((t0 + 1080) * 1000), "spo2": 93, "resting": True},
            {"tsMs": int((t0 + 960) * 1000), "spo2": 96, "resting": True},
            {"tsMs": int(t0 * 1000), "spo2": 93, "resting": True},
        ],
        now_ts=t0 + 1100.0,
    )
    assert st_intervene["confirmedLow"] is False
    assert st_intervene["pendingConfirmation"] is True

    # M4a & M4b: Superseded prior-night HRV + same-night 02:00 SpO2 trigger must NOT clear early at 14:01!
    cfg5 = Config.from_env(tmp_path / "m4")
    (cfg5.data_dir / "raw_bin").mkdir(parents=True, exist_ok=True)
    store5 = HealthRawStore(cfg5.raw_db_path)
    base_day = datetime(2026, 12, 10, 7, 0, tzinfo=cfg5.tzinfo)
    for offset_d, hr_v, hrv_v in [(0, 62, 58), (1, 61, 55), (2, 63, 57), (3, 62, 54), (4, 62, 56), (5, 71, 34)]:
        wk_dt = base_day + timedelta(days=offset_d)
        st_dt = wk_dt - timedelta(hours=7)
        wd = wk_dt.strftime("%Y-%m-%d")
        st_ms, wk_ms = int(st_dt.timestamp() * 1000), int(wk_dt.timestamp() * 1000)
        store5.upsert_sleep_sessions(
            [
                SleepSessionRow(
                    cfg5.device_id, st_ms, wk_ms, st_ms, wd, 1, 420, 70, 250, 90, 10, hrv_avg=hrv_v, source="algo_calibrated"
                )
            ]
        )
        store5.upsert_activity_minutes(
            [
                ActivityMinuteRow(cfg5.device_id, st_ms + m * 60_000, wd, 0, hr_v, None, 20, 0, 0, None, 1, 1, "spp", is_worn=1)
                for m in range(0, 120, 2)
            ]
        )
    # Add nocturnal 90% SpO2 at 02:00 INSIDE Night 6 (00:00..07:00)
    ev_0200 = (base_day + timedelta(days=5) - timedelta(hours=5)).timestamp()
    wd6 = (base_day + timedelta(days=5)).strftime("%Y-%m-%d")
    store5.upsert_activity_minutes(
        [ActivityMinuteRow(cfg5.device_id, int(ev_0200 * 1000), wd6, 0, 72, 90, 20, 0, 0, None, 1, 1, "spp", is_worn=1)]
    )
    coord5 = AutoPushCoordinator(AutoPushStateStore(cfg5.data_dir / "auto_push_state.json"))
    sched5 = SmartSpo2Scheduler(coord5)
    # Escalate at 03:00 on Night 6
    snap_n6 = _ss.evaluate_physiological_vigilance(store5, cfg5, sched5, now_ts=ev_0200 + 3600.0, force=True)
    assert snap_n6["mode"] == "elevated_auto"
    # At 14:30 same day (12.5h after 02:00, NO new night slept yet!) -> must STAY elevated (M4b)!
    snap_same_day = _ss.evaluate_physiological_vigilance(store5, cfg5, sched5, now_ts=ev_0200 + 12.5 * 3600.0, force=True)
    assert snap_same_day["mode"] == "elevated_auto"

    # Now add Night 7 healthy full sleep (420m, HR 62) WITHOUT hrv_avg (missing HRV channel) -> M4a supersedes Night 6 HRV!
    wk7 = base_day + timedelta(days=6)
    st7 = wk7 - timedelta(hours=7)
    wd7 = wk7.strftime("%Y-%m-%d")
    store5.upsert_sleep_sessions(
        [
            SleepSessionRow(
                cfg5.device_id,
                int(st7.timestamp() * 1000),
                int(wk7.timestamp() * 1000),
                int(st7.timestamp() * 1000),
                wd7,
                1,
                420,
                75,
                250,
                85,
                10,
                hrv_avg=None,
                source="algo_calibrated",
            )
        ]
    )
    store5.upsert_activity_minutes(
        [
            ActivityMinuteRow(
                cfg5.device_id, int(st7.timestamp() * 1000) + m * 60_000, wd7, 0, 62, None, 20, 0, 0, None, 1, 1, "spp", is_worn=1
            )
            for m in range(0, 120, 2)
        ]
    )
    snap_n7 = _ss.evaluate_physiological_vigilance(store5, cfg5, sched5, now_ts=(wk7 + timedelta(hours=1)).timestamp(), force=True)
    assert snap_n7["signals"]["hrv"]["status"] == "superseded"
    assert snap_n7["signals"]["hrv"]["triggered"] is False
    assert snap_n7["mode"] == "normal"

    # Minor #4: v6 RR minute keys outside [st_m, wk_m] (±90m padding) must be ignored!
    (cfg5.data_dir / _ss.SPO2_RR_CACHE_FILE).unlink(missing_ok=True)

    def _fake_v6_padded(_raw_dir: Path, st_m: int, _wk_m: int) -> dict:
        smin = st_m // 60_000
        # 50 out-of-window fake elevated minutes (before st_m) + 30 in-window calm 11.5 bpm minutes
        ibi = {smin - 60 + i: {"sqi": 0.95, "respRateBpm": 24.0} for i in range(50)}
        for i in range(30):
            ibi[smin + 10 + i] = {"sqi": 0.95, "respRateBpm": 11.5}
        return {"ibiByMin": ibi}

    monkeypatch.setattr(_ss, "load_v6_highfreq_for_window", _fake_v6_padded)  # type: ignore[attr-defined]
    snap_rr_pad = _ss.evaluate_physiological_vigilance(
        store5, cfg5, sched5, now_ts=(wk7 + timedelta(hours=2)).timestamp(), force=True
    )
    assert snap_rr_pad["signals"]["nocturnalResp"]["latestRespBpm"] == 11.5
    assert snap_rr_pad["signals"]["nocturnalResp"]["validMin"] == 30


def test_c1_posix_flock_reentrancy_no_self_deadlock(tmp_path: Path, monkeypatch: object) -> None:
    """Simulate strict Linux/BSD per-open-file-description flock(2) to catch reentrant self-deadlock."""
    import os as _os

    from miband_sync import daemon as _daemon
    from miband_sync.smart_spo2 import _save_rr_cache

    held_by_inode: dict[tuple[int, int], int] = {}
    stats = {"acquire": 0, "release": 0, "deadlocks": 0}

    class _StrictPosixFcntl:
        LOCK_EX = 2
        LOCK_UN = 8

        @staticmethod
        def flock(fd: int, op: int) -> None:
            st = _os.fstat(fd)
            key = (st.st_dev, st.st_ino)
            if op == _StrictPosixFcntl.LOCK_EX:
                if key in held_by_inode and held_by_inode[key] != fd:
                    stats["deadlocks"] += 1
                    raise RuntimeError("POSIX flock self-deadlock: second fd locked same file!")
                held_by_inode[key] = fd
                stats["acquire"] += 1
            elif op == _StrictPosixFcntl.LOCK_UN:
                if held_by_inode.get(key) == fd:
                    held_by_inode.pop(key, None)
                    stats["release"] += 1

    monkeypatch.setattr(_daemon, "_fcntl", _StrictPosixFcntl)  # type: ignore[attr-defined]
    st_path = tmp_path / "auto_push_state.json"
    st_store = AutoPushStateStore(st_path)
    coord = AutoPushCoordinator(st_store)
    sched = SmartSpo2Scheduler(coord)

    # All nested lock paths (`mutate_meta_section`, `save`, `update_hashes`, `update_meta_keys`, `_save_rr_cache`)
    st_store.save({"com.jason.healthband": "h0"})
    sched.mark_opened(now_wall=1_800_000_000.0)
    sched.mark_closed(now_wall=1_800_000_240.0)
    coord.mark_synced("com.jason.healthband", "h1")
    coord.note_health_sync(now_wall=1_800_000_250.0)
    _save_rr_cache(tmp_path, {"1_2": {"wakeupTsMs": 2, "rrMed": 11.7, "validMin": 50, "cachedAt": 100.0}})
    assert stats["deadlocks"] == 0
    assert stats["acquire"] >= 6
    assert stats["acquire"] == stats["release"]
    assert not held_by_inode  # Every flock cleanly released!

    # TOCTOU snooze boundary checks inside update_vigilance_state lock:
    # 1) allow_override_snooze_if_after_ts == 0 -> stays normal with empty reasons
    sched.set_manual_sick_mode(False, clear_auto=True, snooze_auto_hours=12.0, now_wall=1_800_000_300.0)
    snap_toctou0 = sched.update_vigilance_state(
        reasons=["sleep_hr_elevated", "hrv_suppressed"],
        elevated_until=1_800_050_000.0,
        evidence_ts=1_800_000_000.0,
        confirmed_low_spo2=False,
        confirmed_low_summary="",
        last_signals={},
        allow_override_snooze_if_after_ts=0.0,
        now_wall=1_800_000_305.0,
    )
    assert snap_toctou0["mode"] == "normal"
    assert snap_toctou0["reasons"] == []

    # 2) 0 < ts <= snooze_started (old reading before dismissal) -> stays normal
    snap_toctou1 = sched.update_vigilance_state(
        reasons=["severe_low_spo2"],
        elevated_until=1_800_050_000.0,
        evidence_ts=1_800_000_200.0,
        confirmed_low_spo2=True,
        confirmed_low_reason="severe_low_spo2",
        confirmed_low_summary="90%",
        last_signals={},
        allow_override_snooze_if_after_ts=1_800_000_200.0,
        now_wall=1_800_000_310.0,
    )
    assert snap_toctou1["mode"] == "normal"
    assert snap_toctou1["reasons"] == []

    # 3) ts > snooze_started (genuinely new reading after dismissal) -> overrides snooze & escalates!
    snap_toctou2 = sched.update_vigilance_state(
        reasons=["severe_low_spo2"],
        elevated_until=1_800_050_000.0,
        evidence_ts=1_800_000_350.0,
        confirmed_low_spo2=True,
        confirmed_low_reason="severe_low_spo2",
        confirmed_low_summary="90%",
        last_signals={},
        allow_override_snooze_if_after_ts=1_800_000_350.0,
        now_wall=1_800_000_360.0,
    )
    assert snap_toctou2["mode"] == "elevated_auto"
    assert snap_toctou2["reasons"] == ["severe_low_spo2"]
