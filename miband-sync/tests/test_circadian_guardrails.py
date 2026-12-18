"""Regression tests for personalized circadian guardrails (02:30 cutoff, anti-noon lock-in, 14d SRI)."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from miband_sync.daemon import AutoPushCoordinator, AutoPushStateStore
from miband_sync.config import Config
from miband_sync.intervention_agent import (
    compute_sleep_regularity_index,
    detect_physiological_anomalies,
    evaluate_circadian_guardrails,
    evaluate_live_circadian_wrist_alert,
    load_intervention_ledger,
    run_proactive_health_cycle,
)
from miband_sync.raw_store import HealthRawStore, SleepSessionRow

TZ = ZoneInfo("Asia/Shanghai")


def _make_cfg(tmp_path: Path, **overrides) -> Config:
    base = Config.from_env(base_dir=tmp_path)
    vals = {**base.__dict__, "device_id": "miband11-test", "timezone": "Asia/Shanghai", **overrides}
    return Config(**vals)


def _ts_ms(y: int, m: int, d: int, hh: int, mm: int) -> int:
    return int(datetime(y, m, d, hh, mm, tzinfo=TZ).timestamp() * 1000)


def _insert_sleep(store: HealthRawStore, dev: str, st: datetime, wk: datetime) -> None:
    dur = int((wk - st).total_seconds() // 60)
    store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id=dev,
                start_ts_ms=int(st.timestamp() * 1000),
                wakeup_ts_ms=int(wk.timestamp() * 1000),
                into_bed_ts_ms=int(st.timestamp() * 1000),
                wake_date=wk.strftime("%Y-%m-%d"),
                is_awake=0,
                total_min=dur,
                deep_min=max(20, dur // 4),
                light_min=max(40, dur // 2),
                rem_min=max(15, dur - dur // 4 - dur // 2),
                awake_min=5,
                source="test",
            )
        ]
    )


def test_late_night_focus_cutoff_and_escalation(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    store = HealthRawStore(cfg.raw_db_path)

    # Seed 2 consecutive prior late nights (>= 02:30)
    _insert_sleep(store, cfg.device_id, datetime(2026, 12, 16, 2, 45, tzinfo=TZ), datetime(2026, 12, 16, 9, 30, tzinfo=TZ))
    _insert_sleep(store, cfg.device_id, datetime(2026, 12, 17, 3, 10, tzinfo=TZ), datetime(2026, 12, 17, 9, 40, tzinfo=TZ))

    # 02:40 awake on PC -> triggers high severity because consecutiveLateNights == 2
    now_0240 = datetime(2026, 12, 18, 2, 40, tzinfo=TZ).timestamp()
    circ = evaluate_circadian_guardrails(
        store,
        cfg,
        as_of_date="2026-12-18",
        now_ts=now_0240,
        band_state={"state": "AWAKE_SEDENTARY", "hr": 76, "sleep_signal": False},
        pc_presence={"online": True, "idleSec": 15, "inMeeting": False},
        seated_min=45,
    )
    sigs = {s["code"]: s for s in circ["activeSignals"]}
    assert "late_night_focus_cutoff" in sigs
    assert sigs["late_night_focus_cutoff"]["severity"] == "high"
    assert sigs["late_night_focus_cutoff"]["tier"] == "consecutive_late_high"

    # 03:45 still awake -> escalates to emergency_stop_loss with 11:00 alarm guidance
    now_0345 = datetime(2026, 12, 18, 3, 45, tzinfo=TZ).timestamp()
    circ2 = evaluate_circadian_guardrails(
        store,
        cfg,
        as_of_date="2026-12-18",
        now_ts=now_0345,
        band_state={"state": "AWAKE_SEDENTARY", "hr": 78, "sleep_signal": False},
        pc_presence={"online": True, "idleSec": 5, "inMeeting": False},
    )
    sig2 = next(s for s in circ2["activeSignals"] if s["code"] == "late_night_focus_cutoff")
    assert sig2["tier"] == "emergency_stop_loss"
    assert "11:00" in sig2["evidence"]

    # Must NEVER fire if sleeping
    circ_sleep = evaluate_circadian_guardrails(
        store,
        cfg,
        as_of_date="2026-12-18",
        now_ts=now_0345,
        band_state={"state": "SLEEP", "hr": 60, "sleep_signal": True},
        pc_presence={"online": False},
    )
    assert not any(s["code"] == "late_night_focus_cutoff" for s in circ_sleep["activeSignals"])

    # Must NEVER fire at 05:26 if user already woke up from a 02:03->05:24 sleep!
    _insert_sleep(store, cfg.device_id, datetime(2026, 12, 18, 2, 3, tzinfo=TZ), datetime(2026, 12, 18, 5, 24, tzinfo=TZ))
    now_0526 = datetime(2026, 12, 18, 5, 26, tzinfo=TZ).timestamp()
    circ_woke = evaluate_circadian_guardrails(
        store,
        cfg,
        as_of_date="2026-12-18",
        now_ts=now_0526,
        band_state={"state": "AWAKE_SEDENTARY", "hr": 75, "sleep_signal": False},
        pc_presence={"online": True, "idleSec": 10, "inMeeting": False},
    )
    assert not any(s["code"] == "late_night_focus_cutoff" for s in circ_woke["activeSignals"])


def test_post_allnighter_anti_noon_lockin_and_afternoon_nap_guard(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    store = HealthRawStore(cfg.raw_db_path)

    # Case A: Slept 05:30 -> 14:30 (woke past 12:00!)
    _insert_sleep(store, cfg.device_id, datetime(2026, 12, 18, 5, 30, tzinfo=TZ), datetime(2026, 12, 18, 14, 30, tzinfo=TZ))
    now_1500 = datetime(2026, 12, 18, 15, 0, tzinfo=TZ).timestamp()
    circ_noon = evaluate_circadian_guardrails(
        store,
        cfg,
        as_of_date="2026-12-18",
        now_ts=now_1500,
        band_state={"state": "AWAKE_SEDENTARY", "hr": 78, "sleep_signal": False},
    )
    sig_noon = next(s for s in circ_noon["activeSignals"] if s["code"] == "post_allnighter_noon_guard")
    assert sig_noon["tier"] == "post_noon_wake"
    assert sig_noon["severity"] == "high"

    # Case B: Slept 02:03 -> 05:24 (short 3.35h main sleep) -> at 13:40 afternoon danger window
    store2 = HealthRawStore(tmp_path / "b.db")
    cfg2 = _make_cfg(tmp_path, raw_db_path=tmp_path / "b.db")
    _insert_sleep(store2, cfg2.device_id, datetime(2026, 12, 18, 2, 3, tzinfo=TZ), datetime(2026, 12, 18, 5, 24, tzinfo=TZ))
    now_1340 = datetime(2026, 12, 18, 13, 40, tzinfo=TZ).timestamp()
    circ_nap = evaluate_circadian_guardrails(
        store2,
        cfg2,
        as_of_date="2026-12-18",
        now_ts=now_1340,
        band_state={"state": "AWAKE_SEDENTARY", "hr": 74, "sleep_signal": False},
    )
    sig_nap = next(s for s in circ_nap["activeSignals"] if s["code"] == "post_allnighter_noon_guard")
    assert sig_nap["tier"] == "short_main_afternoon_nap_guard"
    assert sig_nap["severity"] == "medium"

    # Once a >=90m afternoon nap is already recorded, nap warning suppresses
    _insert_sleep(store2, cfg2.device_id, datetime(2026, 12, 18, 13, 50, tzinfo=TZ), datetime(2026, 12, 18, 15, 40, tzinfo=TZ))
    circ_after_nap = evaluate_circadian_guardrails(
        store2,
        cfg2,
        as_of_date="2026-12-18",
        now_ts=datetime(2026, 12, 18, 16, 0, tzinfo=TZ).timestamp(),
        band_state={"state": "AWAKE_SEDENTARY", "hr": 76, "sleep_signal": False},
    )
    assert not any(
        s["code"] == "post_allnighter_noon_guard" and s["tier"] == "short_main_afternoon_nap_guard"
        for s in circ_after_nap["activeSignals"]
    )


def test_14day_sri_regular_vs_chaotic_drift(tmp_path: Path) -> None:
    # Regular schedule: 8 nights of 01:55 -> 09:10
    cfg_reg = _make_cfg(tmp_path, raw_db_path=tmp_path / "reg.db")
    st_reg = HealthRawStore(cfg_reg.raw_db_path)
    for day in range(11, 19):
        _insert_sleep(st_reg, cfg_reg.device_id, datetime(2026, 12, day, 1, 55, tzinfo=TZ), datetime(2026, 12, day, 9, 10, tzinfo=TZ))
    sri_reg = compute_sleep_regularity_index(st_reg, cfg_reg, as_of_date="2026-12-18", window_days=14)
    assert sri_reg["statisticallyValid"] is True
    assert sri_reg["sriScore"] >= 90.0
    assert sri_reg["recentBedtimeJumpsGe2h"] == 0
    assert sri_reg["driftRiskLevel"] == "low"
    circ_reg = evaluate_circadian_guardrails(st_reg, cfg_reg, as_of_date="2026-12-18", now_ts=datetime(2026, 12, 18, 10, 0, tzinfo=TZ).timestamp())
    assert not any(s["code"] == "circadian_sri_drift" for s in circ_reg["activeSignals"])

    # Chaotic ping-pong schedule across 8 nights
    cfg_ch = _make_cfg(tmp_path, raw_db_path=tmp_path / "chaos.db")
    st_ch = HealthRawStore(cfg_ch.raw_db_path)
    chaos_sched = [
        (11, (1, 30), (8, 30)),
        (12, (5, 30), (14, 0)),
        (13, (23, 0), (9, 30)),  # note wake_date is 14 -> put on 13 below cleanly
    ]
    _insert_sleep(st_ch, cfg_ch.device_id, datetime(2026, 12, 11, 1, 30, tzinfo=TZ), datetime(2026, 12, 11, 8, 30, tzinfo=TZ))
    _insert_sleep(st_ch, cfg_ch.device_id, datetime(2026, 12, 12, 5, 30, tzinfo=TZ), datetime(2026, 12, 12, 14, 0, tzinfo=TZ))
    _insert_sleep(st_ch, cfg_ch.device_id, datetime(2026, 12, 13, 0, 10, tzinfo=TZ), datetime(2026, 12, 13, 10, 0, tzinfo=TZ))
    _insert_sleep(st_ch, cfg_ch.device_id, datetime(2026, 12, 14, 5, 45, tzinfo=TZ), datetime(2026, 12, 14, 13, 30, tzinfo=TZ))
    _insert_sleep(st_ch, cfg_ch.device_id, datetime(2026, 12, 15, 1, 15, tzinfo=TZ), datetime(2026, 12, 15, 7, 30, tzinfo=TZ))
    _insert_sleep(st_ch, cfg_ch.device_id, datetime(2026, 12, 16, 6, 0, tzinfo=TZ), datetime(2026, 12, 16, 14, 30, tzinfo=TZ))
    _insert_sleep(st_ch, cfg_ch.device_id, datetime(2026, 12, 17, 1, 30, tzinfo=TZ), datetime(2026, 12, 17, 8, 0, tzinfo=TZ))
    _insert_sleep(st_ch, cfg_ch.device_id, datetime(2026, 12, 18, 5, 20, tzinfo=TZ), datetime(2026, 12, 18, 12, 40, tzinfo=TZ))

    sri_ch = compute_sleep_regularity_index(st_ch, cfg_ch, as_of_date="2026-12-18", window_days=14)
    assert sri_ch["statisticallyValid"] is True
    assert sri_ch["sriScore"] < 60.0
    assert sri_ch["recentBedtimeJumpsGe2h"] >= 4
    assert sri_ch["recentAllNightersGe0400"] >= 4
    assert sri_ch["recentPostNoonWakes"] >= 4
    assert sri_ch["driftRiskLevel"] == "severe"

    det = detect_physiological_anomalies(
        st_ch,
        cfg_ch,
        as_of_date="2026-12-18",
        now_ts=datetime(2026, 12, 18, 13, 15, tzinfo=TZ).timestamp(),
        band_state_override={"state": "AWAKE_SEDENTARY", "hr": 78, "sleep_signal": False},
    )
    codes = {a["code"] for a in det["anomalies"]}
    assert "circadian_sri_drift" in codes
    assert "post_allnighter_noon_guard" in codes


def test_live_wrist_circadian_dispatcher_dedup_and_guards(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    store = HealthRawStore(cfg.raw_db_path)
    coord = AutoPushCoordinator(AutoPushStateStore(tmp_path / "auto_push_state.json"))

    t_0240 = datetime(2026, 12, 18, 2, 40, tzinfo=TZ).timestamp()
    awake = {"state": "AWAKE_SEDENTARY", "hr": 76, "sleep_signal": False}
    pc_on = {"online": True, "idleSec": 10, "inMeeting": False}

    # First heartbeat at 02:40 -> fires cutoff alert
    cmd1 = evaluate_live_circadian_wrist_alert(
        store, cfg, band_state=awake, pc_presence=pc_on, away_from_home=False, state_coord=coord, seated_min=30, now_ts=t_0240
    )
    assert cmd1 is not None
    assert cmd1["type"] == "desk_alert"
    assert "02:30" in cmd1["title"]

    # Immediate second heartbeat (even across fresh coordinator reload) -> deduplicated!
    coord_reload = AutoPushCoordinator(AutoPushStateStore(tmp_path / "auto_push_state.json"))
    cmd_dup = evaluate_live_circadian_wrist_alert(
        store, cfg, band_state=awake, pc_presence=pc_on, away_from_home=False, state_coord=coord_reload, seated_min=35, now_ts=t_0240 + 120
    )
    assert cmd_dup is None

    # Escalation at 03:45 (>= 55m later) -> fires emergency_stop_loss once!
    t_0345 = datetime(2026, 12, 18, 3, 45, tzinfo=TZ).timestamp()
    cmd2 = evaluate_live_circadian_wrist_alert(
        store, cfg, band_state=awake, pc_presence=pc_on, away_from_home=False, state_coord=coord_reload, seated_min=95, now_ts=t_0345
    )
    assert cmd2 is not None
    assert "防通宵" in cmd2["title"]

    # Meeting guard suppresses
    cmd_meet = evaluate_live_circadian_wrist_alert(
        store, cfg, band_state=awake, pc_presence={"online": True, "idleSec": 5, "inMeeting": True}, away_from_home=False, state_coord=coord_reload, now_ts=t_0345 + 3600
    )
    assert cmd_meet is None

    # Ledger recorded both wrist alerts
    ledger = load_intervention_ledger(tmp_path, limit=10)
    assert len(ledger) == 2
    assert all(e["reasoner"] == "circadian_guardrail" for e in ledger)


def test_config_circadian_env_overrides(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("MIBAND_USER_HR_MAX", "195")
    monkeypatch.setenv("MIBAND_CIRCADIAN_CUTOFF_HHMM", "02:15")
    monkeypatch.setenv("MIBAND_CIRCADIAN_LATE_WAKE_HOUR", "11")
    monkeypatch.setenv("MIBAND_CIRCADIAN_TARGET_SLEEP_HOURS", "7.5")
    monkeypatch.setenv("MIBAND_CIRCADIAN_GUARD_ENABLED", "false")
    cfg = Config.from_env(base_dir=tmp_path)
    assert cfg.user_hr_max == 195
    assert cfg.circadian_cutoff_hhmm == "02:15"
    assert cfg.circadian_late_wake_hour == 11
    assert cfg.circadian_target_sleep_hours == 7.5
    assert cfg.circadian_guard_enabled is False
