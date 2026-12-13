"""Change-driven BLE/SPP daemon coordinator and RPK command dispatcher.

Extracted from CLI so state transitions (auto-push diffing, cooldowns, one-shot autoClose
fencing, interactive-command cancellation, and atomic state persistence) can be tested
deterministically without physical Bluetooth hardware.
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

from .band_bridge import build_band_summary, forward_band_dose_action
from .config import Config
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

VOLATILE_HASH_KEYS = frozenset({"updatedAt", "autoClose", "actionResult", "updatedSeq"})


def content_hash(obj: dict[str, Any]) -> str:
    """Stable SHA-256 content hash ignoring volatile timestamps and control flags."""
    clean = {k: v for k, v in obj.items() if k not in VOLATILE_HASH_KEYS}
    return hashlib.sha256(
        json.dumps(clean, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


class AutoPushStateStore:
    """Atomic JSON persistence for last synced QuickApp payload hashes."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> dict[str, str]:
        try:
            if self.path.is_file():
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    return {str(k): str(v) for k, v in raw.items()}
        except Exception as exc:
            logger.warning("Failed to load auto-push state %s: %s", self.path, exc)
        return {}

    def save(self, hashes: dict[str, str]) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(hashes, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, self.path)
        except Exception as exc:
            logger.warning("Failed to persist auto-push state %s: %s", self.path, exc)


class AutoPushCoordinator:
    """Race-safe coordinator for change-driven QuickApp wakes and one-shot autoClose replies.

    Invariants:
    - `autoClose=True` is ONLY returned when this daemon initiated `launch_rpk(pkg)` within
      `auto_close_window_sec` (default 6s) AND no interactive user command arrived in between.
    - Manual QuickApp opens (no armed window) or interactive commands (`log_dose`, `wb_action`,
      `wb_decision`) NEVER receive `autoClose=True`, and interactive commands cancel any armed
      auto-close window immediately.
    - Failed `launch_rpk` calls do NOT arm `autoClose` and only apply a short retry backoff
      (`failed_retry_sec`), leaving `last_hashes` unchanged so the next cycle retries cleanly.
    """

    def __init__(
        self,
        state_store: AutoPushStateStore,
        *,
        cooldown_sec: float = 180.0,
        auto_close_window_sec: float = 6.0,
        failed_retry_sec: float = 30.0,
    ) -> None:
        self.state_store = state_store
        self.cooldown_sec = float(cooldown_sec)
        self.auto_close_window_sec = float(auto_close_window_sec)
        self.failed_retry_sec = float(failed_retry_sec)
        self.last_hashes: dict[str, str] = state_store.load()
        self._next_allowed_ts: dict[str, float] = {}
        self._pending_auto_close: dict[str, float] = {}

    def reset_connection_state(self) -> None:
        """Clear transient per-connection auto-close state on reconnect."""
        self._pending_auto_close.clear()

    def prune_expired(self, now: float) -> None:
        expired = [pkg for pkg, dl in self._pending_auto_close.items() if now > dl]
        for pkg in expired:
            self._pending_auto_close.pop(pkg, None)

    def has_active_wake(self, now: float) -> bool:
        self.prune_expired(now)
        return bool(self._pending_auto_close)

    def can_launch(self, pkg: str, now: float) -> bool:
        return now >= self._next_allowed_ts.get(pkg, -1e9)

    def needs_push(self, pkg: str, payload_hash: str) -> bool:
        return self.last_hashes.get(pkg) != payload_hash

    def record_launch_started(self, pkg: str, now: float) -> None:
        self._pending_auto_close[pkg] = now + self.auto_close_window_sec
        self._next_allowed_ts[pkg] = now + self.cooldown_sec

    def record_launch_failed(self, pkg: str, now: float) -> None:
        self._pending_auto_close.pop(pkg, None)
        self._next_allowed_ts[pkg] = now + self.failed_retry_sec

    def cancel_auto_close(self, pkg: str) -> None:
        self._pending_auto_close.pop(pkg, None)

    def consume_auto_close(self, pkg: str, now: float) -> bool:
        dl = self._pending_auto_close.pop(pkg, None)
        return dl is not None and now <= dl

    def mark_synced(self, pkg: str, payload_hash: str) -> None:
        if self.last_hashes.get(pkg) != payload_hash:
            self.last_hashes[pkg] = payload_hash
            self.state_store.save(self.last_hashes)


