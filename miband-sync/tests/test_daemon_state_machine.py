"""Async state-machine tests for AutoPushCoordinator and live RPK command handling."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from miband_sync.config import Config
from miband_sync.daemon import (
    HEALTH_PKG,
    MOBILE_HOST_STATE_FILE,
    NAS_MASTER_STATE_FILE,
    WORKBENCH_PKG,
    AutoPushCoordinator,
    AutoPushStateStore,
    content_hash,
    evaluate_master_lease,
    handle_rpk_command,
    maybe_auto_push_once,
    write_nas_master_state,
)
from miband_sync.raw_store import HealthRawStore
from miband_sync.xiaomi_proto import RpkAppRef


class FakeBandClient:
    def __init__(self, *, launch_ok: bool = True, raise_on_launch: bool = False) -> None:
        self.launch_ok = launch_ok
        self.raise_on_launch = raise_on_launch
        self.launched: list[str] = []
        self.replies: list[tuple[str, dict[str, Any]]] = []
        self.calendar_syncs: int = 0

    async def launch_rpk(self, pkg: str) -> bool:
        self.launched.append(pkg)
        if self.raise_on_launch:
            raise OSError("BT RFCOMM broken pipe")
        return self.launch_ok

    async def reply_rpk_json(self, ref: RpkAppRef, payload: dict[str, Any]) -> None:
        self.replies.append((ref.app_id, payload))

    async def sync_calendar_events(self, events: Any) -> None:
        self.calendar_syncs += 1


def _make_config(tmp_path: Path) -> Config:
    return Config.from_env(tmp_path)


def test_auto_push_and_one_shot_auto_close_lifecycle(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = _make_config(tmp_path)
        store = HealthRawStore(tmp_path / "health_raw.db")
        state_path = tmp_path / "auto_push_state.json"
        coord = AutoPushCoordinator(AutoPushStateStore(state_path), cooldown_sec=180.0, auto_close_window_sec=6.0)
        client = FakeBandClient()

        health_payload = {"ok": True, "updatedAt": "10:00", "diet": {"remKcal": 1500}}
        wb_payload = {"ok": True, "updatedAt": "10:00", "needMe": []}

        # 1. Both apps changed -> launches Health first and flags more_pending=True
        launched, more = await maybe_auto_push_once(
            client,
            store,
            cfg,
            coord,
            {HEALTH_PKG, WORKBENCH_PKG},
            now=100.0,
            build_health_fn=lambda _s, _c: health_payload,
            build_wb_fn=lambda _c: wb_payload,
        )
        assert launched == HEALTH_PKG
        assert more is True
        assert coord.has_active_wake(102.0)

        # 2. While Health wake is active, a second check does not interrupt it
        launched2, _ = await maybe_auto_push_once(
            client,
            store,
            cfg,
            coord,
            {HEALTH_PKG, WORKBENCH_PKG},
            now=102.0,
            build_health_fn=lambda _s, _c: health_payload,
            build_wb_fn=lambda _c: wb_payload,
        )
        assert launched2 is None

        # 3. Health QuickApp pulls get_summary within 6s -> gets autoClose=True, hash persisted atomically
        ref_h = RpkAppRef(HEALTH_PKG, b"\x01")
        res = await handle_rpk_command(
            client,
            store,
            cfg,
            coord,
            ref_h,
            json.dumps({"cmd": "get_summary"}).encode(),
            now=101.5,
            build_health_fn=lambda _s, _c: health_payload,
        )
        assert res["auto_closed"] is True
        assert client.replies[-1][1].get("autoClose") is True
        assert json.loads(state_path.read_text(encoding="utf-8"))[HEALTH_PKG] == content_hash(health_payload)

        # 4. Subsequent manual open of Health QuickApp must NOT get autoClose
        res_manual = await handle_rpk_command(
            client,
            store,
            cfg,
            coord,
            ref_h,
            json.dumps({"cmd": "get_summary"}).encode(),
            now=103.0,
            build_health_fn=lambda _s, _c: health_payload,
        )
        assert res_manual["auto_closed"] is False
        assert "autoClose" not in client.replies[-1][1]

        # 5. Next check immediately picks up WorkBench (since Health hash is now synced)
        launched_wb, more_wb = await maybe_auto_push_once(
            client,
            store,
            cfg,
            coord,
            {HEALTH_PKG, WORKBENCH_PKG},
            now=103.5,
            build_health_fn=lambda _s, _c: health_payload,
            build_wb_fn=lambda _c: wb_payload,
        )
        assert launched_wb == WORKBENCH_PKG
        assert more_wb is False

    asyncio.run(_run())


def test_expired_wake_and_interactive_command_never_auto_close(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = _make_config(tmp_path)
        store = HealthRawStore(tmp_path / "health_raw.db")
        coord = AutoPushCoordinator(
            AutoPushStateStore(tmp_path / "state.json"), cooldown_sec=180.0, auto_close_window_sec=6.0
        )
        client = FakeBandClient()
        health_payload = {"ok": True, "updatedAt": "10:00", "supplements": [{"name": "肌酸", "taken": False}]}

        # Launch at t=100 -> window expires at t=106
        launched, _ = await maybe_auto_push_once(
            client,
            store,
            cfg,
            coord,
            {HEALTH_PKG},
            now=100.0,
            build_health_fn=lambda _s, _c: health_payload,
        )
        assert launched == HEALTH_PKG

        # User opens manually at t=107 (after 6s window) -> must NOT autoClose!
        ref_h = RpkAppRef(HEALTH_PKG, b"\x01")
        res = await handle_rpk_command(
            client,
            store,
            cfg,
            coord,
            ref_h,
            json.dumps({"cmd": "get_summary"}).encode(),
            now=107.0,
            build_health_fn=lambda _s, _c: health_payload,
        )
        assert res["auto_closed"] is False
        assert "autoClose" not in client.replies[-1][1]

        # Arm a fresh auto-close at t=300, then user taps log_dose at t=301 -> cancels auto-close!
        health_v2 = {"ok": True, "updatedAt": "10:05", "supplements": [{"name": "肌酸", "taken": True}]}
        launched2, _ = await maybe_auto_push_once(
            client,
            store,
            cfg,
            coord,
            {HEALTH_PKG},
            now=300.0,
            build_health_fn=lambda _s, _c: health_v2,
        )
        assert launched2 == HEALTH_PKG

        await handle_rpk_command(
            client,
            store,
            cfg,
            coord,
            ref_h,
            json.dumps({"cmd": "log_dose", "medication": "肌酸", "amount": "5g"}).encode(),
            now=301.0,
            build_health_fn=lambda _s, _c: health_v2,
            dose_fn=lambda _c, **_kw: (200, {"ok": True}),
        )
        # Follow-up get_summary right after interactive tap must NOT get autoClose
        res_after = await handle_rpk_command(
            client,
            store,
            cfg,
            coord,
            ref_h,
            json.dumps({"cmd": "get_summary"}).encode(),
            now=301.5,
            build_health_fn=lambda _s, _c: health_v2,
        )
        assert res_after["auto_closed"] is False

    asyncio.run(_run())


def test_failed_launch_uses_short_backoff_and_corrupt_state_recovers(tmp_path: Path) -> None:
    async def _run() -> None:
        state_file = tmp_path / "auto_push_state.json"
        state_file.write_text("{corrupt json", encoding="utf-8")
        coord = AutoPushCoordinator(
            AutoPushStateStore(state_file), cooldown_sec=180.0, auto_close_window_sec=6.0, failed_retry_sec=30.0
        )
        assert coord.last_hashes == {}

        cfg = _make_config(tmp_path)
        store = HealthRawStore(tmp_path / "health_raw.db")
        failing = FakeBandClient(raise_on_launch=True)
        payload = {"ok": True, "diet": {"remKcal": 1200}}

        launched, _ = await maybe_auto_push_once(
            failing, store, cfg, coord, {HEALTH_PKG}, now=100.0, build_health_fn=lambda _s, _c: payload
        )
        assert launched is None
        assert not coord.has_active_wake(100.5)
        # Still in 30s backoff at t=115
        assert not coord.can_launch(HEALTH_PKG, 115.0)
        # Eligible to retry at t=131 (without waiting full 180s cooldown)
        assert coord.can_launch(HEALTH_PKG, 131.0)

        # Retry succeeds when link recovers
        healthy = FakeBandClient(launch_ok=True)
        launched2, _ = await maybe_auto_push_once(
            healthy, store, cfg, coord, {HEALTH_PKG}, now=131.0, build_health_fn=lambda _s, _c: payload
        )
        assert launched2 == HEALTH_PKG

    asyncio.run(_run())


def test_slow_builder_clock_prequeued_manual_open_and_nutrition_outage(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = _make_config(tmp_path)
        store = HealthRawStore(tmp_path / "health_raw.db")
        coord = AutoPushCoordinator(
            AutoPushStateStore(tmp_path / "state.json"), cooldown_sec=180.0, auto_close_window_sec=6.0
        )
        client = FakeBandClient()

        # 1. Transient nutrition-tracker outage (nutritionOnline=False) must NOT trigger auto-push
        outage_payload = {"ok": True, "nutritionOnline": False, "diet": {}, "supplements": []}
        launched_outage, _ = await maybe_auto_push_once(
            client, store, cfg, coord, {HEALTH_PKG}, now=50.0, build_health_fn=lambda _s, _c: outage_payload
        )
        assert launched_outage is None
        assert client.launched == []

        # 2. Slow HTTP builder advancing monotonic clock by 10s must NOT pre-expire 6s auto_close window
        t_cur = [100.0]

        def _clock() -> float:
            return t_cur[0]

        def _slow_health(_s: HealthRawStore, _c: Config) -> dict[str, Any]:
            t_cur[0] += 10.0  # Simulate 10s HTTP latency during build_band_summary
            return {"ok": True, "nutritionOnline": True, "diet": {"remKcal": 1400}}

        launched, _ = await maybe_auto_push_once(
            client, store, cfg, coord, {HEALTH_PKG}, clock=_clock, build_health_fn=_slow_health
        )
        assert launched == HEALTH_PKG
        # armed_at == 110.0, deadline == 116.0
        # 2a. Pre-queued manual open with rx_ts=108.0 (< armed_at=110.0) must NOT autoClose!
        ref_h = RpkAppRef(HEALTH_PKG, b"\x01")
        res_pre = await handle_rpk_command(
            client,
            store,
            cfg,
            coord,
            ref_h,
            json.dumps({"cmd": "get_summary"}).encode(),
            now=111.0,
            rx_ts=108.0,
            build_health_fn=lambda _s, _c: {"ok": True, "nutritionOnline": True, "diet": {"remKcal": 1400}},
        )
        assert res_pre["auto_closed"] is False
        assert "autoClose" not in client.replies[-1][1]

        # 2b. Fresh wake at t=300 (slow build -> armed at 310, reply arrives at rx_ts=311.5) MUST autoClose!
        t_cur[0] = 300.0
        launched2, _ = await maybe_auto_push_once(
            client,
            store,
            cfg,
            coord,
            {HEALTH_PKG},
            clock=_clock,
            build_health_fn=lambda _s, _c: (t_cur.__setitem__(0, t_cur[0] + 10.0) or {"ok": True, "nutritionOnline": True, "diet": {"remKcal": 1300}}),
        )
        assert launched2 == HEALTH_PKG
        res_ok = await handle_rpk_command(
            client,
            store,
            cfg,
            coord,
            ref_h,
            json.dumps({"cmd": "get_summary"}).encode(),
            now=312.0,
            rx_ts=311.5,
            build_health_fn=lambda _s, _c: {"ok": True, "nutritionOnline": True, "diet": {"remKcal": 1300}},
        )
        assert res_ok["auto_closed"] is True
        assert client.replies[-1][1].get("autoClose") is True

    asyncio.run(_run())


def test_wb_queued_actions_preserve_auto_close_and_reconnect_keeps_sweep_timer(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = _make_config(tmp_path)
        store = HealthRawStore(tmp_path / "health_raw.db")
        coord = AutoPushCoordinator(
            AutoPushStateStore(tmp_path / "state.json"),
            cooldown_sec=180.0,
            auto_close_window_sec=6.0,
            queue_sweep_interval_sec=2700.0,
        )
        client = FakeBandClient()
        wb_payload = {"ok": True, "updatedAt": "12:00", "counts": {"doing": 1}, "items": []}

        # 1. Auto-push launches WorkBench at t=100
        launched, _ = await maybe_auto_push_once(
            client,
            store,
            cfg,
            coord,
            {WORKBENCH_PKG},
            now=100.0,
            build_wb_fn=lambda _c: wb_payload,
        )
        assert launched == WORKBENCH_PKG

        # 2. Queued wb_action (fromQueue=True) extends autoClose rather than cancelling it
        ref_wb = RpkAppRef(WORKBENCH_PKG, b"\x02")
        await handle_rpk_command(
            client,
            store,
            cfg,
            coord,
            ref_wb,
            json.dumps({"cmd": "wb_action", "action": "set_now", "taskId": "t1", "fromQueue": True}).encode(),
            now=101.0,
            wb_action_fn=lambda _c, **_kw: (200, wb_payload),
        )
        # Follow-up wb_today still receives autoClose=True
        res_wb = await handle_rpk_command(
            client,
            store,
            cfg,
            coord,
            ref_wb,
            json.dumps({"cmd": "wb_today"}).encode(),
            now=102.0,
            wb_action_fn=lambda _c, **_kw: (200, wb_payload),
            build_wb_fn=lambda _c: wb_payload,
        )
        assert res_wb["auto_closed"] is True
        assert client.replies[-1][1].get("autoClose") is True

        # 3. Brief BT reconnect clears pending auto-close but preserves _last_sweep_ts
        coord.reset_connection_state()
        assert coord.needs_queue_sweep(WORKBENCH_PKG, 150.0) is False
        assert coord.needs_queue_sweep(WORKBENCH_PKG, 2810.0) is True

        # 4. Interactive wb_decision (no fromQueue) STILL cancels autoClose
        wb_v2 = {"ok": True, "updatedAt": "12:10", "counts": {"doing": 2}, "items": []}
        launched2, _ = await maybe_auto_push_once(
            client,
            store,
            cfg,
            coord,
            {WORKBENCH_PKG},
            now=400.0,
            build_wb_fn=lambda _c: wb_v2,
        )
        assert launched2 == WORKBENCH_PKG
        await handle_rpk_command(
            client,
            store,
            cfg,
            coord,
            ref_wb,
            json.dumps({"cmd": "wb_decision", "requestId": "r1", "decision": "approve_rec"}).encode(),
            now=401.0,
            wb_decision_fn=lambda _c, **_kw: (200, wb_v2),
        )
        res_wb2 = await handle_rpk_command(
            client,
            store,
            cfg,
            coord,
            ref_wb,
            json.dumps({"cmd": "wb_today"}).encode(),
            now=401.5,
            build_wb_fn=lambda _c: wb_v2,
        )
        assert res_wb2["auto_closed"] is False

    asyncio.run(_run())


def test_idle_mode_pauses_queue_sweep_but_still_pushes_real_changes(tmp_path: Path) -> None:
    from miband_sync.raw_store import ActivityMinuteRow

    async def _run() -> None:
        cfg = _make_config(tmp_path)
        store = HealthRawStore(tmp_path / "health_raw.db")
        now_ms = 1_797_300_000_000

        # Empty DB -> never falsely idle
        assert store.is_band_recently_idle("dev1", now_ms=now_ms) is False

        # Fresh zero-step samples -> idle/sleeping
        store.upsert_activity_minutes(
            [
                ActivityMinuteRow("dev1", now_ms - i * 60_000, "2026-12-15", 0, 56, 98, None, 0, 0, None, None, None, "nas_ble")
                for i in (5, 10, 15, 20)
            ]
        )
        assert store.is_band_recently_idle("dev1", now_ms=now_ms) is True

        # Any steps in the window -> active again
        store.upsert_activity_minutes(
            [ActivityMinuteRow("dev1", now_ms - 2 * 60_000, "2026-12-15", 42, 78, 98, None, 3000, 2, None, None, None, "nas_ble")]
        )
        assert store.is_band_recently_idle("dev1", now_ms=now_ms) is False

        # Coordinator check: idle_mode suppresses queue_sweep, but allows real changed payloads
        coord = AutoPushCoordinator(
            AutoPushStateStore(tmp_path / "state.json"),
            cooldown_sec=180.0,
            queue_sweep_interval_sec=2700.0,
        )
        client = FakeBandClient()
        hp = {"ok": True, "nutritionOnline": True, "diet": {"remKcal": 1500}}
        coord.mark_synced(HEALTH_PKG, content_hash(hp))

        # No hash change + idle_mode=True -> queue_sweep suppressed
        launched_idle, _ = await maybe_auto_push_once(
            client, store, cfg, coord, {HEALTH_PKG}, now=5000.0, idle_mode=True, build_health_fn=lambda _s, _c: hp
        )
        assert launched_idle is None

        # Hash changed + idle_mode=True -> real data change STILL pushes
        hp2 = {"ok": True, "nutritionOnline": True, "diet": {"remKcal": 1200}}
        launched_chg, _ = await maybe_auto_push_once(
            client, store, cfg, coord, {HEALTH_PKG}, now=5001.0, idle_mode=True, build_health_fn=lambda _s, _c: hp2
        )
        assert launched_chg == HEALTH_PKG

    asyncio.run(_run())


def test_persisted_sweep_and_health_sync_prevent_restart_wake_storm(tmp_path: Path) -> None:
    import time as _time

    state_path = tmp_path / "auto_push_state.json"
    c1 = AutoPushCoordinator(AutoPushStateStore(state_path), cooldown_sec=300.0, queue_sweep_interval_sec=5400.0)
    now_m = _time.monotonic()
    c1.mark_synced(HEALTH_PKG, "hash-a")
    c1.note_sync_activity(HEALTH_PKG, now_m)
    c1.note_health_sync()

    # Simulate daemon restart / reconnect with a brand-new coordinator instance
    c2 = AutoPushCoordinator(AutoPushStateStore(state_path), cooldown_sec=300.0, queue_sweep_interval_sec=5400.0)
    assert c2.last_hashes[HEALTH_PKG] == "hash-a"
    # Sweep & health sync were just persisted -> must NOT fire immediately on restart!
    assert c2.needs_queue_sweep(HEALTH_PKG, _time.monotonic()) is False
    assert c2.get_last_health_sync_age() < 10.0


def test_phone_nas_master_failover_lease_lifecycle(tmp_path: Path) -> None:
    now = 1_797_500_000.0

    # 1. No mobile_host_state.json -> NAS connects by default
    lease0 = evaluate_master_lease(tmp_path, now_ts=now, phone_timeout_sec=1200.0)
    assert lease0["owner"] == "nas_default"
    assert lease0["nasShouldConnect"] is True

    # 2. Phone bridge actively connected 45s ago -> Phone owns RFCOMM Ch5, NAS stays silent standby
    host_file = tmp_path / MOBILE_HOST_STATE_FILE
    host_file.write_text(json.dumps({"ts": now - 45.0, "connected": True}), encoding="utf-8")
    lease1 = evaluate_master_lease(tmp_path, now_ts=now, phone_timeout_sec=1200.0)
    assert lease1["owner"] == "phone"
    assert lease1["nasShouldConnect"] is False
    assert lease1["phoneConnected"] is True
    assert lease1["phoneAgeSec"] == 45.0

    # 3. Phone explicitly disconnects -> NAS fails over immediately
    host_file.write_text(json.dumps({"ts": now - 10.0, "connected": False}), encoding="utf-8")
    lease2 = evaluate_master_lease(tmp_path, now_ts=now, phone_timeout_sec=1200.0)
    assert lease2["owner"] == "nas_failover"
    assert lease2["nasShouldConnect"] is True
    assert lease2["reason"] == "phone_disconnected"

    # 4. Phone crashed / out of range (last heartbeat connected=True, 25m ago >= 20m timeout) -> NAS fails over
    host_file.write_text(json.dumps({"ts": now - 1500.0, "connected": True}), encoding="utf-8")
    lease3 = evaluate_master_lease(tmp_path, now_ts=now, phone_timeout_sec=1200.0)
    assert lease3["owner"] == "nas_failover"
    assert lease3["nasShouldConnect"] is True
    assert lease3["reason"] == "phone_heartbeat_stale"

    # 5. Phone returns online -> NAS immediately yields back to phone
    host_file.write_text(json.dumps({"ts": now - 3.0, "connected": True}), encoding="utf-8")
    lease4 = evaluate_master_lease(tmp_path, now_ts=now, phone_timeout_sec=1200.0)
    assert lease4["owner"] == "phone"
    assert lease4["nasShouldConnect"] is False

    # 6. Disabled failover timeout (<=0) forces NAS ownership; corrupt JSON falls back safely
    assert evaluate_master_lease(tmp_path, now_ts=now, phone_timeout_sec=0.0)["owner"] == "nas_forced"
    host_file.write_text("{corrupt", encoding="utf-8")
    assert evaluate_master_lease(tmp_path, now_ts=now, phone_timeout_sec=1200.0)["owner"] == "nas_default"

    # 7. Atomic NAS master state writer persists mode + reason cleanly
    write_nas_master_state(tmp_path, mode="standby", reason="phone_master_active", now_ts=now)
    saved = json.loads((tmp_path / NAS_MASTER_STATE_FILE).read_text(encoding="utf-8"))
    assert saved == {"mode": "standby", "reason": "phone_master_active", "ts": now}



