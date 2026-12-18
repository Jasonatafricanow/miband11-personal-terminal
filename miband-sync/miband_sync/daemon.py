"""Change-driven BLE/SPP daemon coordinator and RPK command dispatcher.

Extracted from CLI so state transitions (auto-push diffing, cooldowns, one-shot autoClose
fencing with arrival-timestamp verification, interactive-command cancellation, and atomic
state persistence) can be tested deterministically without physical Bluetooth hardware.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Callable

from .band_bridge import (
    build_band_summary,
    compact_summary_for_rpk,
    forward_band_dose_action,
    record_water_drink,
    resolve_sleep_cycle,
)
from .config import Config
from .desk_coach import DeskCoach, FocusSessionStore
from .football_bridge import build_football_summary, save_football_sprint_test
from .raw_store import HealthRawStore
from .workbench_bridge import (
    build_workbench_summary,
    forward_workbench_action,
    forward_workbench_decision,
)
from .xiaomi_v2 import build_health_calendar_events

logger = logging.getLogger("miband_sync.daemon")

HEALTH_PKG = "com.jason.healthband"
WORKBENCH_PKG = "com.jason.workbench"

VOLATILE_HASH_KEYS = frozenset({"updatedAt", "autoClose", "actionResult", "updatedSeq", "nutritionOnline"})
VOLATILE_DIET_KEYS = frozenset({"lastMealAgo"})
# Ignore +-1 numeric stress jitter in content_hash so normal readings don't trigger extra band wakes;
# tier transitions (`stressLevel`: calm <-> warn <-> high) still hash and push promptly!
VOLATILE_SLEEP_KEYS = frozenset({"stress", "stressAvg", "lastSleepAgo"})


def content_hash(obj: dict[str, Any]) -> str:
    """Stable SHA-256 content hash ignoring volatile timestamps and control flags."""
    clean = {}
    for k, v in obj.items():
        if k in VOLATILE_HASH_KEYS:
            continue
        if k == "diet" and isinstance(v, dict):
            clean[k] = {dk: dv for dk, dv in v.items() if dk not in VOLATILE_DIET_KEYS}
        elif k == "sleep" and isinstance(v, dict):
            clean[k] = {sk: sv for sk, sv in v.items() if sk not in VOLATILE_SLEEP_KEYS}
        else:
            clean[k] = v
    return hashlib.sha256(
        json.dumps(clean, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


class AutoPushStateStore:
    """Atomic JSON persistence (fsync + os.replace) for synced hashes & persisted sweep/sync clocks."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def _load_raw(self) -> dict[str, Any]:
        try:
            if self.path.is_file():
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    return raw
        except Exception as exc:
            logger.warning("Failed to load auto-push state %s: %s", self.path, exc)
        return {}

    def load(self) -> dict[str, str]:
        raw = self._load_raw()
        return {str(k): str(v) for k, v in raw.items() if not str(k).startswith("_") and isinstance(v, str)}

    def load_meta(self) -> dict[str, Any]:
        raw = self._load_raw()
        meta = raw.get("_meta")
        return dict(meta) if isinstance(meta, dict) else {}

    def save(self, hashes: dict[str, str], meta: dict[str, Any] | None = None) -> None:
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            out: dict[str, Any] = dict(hashes)
            if meta is None:
                prev_meta = self.load_meta()
                if prev_meta:
                    out["_meta"] = prev_meta
            elif meta:
                out["_meta"] = meta
            data = json.dumps(out, ensure_ascii=False, indent=2) + "\n"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        except Exception as exc:
            logger.warning("Failed to persist auto-push state %s: %s", self.path, exc)
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