async def maybe_auto_push_once(
    client: Any,
    store: HealthRawStore,
    config: Config,
    coordinator: AutoPushCoordinator,
    installed_pkgs: set[str],
    *,
    now: float | None = None,
    build_health_fn: Callable[[HealthRawStore, Config], dict[str, Any]] = build_band_summary,
    build_wb_fn: Callable[[Config], dict[str, Any]] = build_workbench_summary,
) -> tuple[str | None, bool]:
    """Check QuickApp payloads for changes and launch at most one QuickApp for silent sync.

    Returns `(launched_pkg, more_pending)` where `more_pending=True` signals the caller that
    another QuickApp also had changes queued and should be checked promptly after this wake completes.
    """
    now_m = time.monotonic() if now is None else now
    if coordinator.has_active_wake(now_m):
        return None, False

    candidates: list[tuple[str, str]] = []

    if HEALTH_PKG in installed_pkgs and coordinator.can_launch(HEALTH_PKG, now_m):
        h_sum = await asyncio.to_thread(build_health_fn, store, config)
        h_hash = content_hash(h_sum)
        if coordinator.needs_push(HEALTH_PKG, h_hash):
            candidates.append((HEALTH_PKG, h_hash))

    if WORKBENCH_PKG in installed_pkgs and coordinator.can_launch(WORKBENCH_PKG, now_m):
        wb_sum = await asyncio.to_thread(build_wb_fn, config)
        if wb_sum.get("ok"):
            w_hash = content_hash(wb_sum)
            if coordinator.needs_push(WORKBENCH_PKG, w_hash):
                candidates.append((WORKBENCH_PKG, w_hash))

    if not candidates:
        return None, False

    pkg, _ = candidates[0]
    more_pending = len(candidates) > 1
    try:
        launched = await client.launch_rpk(pkg)
    except Exception as exc:
        logger.warning("Auto-push launch_rpk(%s) raised: %s", pkg, exc)
        coordinator.record_launch_failed(pkg, now_m)
        return None, more_pending

    if launched:
        coordinator.record_launch_started(pkg, now_m)
        logger.info("Auto-push: %s changed -> launched for silent sync", pkg)
        return pkg, more_pending

    coordinator.record_launch_failed(pkg, now_m)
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
        # Interactive user tap: never auto-close this app
        coordinator.cancel_auto_close(pkg_id or HEALTH_PKG)
        status, _resp = await asyncio.to_thread(
            dose_fn,
            config,
            medication=str(msg["medication"]),
            amount=str(msg.get("amount") or "1份"),
        )
        logger.info("Forwarded band dose check-in %s -> HTTP %s", msg["medication"], status)
        summary = await asyncio.to_thread(build_health_fn, store, config)
        coordinator.mark_synced(HEALTH_PKG, content_hash(summary))
        if ref:
            await client.reply_rpk_json(ref, summary)
        if sync_calendar:
            events = build_health_calendar_events(summary, config.tzinfo)
            await client.sync_calendar_events(events)
            result["calendar_invalidated"] = True
        return result

    if cmd_name == "get_summary":
        summary = await asyncio.to_thread(build_health_fn, store, config)
        coordinator.mark_synced(HEALTH_PKG, content_hash(summary))
        if coordinator.consume_auto_close(pkg_id or HEALTH_PKG, now_m):
            summary = dict(summary, autoClose=True)
            result["auto_closed"] = True
            logger.info("Replying get_summary with autoClose=True")
        if ref:
            await client.reply_rpk_json(ref, summary)
        return result

    if cmd_name == "wb_today":
        wb = await asyncio.to_thread(build_wb_fn, config)
        if wb.get("ok"):
            coordinator.mark_synced(WORKBENCH_PKG, content_hash(wb))
        if coordinator.consume_auto_close(pkg_id or WORKBENCH_PKG, now_m):
            wb = dict(wb, autoClose=True)
            result["auto_closed"] = True
            logger.info("Replying wb_today with autoClose=True")
        if ref:
            await client.reply_rpk_json(ref, wb)
        return result

    if cmd_name == "wb_action":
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
        if ref:
            await client.reply_rpk_json(ref, wb)
        return result

    if cmd_name == "wb_caps":
        logger.info("BAND11_LUA_CAPS: %s", msg.get("caps") or "")
        return result

    if cmd_name == "wb_decision":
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
        if ref:
            await client.reply_rpk_json(ref, wb)
        return result

    return result