class AutoPushCoordinator:
    """Race-safe coordinator for change-driven QuickApp wakes and one-shot autoClose replies.

    Invariants:
    - `autoClose=True` is ONLY returned when this daemon initiated `launch_rpk(pkg)` AND the
      incoming `get_summary`/`wb_today` arrived AFTER `armed_at` and within `auto_close_window_sec`
      (default 6s) AND no interactive user command arrived in between.
    - Manual QuickApp opens (including messages queued before `launch_rpk`) or interactive commands
      (`log_dose`, `wb_action`, `wb_decision`) NEVER receive `autoClose=True`.
    - Failed `launch_rpk` calls do NOT arm `autoClose` and only apply a short retry backoff
      (`failed_retry_sec`), leaving `last_hashes` unchanged so the next cycle retries cleanly.
    """

    def __init__(
        self,
        state_store: AutoPushStateStore,
        *,
        cooldown_sec: float = 300.0,
        auto_close_window_sec: float = 6.0,
        failed_retry_sec: float = 30.0,
        queue_sweep_interval_sec: float = 5400.0,
    ) -> None:
        self.state_store = state_store
        self.cooldown_sec = float(cooldown_sec)
        self.auto_close_window_sec = float(auto_close_window_sec)
        self.failed_retry_sec = float(failed_retry_sec)
        self.queue_sweep_interval_sec = float(queue_sweep_interval_sec)
        self.last_hashes: dict[str, str] = state_store.load()
        self._meta: dict[str, Any] = state_store.load_meta()
        self._next_allowed_ts: dict[str, float] = {}
        self._last_sweep_ts: dict[str, float] = {}
        # Restore persisted sweep epochs into monotonic time so daemon restarts or
        # brief study walk-away reconnects never fire redundant double QuickApp wakes!
        sweep_map = self._meta.get("sweep") if isinstance(self._meta.get("sweep"), dict) else {}
        now_wall = time.time()
        now_mono = time.monotonic()
        for pkg, ep in sweep_map.items():
            try:
                age = max(0.0, now_wall - float(ep))
                if age < max(self.queue_sweep_interval_sec * 2.0, 86400.0):
                    self._last_sweep_ts[str(pkg)] = now_mono - age
            except (TypeError, ValueError):
                pass
        # Maps pkg -> (armed_at, deadline)
        self._pending_auto_close: dict[str, tuple[float, float]] = {}

    def _persist_meta(self) -> None:
        self.state_store.save(self.last_hashes, meta=self._meta)

    def get_meta_section(self, key: str) -> dict[str, Any]:
        val = self._meta.get(key)
        return dict(val) if isinstance(val, dict) else {}

    def set_meta_section(self, key: str, value: dict[str, Any]) -> None:
        self._meta[key] = dict(value)
        self._persist_meta()

    def get_last_health_sync_age(self, *, now_wall: float | None = None) -> float:
        cur = time.time() if now_wall is None else float(now_wall)
        ep = self._meta.get("healthSyncEpoch")
        if ep is None:
            return 1e9
        try:
            return max(0.0, cur - float(ep))
        except (TypeError, ValueError):
            return 1e9

    def note_health_sync(self, *, now_wall: float | None = None) -> None:
        cur = time.time() if now_wall is None else float(now_wall)
        self._meta["healthSyncEpoch"] = round(cur, 1)
        self._persist_meta()

    def reset_connection_state(self) -> None:
        """Clear transient per-connection auto-close state on reconnect.

        Preserves `_last_sweep_ts` so brief BT reconnect blips do not spam-wake
        every QuickApp with an immediate queue sweep.
        """
        self._pending_auto_close.clear()

    def prune_expired(self, now: float) -> None:
        expired = [pkg for pkg, (_armed, dl) in self._pending_auto_close.items() if now > dl]
        for pkg in expired:
            self._pending_auto_close.pop(pkg, None)

    def has_active_wake(self, now: float) -> bool:
        self.prune_expired(now)
        return bool(self._pending_auto_close)

    def can_launch(self, pkg: str, now: float) -> bool:
        return now >= self._next_allowed_ts.get(pkg, -1e9)

    def needs_push(self, pkg: str, payload_hash: str) -> bool:
        return self.last_hashes.get(pkg) != payload_hash

    def needs_queue_sweep(self, pkg: str, now: float) -> bool:
        if self.queue_sweep_interval_sec <= 0:
            return False
        last = self._last_sweep_ts.get(pkg)
        if last is None:
            return True
        return (now - last) >= self.queue_sweep_interval_sec

    def note_sync_activity(self, pkg: str, now: float) -> None:
        self._last_sweep_ts[pkg] = now
        sweep_map = self._meta.setdefault("sweep", {})
        if isinstance(sweep_map, dict):
            sweep_map[pkg] = round(time.time(), 1)
            self._persist_meta()

    def extend_auto_close(self, pkg: str, now: float, extra_sec: float = 3.0) -> None:
        entry = self._pending_auto_close.get(pkg)
        if entry is not None:
            armed_at, dl = entry
            self._pending_auto_close[pkg] = (armed_at, max(dl, now + extra_sec))

    def record_launch_started(self, pkg: str, armed_at: float, finish_at: float | None = None) -> None:
        base = armed_at if finish_at is None else max(armed_at, finish_at)
        self._pending_auto_close[pkg] = (armed_at, base + self.auto_close_window_sec)
        self._next_allowed_ts[pkg] = base + self.cooldown_sec
        self._last_sweep_ts[pkg] = base
        sweep_map = self._meta.setdefault("sweep", {})
        if isinstance(sweep_map, dict):
            sweep_map[pkg] = round(time.time(), 1)
            self._persist_meta()

    def record_launch_failed(self, pkg: str, now: float) -> None:
        self._pending_auto_close.pop(pkg, None)
        self._next_allowed_ts[pkg] = now + self.failed_retry_sec

    def cancel_auto_close(self, pkg: str) -> None:
        self._pending_auto_close.pop(pkg, None)
        mw = self._meta.get("mobileWake")
        if isinstance(mw, dict) and pkg in mw and isinstance(mw[pkg], dict):
            if float(mw[pkg].get("deadline") or 0.0) > 0:
                mw[pkg]["deadline"] = 0.0
                self._persist_meta()

    def can_mobile_launch(
        self,
        pkg: str,
        now_wall: float | None = None,
        *,
        cooldown_sec: float = 300.0,
    ) -> bool:
        """Wall-clock cooldown gate for phone-bridged `launch_rpk` silent watchface syncs."""
        cur = time.time() if now_wall is None else float(now_wall)
        mw = self._meta.get("mobileWake")
        if not isinstance(mw, dict):
            return True
        ent = mw.get(pkg)
        if not isinstance(ent, dict):
            return True
        last_at = float(ent.get("lastLaunchAt") or 0.0)
        return (cur - last_at) >= float(cooldown_sec)

    def arm_mobile_auto_close(
        self,
        pkg: str,
        now_wall: float | None = None,
        *,
        window_sec: float = 25.0,
    ) -> None:
        """Persist a short one-shot autoClose window across stateless HTTP mobile proxy requests."""
        cur = time.time() if now_wall is None else float(now_wall)
        mw = self._meta.setdefault("mobileWake", {})
        if not isinstance(mw, dict):
            mw = {}
            self._meta["mobileWake"] = mw
        mw[pkg] = {
            "armedAt": round(cur, 1),
            "deadline": round(cur + float(window_sec), 1),
            "lastLaunchAt": round(cur, 1),
        }
        self._persist_meta()

    def consume_mobile_auto_close(self, pkg: str, now_wall: float | None = None) -> bool:
        """Consume a persisted mobile autoClose window if still active (one-shot)."""
        cur = time.time() if now_wall is None else float(now_wall)
        mw = self._meta.get("mobileWake")
        if not isinstance(mw, dict):
            return False
        ent = mw.get(pkg)
        if not isinstance(ent, dict):
            return False
        dl = float(ent.get("deadline") or 0.0)
        if dl <= 0.0:
            return False
        ent["deadline"] = 0.0
        self._persist_meta()
        return cur <= dl

    def consume_auto_close(self, pkg: str, now: float, *, rx_ts: float | None = None) -> bool:
        """Consume one-shot autoClose only if message arrived after launch and before deadline.

        If `rx_ts < armed_at` (a pre-queued manual QuickApp open that arrived before the daemon
        initiated `launch_rpk`), cancel auto-close and return False so the user's manual session
        is never closed.
        """
        entry = self._pending_auto_close.pop(pkg, None)
        if entry is None:
            return False
        armed_at, dl = entry
        if rx_ts is not None and rx_ts < armed_at:
            return False
        check_ts = now if rx_ts is None else max(now, rx_ts)
        return check_ts <= dl

    def mark_synced(self, pkg: str, payload_hash: str) -> None:
        if self.last_hashes.get(pkg) != payload_hash:
            self.last_hashes[pkg] = payload_hash
            self.state_store.save(self.last_hashes, meta=self._meta)


async def maybe_auto_push_once(
    client: Any,
    store: HealthRawStore,
    config: Config,
    coordinator: AutoPushCoordinator,
    installed_pkgs: set[str],
    *,
    now: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    idle_mode: bool = False,
    build_health_fn: Callable[[HealthRawStore, Config], dict[str, Any]] = build_band_summary,
    build_wb_fn: Callable[[Config], dict[str, Any]] = build_workbench_summary,
) -> tuple[str | None, bool]:
    """Check QuickApp payloads for changes and launch at most one QuickApp for silent sync.

    Always reads fresh timestamps around `launch_rpk` via `clock` (when `now` is not pinned by a
    test) so slow upstream HTTP builds cannot prematurely expire `auto_close_window_sec`.
    """
    check_now = clock() if now is None else now
    if coordinator.has_active_wake(check_now):
        return None, False

    candidates: list[tuple[str, str]] = []

    if HEALTH_PKG in installed_pkgs and coordinator.can_launch(HEALTH_PKG, check_now):
        h_sum = await asyncio.to_thread(build_health_fn, store, config)
        # Skip auto-push when nutrition-tracker-mcp is transiently unreachable so blank data
        # never overwrites the wrist cache.
        if h_sum.get("ok") and h_sum.get("nutritionOnline", True):
            h_hash = content_hash(h_sum)
            if coordinator.needs_push(HEALTH_PKG, h_hash):
                candidates.append((HEALTH_PKG, "changed"))
            elif not idle_mode and coordinator.needs_queue_sweep(HEALTH_PKG, check_now):
                candidates.append((HEALTH_PKG, "queue_sweep"))

    if WORKBENCH_PKG in installed_pkgs and coordinator.can_launch(WORKBENCH_PKG, check_now):
        wb_sum = await asyncio.to_thread(build_wb_fn, config)
        if wb_sum.get("ok"):
            w_hash = content_hash(wb_sum)
            if coordinator.needs_push(WORKBENCH_PKG, w_hash):
                candidates.append((WORKBENCH_PKG, "changed"))
            elif not idle_mode and coordinator.needs_queue_sweep(WORKBENCH_PKG, check_now):
                candidates.append((WORKBENCH_PKG, "queue_sweep"))

    if not candidates:
        return None, False

    pkg, reason = candidates[0]
    more_pending = len(candidates) > 1
    armed_at = clock() if now is None else now
    try:
        launched = await client.launch_rpk(pkg)
    except Exception as exc:
        logger.warning("Auto-push launch_rpk(%s) raised: %s", pkg, exc)
        coordinator.record_launch_failed(pkg, clock() if now is None else now)
        return None, more_pending

    finish_at = clock() if now is None else now
    if launched:
        coordinator.record_launch_started(pkg, armed_at, finish_at)
        logger.info("Auto-push: %s (%s) -> launched for silent sync", pkg, reason)
        return pkg, more_pending

    coordinator.record_launch_failed(pkg, finish_at)
    logger.warning("Auto-push: %s launch_rpk returned False (retry in %.0fs)", pkg, coordinator.failed_retry_sec)
    return None, more_pending


async def handle_rpk_command(
    client: Any,
    store: HealthRawStore,
    config: Config,
    coordinator: AutoPushCoordinator,
    ref: Any,
    payload: bytes,
    *,
    sync_calendar: bool = False,
    now: float | None = None,
    rx_ts: float | None = None,
    build_health_fn: Callable[[HealthRawStore, Config], dict[str, Any]] = build_band_summary,
    build_wb_fn: Callable[[Config], dict[str, Any]] = build_workbench_summary,
    dose_fn: Callable[..., tuple[int, Any]] = forward_band_dose_action,
    wb_action_fn: Callable[..., tuple[int, dict[str, Any]]] = forward_workbench_action,
    wb_decision_fn: Callable[..., tuple[int, dict[str, Any]]] = forward_workbench_decision,
) -> dict[str, Any]:
    """Process a single incoming RPK message and return metadata about what happened."""
    now_m = time.monotonic() if now is None else now
    try:
        msg = json.loads(payload.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        msg = {}
    if not isinstance(msg, dict):
        msg = {}

    cmd_name = msg.get("cmd") or msg.get("action")
    pkg_id = ref.app_id if ref else ""
    logger.info("Live RPK command from %s: %s", pkg_id or "?", msg)

    result: dict[str, Any] = {
        "cmd": cmd_name,
        "pkg": pkg_id,
        "auto_closed": False,
        "calendar_invalidated": False,
    }

    if cmd_name == "log_dose" and msg.get("medication"):
        if msg.get("fromQueue"):
            coordinator.extend_auto_close(pkg_id or HEALTH_PKG, now_m, extra_sec=3.0)
        else:
            # Interactive user tap: never auto-close this app
            coordinator.cancel_auto_close(pkg_id or HEALTH_PKG)
        dose_kwargs: dict[str, Any] = {
            "medication": str(msg["medication"]),
            "amount": str(msg.get("amount") or "1份"),
        }
        raw_ev = msg["eventId"] if "eventId" in msg else msg.get("event_id")
        if raw_ev is not None and not isinstance(raw_ev, bool) and str(raw_ev).strip() != "":
            dose_kwargs["event_id"] = str(raw_ev).strip()
        raw_t = msg["tsMs"] if "tsMs" in msg else msg.get("ts")
        if raw_t is not None and not isinstance(raw_t, bool):
            try:
                t_int = int(raw_t)
                t_ms = t_int if t_int > 10_000_000_000 else t_int * 1000
                if 1_577_836_800_000 <= t_ms <= 4_102_444_800_000:
                    dose_kwargs["taken_at_ms"] = t_ms
            except (TypeError, ValueError):
                pass
        status, _resp = await asyncio.to_thread(
            dose_fn,
            config,
            **dose_kwargs,
        )
        logger.info("Forwarded band dose check-in %s -> HTTP %s", msg["medication"], status)
        summary = await asyncio.to_thread(build_health_fn, store, config)
        if summary.get("nutritionOnline", True):
            coordinator.mark_synced(HEALTH_PKG, content_hash(summary))
        coordinator.note_sync_activity(HEALTH_PKG, now_m)
        if ref:
            await client.reply_rpk_json(ref, compact_summary_for_rpk(summary))
        if sync_calendar:
            events = build_health_calendar_events(summary, config.tzinfo)
            await client.sync_calendar_events(events)
            result["calendar_invalidated"] = True
        return result

    if cmd_name == "log_water":
        if msg.get("fromQueue"):
            coordinator.extend_auto_close(pkg_id or HEALTH_PKG, now_m, extra_sec=3.0)
        else:
            coordinator.cancel_auto_close(pkg_id or HEALTH_PKG)
        abs_raw = msg.get("absCount")
        abs_count: int | None = None
        if abs_raw is not None:
            try:
                abs_count = max(0, min(99, int(abs_raw)))
            except (TypeError, ValueError):
                abs_count = None
        try:
            delta = int(msg.get("delta") or 1)
        except (TypeError, ValueError):
            delta = 1
        delta = max(1, min(20, delta))
        req_cycle = str(msg.get("cycleKey") or "").strip()
        summary_now = await asyncio.to_thread(build_health_fn, store, config)
        active_cycle = str(((summary_now.get("cycle") or {}).get("key")) or "")
        target_cycle = active_cycle or req_cycle or resolve_sleep_cycle(
            store, config, today_str=str((summary_now.get("diet") or {}).get("date") or "")
        )["key"]
        # Only credit into current cycle if request matches current cycle (or had no cycleKey)
        if not req_cycle or req_cycle == target_cycle:
            water_state = await asyncio.to_thread(
                record_water_drink,
                config.data_dir,
                target_cycle,
                delta=delta,
                abs_count=abs_count,
                tz=config.tzinfo,
            )
            logger.info(
                "Recorded band water (abs=%s, delta=%d, cycle=%s -> count=%d, rem=%d)",
                abs_count,
                delta,
                target_cycle,
                water_state["count"],
                water_state["remaining"],
            )
        summary = await asyncio.to_thread(build_health_fn, store, config)
        # Only mark HEALTH_PKG synced when the command actually came from HEALTH_PKG;
        # cross-app log_water (e.g. from com.jason.focus) must leave HEALTH_PKG dirty
        # so AutoPush syncs the new water count to the watchface & Health QuickApp!
        if (pkg_id or HEALTH_PKG) == HEALTH_PKG:
            if summary.get("nutritionOnline", True):
                coordinator.mark_synced(HEALTH_PKG, content_hash(summary))
            coordinator.note_sync_activity(HEALTH_PKG, now_m)
        if ref:
            await client.reply_rpk_json(ref, compact_summary_for_rpk(summary))
        return result

    if cmd_name == "get_summary":
        summary = await asyncio.to_thread(build_health_fn, store, config)
        if summary.get("nutritionOnline", True):
            coordinator.mark_synced(HEALTH_PKG, content_hash(summary))
        coordinator.note_sync_activity(HEALTH_PKG, now_m)
        if coordinator.consume_auto_close(pkg_id or HEALTH_PKG, now_m, rx_ts=rx_ts) or coordinator.consume_mobile_auto_close(pkg_id or HEALTH_PKG):
            summary = dict(summary, autoClose=True)
            result["auto_closed"] = True
            logger.info("Replying get_summary with autoClose=True")
        if ref:
            await client.reply_rpk_json(ref, compact_summary_for_rpk(summary))
        return result

    if cmd_name == "wb_today":
        wb = await asyncio.to_thread(build_wb_fn, config)
        if wb.get("ok"):
            coordinator.mark_synced(WORKBENCH_PKG, content_hash(wb))
        coordinator.note_sync_activity(WORKBENCH_PKG, now_m)
        if coordinator.consume_auto_close(pkg_id or WORKBENCH_PKG, now_m, rx_ts=rx_ts) or coordinator.consume_mobile_auto_close(pkg_id or WORKBENCH_PKG):
            wb = dict(wb, autoClose=True)
            result["auto_closed"] = True
            logger.info("Replying wb_today with autoClose=True")
        if ref:
            await client.reply_rpk_json(ref, wb)
        return result

    if cmd_name == "wb_action":
        if msg.get("fromQueue"):
            coordinator.extend_auto_close(pkg_id or WORKBENCH_PKG, now_m, extra_sec=3.0)
        else:
            coordinator.cancel_auto_close(pkg_id or WORKBENCH_PKG)
        status, wb = await asyncio.to_thread(
            wb_action_fn,
            config,
            action=str(msg.get("action") or ""),
            task_id=str(msg.get("taskId") or msg.get("task_id") or ""),
            reason=str(msg.get("reason") or ""),
        )
        logger.info("Forwarded WorkBench action %s -> HTTP %s", msg.get("action"), status)
        if wb.get("ok"):
            coordinator.mark_synced(WORKBENCH_PKG, content_hash(wb))
        coordinator.note_sync_activity(WORKBENCH_PKG, now_m)
        if ref:
            await client.reply_rpk_json(ref, wb)
        return result

    if cmd_name == "wb_caps":
        logger.info("BAND11_LUA_CAPS: %s", msg.get("caps") or "")
        return result

    if cmd_name == "fb_summary":
        fb = await asyncio.to_thread(build_football_summary, store, config)
        if ref:
            await client.reply_rpk_json(ref, fb)
        return result

    if cmd_name == "fb_save_test":
        saved = await asyncio.to_thread(save_football_sprint_test, config, msg)
        logger.info(
            "Saved wrist 15m sprint test: r1=%.2fs r2=%.2fs peak=%.2fg",
            saved["r1Dur"],
            saved["r2Dur"],
            max(saved["r1PeakG"], saved["r2PeakG"]),
        )
        fb = await asyncio.to_thread(build_football_summary, store, config, action_result="已入库更新基线")
        if ref:
            await client.reply_rpk_json(ref, fb)
        return result

    if cmd_name in ("focus_state", "focus_start", "focus_stop", "focus_break_done", "focus_kb_done"):
        from datetime import datetime as _dt

        local_day = _dt.now(config.tzinfo).strftime("%Y-%m-%d")
        fstore = FocusSessionStore(config.data_dir)
        action_res = ""
        if cmd_name == "focus_start":
            mins = int(msg.get("minutes") or 25)
            fstore.start_pomodoro(
                mins,
                title=str(msg.get("title") or ""),
                task_id=str(msg.get("taskId") or ""),
                local_day=local_day,
            )
            action_res = f"已开启 {mins} 分钟番茄钟"
            logger.info("Started wrist Pomodoro: %dm (%s)", mins, msg.get("title") or "自由专注")
        elif cmd_name == "focus_stop":
            act_prev = (fstore.snapshot().get("active") or {})
            start_ts = float(act_prev.get("startTs") or 0.0)
            act_rows, rhr_val = ([], 66)
            if start_ts > 0:
                act_rows, rhr_val = await asyncio.to_thread(
                    store.get_activity_window,
                    config.device_id,
                    int(start_ts * 1000),
                    int(time.time() * 1000),
                )
            _snap, scored = fstore.stop_pomodoro(
                activity_rows=act_rows,
                rhr=rhr_val,
                local_day=local_day,
            )
            if scored:
                action_res = f"结束 · 专注 {scored['score']}分({scored['grade']})"
                logger.info("Stopped Pomodoro early -> scored %d(%s): %s", scored["score"], scored["grade"], scored["summary"])
            else:
                action_res = "已结束番茄钟"
                logger.info("Stopped wrist Pomodoro")
        elif cmd_name == "focus_break_done":
            score = int(msg.get("activeScore") or 0)
            walk_steps = int(msg.get("walkSteps") or 0)
            walk_verified = msg.get("walkVerified")
            step_audit = str(msg.get("stepAudit") or "")
            fstore.record_break_done(
                active_score=score,
                walk_steps=walk_steps,
                walk_verified=bool(walk_verified) if walk_verified is not None else None,
                step_audit=step_audit,
                local_day=local_day,
            )
            DeskCoach(config.data_dir).mark_break_taken()
            walk_tag = f"已走{walk_steps}步" if walk_verified else (f"步数{walk_steps}" if walk_steps else "未检测到走动")
            if msg.get("drankWater"):
                summary_now = await asyncio.to_thread(build_health_fn, store, config)
                cyc_key = str(((summary_now.get("cycle") or {}).get("key")) or "") or resolve_sleep_cycle(
                    store, config, today_str=str((summary_now.get("diet") or {}).get("date") or "")
                )["key"]
                await asyncio.to_thread(record_water_drink, config.data_dir, cyc_key, delta=1, tz=config.tzinfo)
                action_res = f"拉伸完成 · {walk_tag} + 喝水+1"
            else:
                action_res = f"拉伸完成 · {walk_tag}"
            logger.info(
                "Completed 2-min guided break (score=%d, walk_steps=%d, walk_verified=%s, audit=%s, water=%s)",
                score,
                walk_steps,
                walk_verified,
                step_audit,
                bool(msg.get("drankWater")),
            )
        elif cmd_name == "focus_kb_done":
            reps = int(msg.get("reps") or 0)
            wkg = int(msg.get("weightKg") or 16)
            dur = int(msg.get("durationSec") or 120)
            peak_g = float(msg.get("peakG") or 0.0)
            pace = float(msg.get("paceRpm") or 0.0)
            fstore.record_kettlebell_done(
                reps=reps,
                weight_kg=wkg,
                duration_sec=dur,
                peak_g=peak_g,
                pace_rpm=pace,
                local_day=local_day,
            )
            DeskCoach(config.data_dir).mark_break_taken()
            action_res = f"壶铃入库 · {reps}次 ({reps * wkg}kg)"
            logger.info("Recorded 2-min Kettlebell: %d reps x %dkg (peak=%.2fg, pace=%.1f/m)", reps, wkg, peak_g, pace)

        wb_s = await asyncio.to_thread(build_wb_fn, config)
        now_slot = wb_s.get("nowSlot") if isinstance(wb_s, dict) else None
        bstate = await asyncio.to_thread(store.classify_band_activity_state, config.device_id)
        summary_h = await asyncio.to_thread(build_health_fn, store, config)
        wat = summary_h.get("water") if isinstance(summary_h, dict) else {}
        stress_info = await asyncio.to_thread(store.get_latest_stress, config.device_id)
        f_snap = fstore.snapshot()
        pending_alert = fstore.pop_pending_alert() if cmd_name == "focus_state" else None
        seated_eff = DeskCoach(config.data_dir).current_seated_minutes(band_state=bstate)
        reply = {
            "ok": True,
            "kind": "focus_state",
            "updatedAt": _dt.now(config.tzinfo).strftime("%H:%M"),
            "nowId": str((now_slot or {}).get("id") or ""),
            "nowTitle": str((now_slot or {}).get("title") or ""),
            "seatedMin": seated_eff,
            "bandState": str(bstate.get("state") or "UNKNOWN"),
            "waterRem": int((wat or {}).get("remaining") if (wat or {}).get("remaining") is not None else 8),
            "waterCnt": int((wat or {}).get("count") or 0),
            "stressVal": stress_info.get("value"),
            "stressLevel": stress_info.get("level") or "none",
            "stressHint": stress_info.get("focusHint") or "",
            "stressRecMin": int(stress_info.get("recMin") or 0),
            "actionResult": action_res,
            "pendingAlert": pending_alert,
            **f_snap,
        }
        if ref:
            await client.reply_rpk_json(ref, reply)
        return result

    if cmd_name == "wb_decision":
        if msg.get("fromQueue"):
            coordinator.extend_auto_close(pkg_id or WORKBENCH_PKG, now_m, extra_sec=3.0)
        else:
            coordinator.cancel_auto_close(pkg_id or WORKBENCH_PKG)
        status, wb = await asyncio.to_thread(
            wb_decision_fn,
            config,
            request_id=str(msg.get("requestId") or msg.get("request_id") or ""),
            item_type=str(msg.get("itemType") or "human_action"),
            decision=str(msg.get("decision") or ""),
            label=str(msg.get("label") or ""),
        )
        logger.info("Recorded WorkBench wrist decision %s (%s) -> %s", msg.get("requestId"), msg.get("decision"), status)
        if wb.get("ok"):
            coordinator.mark_synced(WORKBENCH_PKG, content_hash(wb))
        coordinator.note_sync_activity(WORKBENCH_PKG, now_m)
        if ref:
            await client.reply_rpk_json(ref, wb)
        return result

    return result


class SmartSpo2Scheduler:
    """Context-aware, ultra-low-power SpO2 rest-window scheduler for Mi Band 11.

    Mi Band 11 firmware (4.100.161) ignores custom `interval` values and rejects
    `mode=SLEEP_ONLY`, exposing only binary `mode=0 (OFF)` vs `mode=2 (ALL_DAY)`.
    Empirically, switching `mode=0 -> mode=2` while the wrist is stationary triggers
    a background SpO2 reading within ~90-130 seconds.

    To avoid continuous red-LED battery drain while keeping watchface `氧XX` fresh:
    - Never opens during `ACTIVE`, `OFF_WRIST`, or `UNKNOWN`.
    - During `AWAKE_SEDENTARY` (>=10m seated, <=5 recent steps), waits `awake_interval_sec`
      (default 90m) and prefers moments when the PC is briefly idle (`idleSec >= 20s`)
      or locked/offline (falling back after `pc_busy_grace_sec` = 20m so continuous typing
      never starves measurements indefinitely).
    - During `SLEEP`, uses a relaxed `sleep_interval_sec` (default 180m) so overnight
      blood oxygen is sampled ~2-3 times with negligible drain.
    - Opens `mode=2` for `window_sec` (default 240s = 4m), then immediately shuts off
      `mode=0`. Persists `windowOpen` to `auto_push_state.json` so any disconnect or
      daemon restart mid-window immediately closes `mode=0` on reconnect (zero LED leak).
    """

    META_KEY = "spo2"

    def __init__(
        self,
        coordinator: AutoPushCoordinator,
        *,
        awake_interval_sec: float = 5400.0,
        sleep_interval_sec: float = 10800.0,
        window_sec: float = 240.0,
        min_sedentary_min: int = 10,
        max_recent_steps: int = 5,
        pc_idle_prefer_sec: float = 20.0,
        pc_busy_grace_sec: float = 1200.0,
    ) -> None:
        self.coordinator = coordinator
        self.awake_interval_sec = float(awake_interval_sec)
        self.sleep_interval_sec = float(sleep_interval_sec)
        self.window_sec = float(window_sec)
        self.min_sedentary_min = int(min_sedentary_min)
        self.max_recent_steps = int(max_recent_steps)
        self.pc_idle_prefer_sec = float(pc_idle_prefer_sec)
        self.pc_busy_grace_sec = float(pc_busy_grace_sec)
        saved = coordinator.get_meta_section(self.META_KEY)
        self.window_open: bool = bool(saved.get("windowOpen", False))
        self.opened_at: float = float(saved.get("openedAt") or 0.0)
        self.last_done_at: float = float(saved.get("lastDoneAt") or 0.0)

    def _save(self) -> None:
        self.coordinator.set_meta_section(
            self.META_KEY,
            {
                "windowOpen": self.window_open,
                "openedAt": round(self.opened_at, 1),
                "lastDoneAt": round(self.last_done_at, 1),
            },
        )

    def needs_recovery_close(self) -> bool:
        """Return True on connect/reconnect if a previous open window was left unclosed."""
        return self.window_open

    def should_close_window(self, *, now_wall: float | None = None) -> bool:
        if not self.window_open:
            return False
        cur = time.time() if now_wall is None else float(now_wall)
        return (cur - self.opened_at) >= self.window_sec

    def should_open_window(
        self,
        band_state_info: dict[str, Any],
        pc_presence: dict[str, Any] | None = None,
        *,
        latest_spo2_ts_ms: int | None = None,
        now_wall: float | None = None,
    ) -> tuple[bool, str]:
        if self.window_open:
            return False, "already_open"

        cur = time.time() if now_wall is None else float(now_wall)
        state = str((band_state_info or {}).get("state") or "UNKNOWN")
        if state not in ("AWAKE_SEDENTARY", "SLEEP"):
            return False, f"state={state}"

        eff_interval = self.sleep_interval_sec if state == "SLEEP" else self.awake_interval_sec
        last_ref = self.last_done_at
        if latest_spo2_ts_ms and latest_spo2_ts_ms > 0:
            last_ref = max(last_ref, float(latest_spo2_ts_ms) / 1000.0)

        if last_ref > 0:
            elapsed = cur - last_ref
            if elapsed < eff_interval:
                return False, f"cooldown({int(eff_interval - elapsed)}s)"
            overdue = elapsed - eff_interval
        else:
            overdue = 0.0

        if state == "SLEEP":
            return True, "sleep_rest"

        # AWAKE_SEDENTARY stillness gating
        sed_min = int(band_state_info.get("sedentary_minutes") or 0)
        steps = band_state_info.get("steps")
        if sed_min < self.min_sedentary_min:
            return False, f"sedentary_short({sed_min}m)"
        if steps is not None and int(steps) > self.max_recent_steps:
            return False, f"recent_steps({int(steps)})"

        if isinstance(pc_presence, dict) and not pc_presence.get("locked", False):
            idle_sec = float(pc_presence.get("idleSec") or 0.0)
            if idle_sec < self.pc_idle_prefer_sec:
                if overdue < self.pc_busy_grace_sec:
                    return False, f"pc_typing(idle={int(idle_sec)}s,overdue={int(overdue)}s)"
                return True, "sedentary_grace"
            return True, f"sedentary_pc_still(idle={int(idle_sec)}s)"

        return True, "sedentary_rest"

    def mark_opened(self, *, now_wall: float | None = None) -> None:
        cur = time.time() if now_wall is None else float(now_wall)
        self.window_open = True
        self.opened_at = cur
        self._save()

    def mark_closed(self, *, now_wall: float | None = None, count_as_done: bool = True) -> None:
        cur = time.time() if now_wall is None else float(now_wall)
        self.window_open = False
        self.opened_at = 0.0
        if count_as_done:
            self.last_done_at = cur
        self._save()


MOBILE_HOST_STATE_FILE = "mobile_host_state.json"
NAS_MASTER_STATE_FILE = "nas_master_state.json"


def evaluate_master_lease(
    data_dir: Path,
    *,
    now_ts: float | None = None,
    phone_timeout_sec: float = 1200.0,
) -> dict[str, Any]:
    """Arbitrate single-master RFCOMM Channel 5 ownership between Phone Bridge and NAS Standby.

    - If `phone_timeout_sec <= 0` or no `mobile_host_state.json` exists -> NAS connects normally (`nas_default`).
    - If Phone Bridge reported `connected=True` within `phone_timeout_sec` (default 20 min) ->
      Phone holds the lease (`owner="phone"`, `nasShouldConnect=False`); NAS stays in silent standby
      so there is ZERO Bluetooth RFCOMM contention.
    - If Phone Bridge explicitly disconnected (`connected=False`) or heartbeat aged past `phone_timeout_sec` ->
      NAS automatically fails over (`owner="nas_failover"`, `nasShouldConnect=True`) until phone returns.
    """
    cur = float(time.time() if now_ts is None else now_ts)
    if phone_timeout_sec <= 0:
        return {
            "owner": "nas_forced",
            "nasShouldConnect": True,
            "phoneConnected": False,
            "phoneAgeSec": None,
            "reason": "failover_lease_disabled",
        }

    p = Path(data_dir) / MOBILE_HOST_STATE_FILE
    if not p.is_file():
        return {
            "owner": "nas_default",
            "nasShouldConnect": True,
            "phoneConnected": False,
            "phoneAgeSec": None,
            "reason": "no_phone_bridge_registered",
        }
    try:
        rec = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(rec, dict):
            raise ValueError("not dict")
    except Exception:
        return {
            "owner": "nas_default",
            "nasShouldConnect": True,
            "phoneConnected": False,
            "phoneAgeSec": None,
            "reason": "phone_state_unreadable",
        }

    phone_ts = float(rec.get("ts") or 0.0)
    age = max(0.0, cur - phone_ts) if phone_ts > 0.0 else 1e9
    phone_conn = bool(rec.get("connected", False))
    if phone_conn and age < float(phone_timeout_sec):
        return {
            "owner": "phone",
            "nasShouldConnect": False,
            "phoneConnected": True,
            "phoneAgeSec": round(age, 1),
            "reason": "phone_master_active",
        }
    reason = "phone_disconnected" if not phone_conn else "phone_heartbeat_stale"
    return {
        "owner": "nas_failover",
        "nasShouldConnect": True,
        "phoneConnected": phone_conn,
        "phoneAgeSec": round(age, 1) if phone_ts > 0.0 else None,
        "reason": reason,
    }


def write_nas_master_state(data_dir: Path, *, mode: str, reason: str, now_ts: float | None = None) -> None:
    """Persist lightweight NAS standby/failover state atomically for dashboard & Agent visibility."""
    path = Path(data_dir) / NAS_MASTER_STATE_FILE
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    cur = float(time.time() if now_ts is None else now_ts)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {"mode": str(mode), "reason": str(reason), "ts": round(cur, 1)},
            ensure_ascii=False,
            indent=2,
        ) + "\n"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass

