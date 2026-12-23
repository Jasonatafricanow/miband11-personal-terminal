"""Change-driven BLE/SPP daemon coordinator and RPK command dispatcher.

Extracted from CLI so state transitions (auto-push diffing, cooldowns, one-shot autoClose
fencing with arrival-timestamp verification, interactive-command cancellation, and atomic
state persistence) can be tested deterministically without physical Bluetooth hardware.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

try:
    import fcntl as _fcntl  # type: ignore[import-not-found]
except ImportError:
    _fcntl = None  # Windows fallback (in-process RLock protects ThreadingHTTPServer threads)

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
from .xiaomi_v2 import BLE_TRANSPORT_ERRORS, build_health_calendar_events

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


_STATE_FILE_LOCKS_GUARD = threading.Lock()
_STATE_FILE_LOCKS: dict[str, threading.RLock] = {}
_STATE_FILE_LOCK_DEPTH: dict[str, int] = {}
_STATE_FILE_LOCK_FHS: dict[str, Any] = {}


def _get_thread_lock(path: Path) -> tuple[str, threading.RLock]:
    key = str(path.resolve())
    with _STATE_FILE_LOCKS_GUARD:
        lk = _STATE_FILE_LOCKS.get(key)
        if lk is None:
            lk = threading.RLock()
            _STATE_FILE_LOCKS[key] = lk
        return key, lk


@contextlib.contextmanager
def state_file_lock(path: Path) -> Iterator[None]:
    """Reentrant per-path thread lock + POSIX `flock` cross-process lock for state JSON files.

    Tracks nesting depth under the per-path `RLock` so reentrant acquisition on the same
    thread (e.g., `mutate_meta_section` calling `atomic_write_json`) only opens & acquires
    `flock(LOCK_EX)` once on depth `0 -> 1` and releases/closes on `1 -> 0` (preventing
    BSD/Linux per-open-file-description `flock` self-deadlock!).
    """
    key, tlock = _get_thread_lock(path)
    with tlock:
        depth = _STATE_FILE_LOCK_DEPTH.get(key, 0)
        if depth == 0 and _fcntl is not None:
            lock_fh = None
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                lock_path = path.with_name(f".{path.name}.lock")
                lock_fh = open(lock_path, "a+", encoding="utf-8")
                _fcntl.flock(lock_fh.fileno(), _fcntl.LOCK_EX)
                _STATE_FILE_LOCK_FHS[key] = lock_fh
            except OSError as exc:
                logger.debug("flock skipped for %s: %s", path, exc)
                if lock_fh is not None:
                    try:
                        lock_fh.close()
                    except OSError:
                        pass
            except BaseException:
                if lock_fh is not None:
                    try:
                        lock_fh.close()
                    except OSError:
                        pass
                raise
        _STATE_FILE_LOCK_DEPTH[key] = depth + 1
        try:
            yield
        finally:
            new_depth = _STATE_FILE_LOCK_DEPTH.get(key, 1) - 1
            if new_depth <= 0:
                _STATE_FILE_LOCK_DEPTH.pop(key, None)
                lock_fh = _STATE_FILE_LOCK_FHS.pop(key, None)
                if lock_fh is not None:
                    try:
                        if _fcntl is not None:
                            _fcntl.flock(lock_fh.fileno(), _fcntl.LOCK_UN)
                    except OSError:
                        pass
                    finally:
                        try:
                            lock_fh.close()
                        except OSError:
                            pass
            else:
                _STATE_FILE_LOCK_DEPTH[key] = new_depth


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Write JSON atomically via unique temp file + fsync + `os.replace` under `state_file_lock`."""
    tmp_path: Path | None = None
    with state_file_lock(path):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            data = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{path.name}.",
                suffix=".tmp",
                dir=str(path.parent),
            )
            tmp_path = Path(tmp_name)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, path)
            tmp_path = None
        except (OSError, TypeError, ValueError) as exc:
            logger.warning("Failed to persist state JSON %s: %s", path, exc)
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        f = float(val)
        return f if (f == f and abs(f) != float("inf")) else default
    except (TypeError, ValueError):
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


class AutoPushStateStore:
    """Concurrency-safe atomic JSON persistence (lock + unique tmp + fsync + os.replace)."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def _load_raw_unlocked(self) -> dict[str, Any]:
        try:
            if self.path.is_file():
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    return raw
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            logger.warning("Failed to load auto-push state %s: %s", self.path, exc)
        return {}

    def _load_raw(self) -> dict[str, Any]:
        with state_file_lock(self.path):
            return self._load_raw_unlocked()

    def load(self) -> dict[str, str]:
        raw = self._load_raw()
        return {str(k): str(v) for k, v in raw.items() if not str(k).startswith("_") and isinstance(v, str)}

    def load_meta(self) -> dict[str, Any]:
        raw = self._load_raw()
        meta = raw.get("_meta")
        return dict(meta) if isinstance(meta, dict) else {}

    def save(self, hashes: dict[str, str], meta: dict[str, Any] | None = None) -> None:
        with state_file_lock(self.path):
            out: dict[str, Any] = dict(hashes)
            if meta is None:
                prev_raw = self._load_raw_unlocked()
                prev_meta = prev_raw.get("_meta")
                if isinstance(prev_meta, dict) and prev_meta:
                    out["_meta"] = dict(prev_meta)
            elif meta:
                out["_meta"] = dict(meta)
            atomic_write_json(self.path, out)

    def update_hashes(self, hash_updates: dict[str, str]) -> dict[str, str]:
        """Atomically merge hash updates onto the latest on-disk state without clobbering `_meta`."""
        with state_file_lock(self.path):
            raw = self._load_raw_unlocked()
            for k, v in hash_updates.items():
                if not str(k).startswith("_"):
                    raw[str(k)] = str(v)
            atomic_write_json(self.path, raw)
            return {str(k): str(v) for k, v in raw.items() if not str(k).startswith("_") and isinstance(v, str)}

    def update_meta_keys(self, meta_updates: dict[str, Any]) -> dict[str, Any]:
        """Atomically merge top-level `_meta` keys onto the latest on-disk state."""
        with state_file_lock(self.path):
            raw = self._load_raw_unlocked()
            meta = dict(raw.get("_meta")) if isinstance(raw.get("_meta"), dict) else {}
            meta.update(meta_updates)
            raw["_meta"] = meta
            atomic_write_json(self.path, raw)
            return meta

    def mutate_meta_section(
        self,
        key: str,
        mutator: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any]:
        """Atomically reload `_meta[key]` from disk under lock, apply `mutator`, and persist."""
        with state_file_lock(self.path):
            raw = self._load_raw_unlocked()
            meta = dict(raw.get("_meta")) if isinstance(raw.get("_meta"), dict) else {}
            cur_sec = dict(meta.get(key)) if isinstance(meta.get(key), dict) else {}
            new_sec = dict(mutator(cur_sec))
            meta[key] = new_sec
            raw["_meta"] = meta
            atomic_write_json(self.path, raw)
            return new_sec

    def update_meta_section(self, key: str, updates: dict[str, Any]) -> dict[str, Any]:
        """Atomically merge `updates` into `_meta[key]` preserving concurrent sibling fields."""
        def _merge(cur: dict[str, Any]) -> dict[str, Any]:
            cur.update(updates)
            return cur

        return self.mutate_meta_section(key, _merge)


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

    def reload_state(self) -> None:
        self.last_hashes = self.state_store.load()
        self._meta = self.state_store.load_meta()

    def get_meta_section(self, key: str) -> dict[str, Any]:
        disk_meta = self.state_store.load_meta()
        val = disk_meta.get(key)
        if isinstance(val, dict):
            self._meta[key] = dict(val)
            return dict(val)
        cur = self._meta.get(key)
        return dict(cur) if isinstance(cur, dict) else {}

    def set_meta_section(self, key: str, value: dict[str, Any]) -> None:
        sec = self.state_store.mutate_meta_section(key, lambda _cur: dict(value))
        self._meta[key] = dict(sec)

    def update_meta_section(self, key: str, updates: dict[str, Any]) -> dict[str, Any]:
        sec = self.state_store.update_meta_section(key, updates)
        self._meta[key] = dict(sec)
        return dict(sec)

    def mutate_meta_section(
        self,
        key: str,
        mutator: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any]:
        sec = self.state_store.mutate_meta_section(key, mutator)
        self._meta[key] = dict(sec)
        return dict(sec)

    def get_last_health_sync_age(self, *, now_wall: float | None = None) -> float:
        cur = time.time() if now_wall is None else float(now_wall)
        ep = self.state_store.load_meta().get("healthSyncEpoch", self._meta.get("healthSyncEpoch"))
        if ep is None:
            return 1e9
        try:
            return max(0.0, cur - float(ep))
        except (TypeError, ValueError):
            return 1e9

    def note_health_sync(self, *, now_wall: float | None = None) -> None:
        cur = time.time() if now_wall is None else float(now_wall)
        val = round(cur, 1)
        self._meta["healthSyncEpoch"] = val
        self.state_store.update_meta_keys({"healthSyncEpoch": val})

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
        ts_v = round(time.time(), 1)
        self.update_meta_section("sweep", {pkg: ts_v})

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
        ts_v = round(time.time(), 1)
        self.update_meta_section("sweep", {pkg: ts_v})

    def record_launch_failed(self, pkg: str, now: float) -> None:
        self._pending_auto_close.pop(pkg, None)
        self._next_allowed_ts[pkg] = now + self.failed_retry_sec

    def cancel_auto_close(self, pkg: str) -> None:
        self._pending_auto_close.pop(pkg, None)

        def _clear(mw: dict[str, Any]) -> dict[str, Any]:
            ent = mw.get(pkg)
            if isinstance(ent, dict) and _safe_float(ent.get("deadline")) > 0.0:
                ent = dict(ent)
                ent["deadline"] = 0.0
                mw[pkg] = ent
            return mw

        self.mutate_meta_section("mobileWake", _clear)

    def can_mobile_launch(
        self,
        pkg: str,
        now_wall: float | None = None,
        *,
        cooldown_sec: float = 300.0,
    ) -> bool:
        """Wall-clock cooldown gate for phone-bridged `launch_rpk` silent watchface syncs."""
        cur = time.time() if now_wall is None else float(now_wall)
        mw = self.get_meta_section("mobileWake")
        ent = mw.get(pkg)
        if not isinstance(ent, dict):
            return True
        last_at = _safe_float(ent.get("lastLaunchAt"))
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
        self.update_meta_section(
            "mobileWake",
            {
                pkg: {
                    "armedAt": round(cur, 1),
                    "deadline": round(cur + float(window_sec), 1),
                    "lastLaunchAt": round(cur, 1),
                }
            },
        )

    def consume_mobile_auto_close(self, pkg: str, now_wall: float | None = None) -> bool:
        """Consume a persisted mobile autoClose window if still active (one-shot)."""
        cur = time.time() if now_wall is None else float(now_wall)
        consumed_ok = False

        def _consume(mw: dict[str, Any]) -> dict[str, Any]:
            nonlocal consumed_ok
            ent = mw.get(pkg)
            if not isinstance(ent, dict):
                return mw
            dl = _safe_float(ent.get("deadline"))
            if dl <= 0.0:
                return mw
            ent = dict(ent)
            ent["deadline"] = 0.0
            mw[pkg] = ent
            consumed_ok = cur <= dl
            return mw

        self.mutate_meta_section("mobileWake", _consume)
        return consumed_ok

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
            self.last_hashes = self.state_store.update_hashes({pkg: payload_hash})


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
    except BLE_TRANSPORT_ERRORS as exc:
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
    """Context-aware, dual-tier adaptive SpO2 rest-window scheduler for Mi Band 11.

    Mi Band 11 firmware (4.100.161) ignores custom `interval` values and rejects
    `mode=SLEEP_ONLY`, exposing only binary `mode=0 (OFF)` vs `mode=2 (ALL_DAY)`.
    Empirically, switching `mode=0 -> mode=2` while the wrist is stationary triggers
    a background SpO2 reading within ~90-130 seconds.

    Dual-tier adaptive strategy:
    - **Normal tier (ultra-low-power default)**:
      - Never opens during `ACTIVE`, `OFF_WRIST`, or `UNKNOWN`.
      - `AWAKE_SEDENTARY` (>=10m seated, <=5 recent steps): every `awake_interval_sec`
        (default 3h = 10800s), preferring brief PC idle (`idleSec >= 20s`) with
        `pc_busy_grace_sec = 20m`.
      - `SLEEP`: every `sleep_interval_sec` (default 2.5h = 9000s, ~3x/night).
    - **Elevated / Sick tier (`elevated_auto` or `sick_manual`)**:
      - Triggered automatically by zero-drain physiological early-warning signals
        (nocturnal HR elevation, HRV suppression, nocturnal RR elevation, Brage
        resting/sleep HR residuals, or confirmed resting SpO2 <= 94%) or manually via API.
      - `AWAKE_SEDENTARY`: every `elevated_awake_interval_sec` (default 60m = 3600s).
      - `SLEEP`: every `elevated_sleep_interval_sec` (default 45m = 2700s).
    - **Low-SpO2 Confirmation Retest (`<= 94%`)**:
      - A single fresh resting reading `<= low_spo2_threshold` triggers one follow-up
        confirmation window after `retest_interval_sec` (default 15m = 900s), strictly
        deduplicated by `retestedSpo2TsMs` and `retest_cooldown_sec` (90m) so it never
        enters an infinite retest loop.
    - Opens `mode=2` for `window_sec` (default 240s = 4m), then immediately shuts off
      `mode=0`. Persists `windowOpen` & `windowHistory` to `auto_push_state.json` so any
      disconnect or daemon restart mid-window immediately closes `mode=0` on reconnect
      and `stuck_all_day_guard` never false-trips on legitimate 15m retests.
    """

    META_KEY = "spo2"

    def __init__(
        self,
        coordinator: AutoPushCoordinator,
        *,
        awake_interval_sec: float = 10800.0,
        sleep_interval_sec: float = 9000.0,
        elevated_awake_interval_sec: float = 3600.0,
        elevated_sleep_interval_sec: float = 2700.0,
        retest_interval_sec: float = 900.0,
        retest_cooldown_sec: float = 5400.0,
        retest_max_age_sec: float = 5400.0,
        retest_pc_busy_grace_sec: float = 300.0,
        low_spo2_threshold: int = 94,
        window_sec: float = 240.0,
        min_sedentary_min: int = 10,
        max_recent_steps: int = 5,
        pc_idle_prefer_sec: float = 20.0,
        pc_busy_grace_sec: float = 1200.0,
    ) -> None:
        self.coordinator = coordinator
        self.awake_interval_sec = float(awake_interval_sec)
        self.sleep_interval_sec = float(sleep_interval_sec)
        self.elevated_awake_interval_sec = float(elevated_awake_interval_sec)
        self.elevated_sleep_interval_sec = float(elevated_sleep_interval_sec)
        self.retest_interval_sec = float(retest_interval_sec)
        self.retest_cooldown_sec = float(retest_cooldown_sec)
        self.retest_max_age_sec = float(retest_max_age_sec)
        self.retest_pc_busy_grace_sec = float(retest_pc_busy_grace_sec)
        self.low_spo2_threshold = int(low_spo2_threshold)
        self.window_sec = float(window_sec)
        self.min_sedentary_min = int(min_sedentary_min)
        self.max_recent_steps = int(max_recent_steps)
        self.pc_idle_prefer_sec = float(pc_idle_prefer_sec)
        self.pc_busy_grace_sec = float(pc_busy_grace_sec)

        self.reload()

    def _apply_dict(self, saved: dict[str, Any]) -> None:
        self.window_open: bool = bool(saved.get("windowOpen", False))
        self.opened_at: float = _safe_float(saved.get("openedAt"), 0.0)
        self.last_done_at: float = _safe_float(saved.get("lastDoneAt"), 0.0)

        raw_hist = saved.get("windowHistory")
        self.window_history: list[list[float]] = []
        if isinstance(raw_hist, list):
            for pair in raw_hist[-6:]:
                if isinstance(pair, (list, tuple)) and len(pair) == 2:
                    a = _safe_float(pair[0], -1.0)
                    b = _safe_float(pair[1], -1.0)
                    if b >= a > 0.0:
                        self.window_history.append([round(a, 1), round(b, 1)])

        self.vigilance_mode: str = str(saved.get("vigilanceMode") or "normal")
        raw_reasons = saved.get("vigilanceReasons")
        self.vigilance_reasons: list[str] = (
            [str(x) for x in raw_reasons if str(x)] if isinstance(raw_reasons, list) else []
        )
        self.auto_elevated_until: float = _safe_float(saved.get("autoElevatedUntilEpoch"), 0.0)
        self.auto_trigger_evidence_ts: float = _safe_float(saved.get("autoTriggerEvidenceTs"), 0.0)
        self.auto_snooze_until: float = _safe_float(saved.get("autoSnoozeUntilEpoch"), 0.0)
        self.auto_snooze_started_at: float = _safe_float(saved.get("autoSnoozeStartedAtEpoch"), 0.0)
        self.manual_sick_until: float = _safe_float(saved.get("manualSickUntilEpoch"), 0.0)
        self.manual_sick_note: str = str(saved.get("manualSickNote") or "")
        self.retested_spo2_ts_ms: int = _safe_int(saved.get("retestedSpo2TsMs"), 0)
        self.last_retest_opened_at: float = _safe_float(saved.get("lastRetestOpenedAt"), 0.0)
        self.confirmed_low_spo2: bool = bool(saved.get("confirmedLowSpo2", False))
        self.confirmed_low_reason: str = str(saved.get("confirmedLowReason") or "")
        self.confirmed_low_summary: str = str(saved.get("confirmedLowSummary") or "")
        self.last_eval_at: float = _safe_float(saved.get("lastEvalAt"), 0.0)
        self.last_eval_sleep_wakeup_ms: int = _safe_int(saved.get("lastEvalSleepWakeupMs"), 0)
        raw_sig = saved.get("lastSignals")
        self.last_signals: dict[str, Any] = dict(raw_sig) if isinstance(raw_sig, dict) else {}

    def reload(self) -> None:
        """Reload the latest persisted `_meta.spo2` section from disk."""
        saved = self.coordinator.get_meta_section(self.META_KEY)
        self._apply_dict(saved)

    def _mutate_fields(self, mutator: Callable[[dict[str, Any]], dict[str, Any]]) -> None:
        """Atomically reload `_meta.spo2` under lock, apply field-scoped updates, and refresh `self`."""
        sec = self.coordinator.mutate_meta_section(self.META_KEY, mutator)
        self._apply_dict(sec)

    def active_tier(self, *, now_wall: float | None = None) -> tuple[str, str]:
        """Return `(tier, mode)` where tier is `'normal' | 'elevated'` and mode is `'normal' | 'elevated_auto' | 'sick_manual'`."""
        cur = time.time() if now_wall is None else float(now_wall)
        if self.manual_sick_until > cur:
            return ("elevated", "sick_manual")
        if self.auto_elevated_until > cur:
            return ("elevated", "elevated_auto")
        return ("normal", "normal")

    def set_manual_sick_mode(
        self,
        enabled: bool,
        *,
        duration_hours: float = 48.0,
        note: str = "",
        clear_auto: bool = False,
        snooze_auto_hours: float = 12.0,
        now_wall: float | None = None,
    ) -> dict[str, Any]:
        """Enable or disable manual Sick/Elevated SpO2 monitoring mode (atomic field-scoped update)."""
        cur = time.time() if now_wall is None else float(now_wall)

        def _apply(sec: dict[str, Any]) -> dict[str, Any]:
            if enabled:
                dur_h = max(1.0, min(168.0, float(duration_hours)))
                sec["manualSickUntilEpoch"] = round(cur + dur_h * 3600.0, 1)
                sec["manualSickNote"] = str(note or "").strip()[:120]
                sec["autoSnoozeUntilEpoch"] = 0.0
                sec["autoSnoozeStartedAtEpoch"] = 0.0
                sec["vigilanceMode"] = "sick_manual"
            else:
                sec["manualSickUntilEpoch"] = 0.0
                sec["manualSickNote"] = ""
                if clear_auto:
                    sec["autoElevatedUntilEpoch"] = 0.0
                    sec["autoTriggerEvidenceTs"] = 0.0
                    sec["vigilanceReasons"] = []
                    if snooze_auto_hours > 0.0:
                        sec["autoSnoozeUntilEpoch"] = round(cur + min(48.0, float(snooze_auto_hours)) * 3600.0, 1)
                        sec["autoSnoozeStartedAtEpoch"] = round(cur, 1)
                    else:
                        sec["autoSnoozeUntilEpoch"] = 0.0
                        sec["autoSnoozeStartedAtEpoch"] = 0.0
                auto_u = _safe_float(sec.get("autoElevatedUntilEpoch"), 0.0)
                sec["vigilanceMode"] = "elevated_auto" if auto_u > cur else "normal"
            return sec

        self._mutate_fields(_apply)
        return self.status_snapshot(now_wall=cur)

    def clear_auto_snooze(self) -> None:
        """Clear manual auto-escalation snooze without clobbering sibling fields."""
        def _clear(sec: dict[str, Any]) -> dict[str, Any]:
            sec["autoSnoozeUntilEpoch"] = 0.0
            sec["autoSnoozeStartedAtEpoch"] = 0.0
            return sec

        self._mutate_fields(_clear)

    def update_vigilance_state(
        self,
        *,
        reasons: list[str],
        elevated_until: float | None,
        evidence_ts: float | None,
        confirmed_low_spo2: bool,
        confirmed_low_reason: str = "",
        confirmed_low_summary: str,
        last_signals: dict[str, Any],
        eval_sleep_wakeup_ms: int = 0,
        clear_auto_early: bool = False,
        allow_override_snooze_if_after_ts: float = 0.0,
        now_wall: float | None = None,
    ) -> dict[str, Any]:
        """Atomically persist vigilance outputs WITHOUT touching windowOpen/manualSick/retest fields."""
        cur = time.time() if now_wall is None else float(now_wall)

        def _apply(sec: dict[str, Any]) -> dict[str, Any]:
            sec["lastEvalAt"] = round(cur, 1)
            if eval_sleep_wakeup_ms > 0:
                prev_wk = _safe_int(sec.get("lastEvalSleepWakeupMs"), 0)
                sec["lastEvalSleepWakeupMs"] = max(prev_wk, int(eval_sleep_wakeup_ms))
            sec["confirmedLowSpo2"] = bool(confirmed_low_spo2)
            sec["confirmedLowReason"] = str(confirmed_low_reason or "")[:48]
            sec["confirmedLowSummary"] = str(confirmed_low_summary or "")[:160]
            sec["lastSignals"] = dict(last_signals or {})

            # Re-check snooze strictly under lock to close the TOCTOU window against concurrent mode="normal"
            live_snooze_until = _safe_float(sec.get("autoSnoozeUntilEpoch"), 0.0)
            live_snooze_started = _safe_float(sec.get("autoSnoozeStartedAtEpoch"), 0.0)
            eff_elevated_until = elevated_until
            if eff_elevated_until is not None and live_snooze_until > cur:
                if not (
                    allow_override_snooze_if_after_ts > 0.0
                    and allow_override_snooze_if_after_ts > live_snooze_started
                ):
                    eff_elevated_until = None

            cur_auto_u = _safe_float(sec.get("autoElevatedUntilEpoch"), 0.0)
            cur_ev_ts = _safe_float(sec.get("autoTriggerEvidenceTs"), 0.0)
            if eff_elevated_until is not None and eff_elevated_until > cur:
                sec["autoElevatedUntilEpoch"] = round(max(cur_auto_u, float(eff_elevated_until)), 1)
                if evidence_ts is not None and evidence_ts > 0.0:
                    sec["autoTriggerEvidenceTs"] = round(max(cur_ev_ts, float(evidence_ts)), 1)
                sec["vigilanceReasons"] = list(reasons)
            elif clear_auto_early or cur_auto_u <= cur:
                sec["autoElevatedUntilEpoch"] = 0.0
                sec["autoTriggerEvidenceTs"] = 0.0
                sec["vigilanceReasons"] = []
            elif reasons:
                sec["vigilanceReasons"] = list(reasons)

            man_u = _safe_float(sec.get("manualSickUntilEpoch"), 0.0)
            new_auto_u = _safe_float(sec.get("autoElevatedUntilEpoch"), 0.0)
            if man_u > cur:
                sec["vigilanceMode"] = "sick_manual"
            elif new_auto_u > cur:
                sec["vigilanceMode"] = "elevated_auto"
            else:
                sec["vigilanceMode"] = "normal"
            return sec

        self._mutate_fields(_apply)
        return self.status_snapshot(now_wall=cur)

    def is_ts_within_scheduled_window(
        self,
        ts_sec: float,
        *,
        pre_grace_sec: float = 60.0,
        post_grace_sec: float = 90.0,
    ) -> bool:
        """Return True if a SpO2 timestamp falls inside any authorized open/closed window."""
        t = float(ts_sec)
        if self.window_open and self.opened_at > 0.0:
            if (self.opened_at - pre_grace_sec) <= t <= (self.opened_at + self.window_sec + post_grace_sec):
                return True
        for w_open, w_close in self.window_history:
            if (w_open - pre_grace_sec) <= t <= (w_close + post_grace_sec):
                return True
        return False

    def status_snapshot(self, *, now_wall: float | None = None) -> dict[str, Any]:
        """Return a JSON-serializable snapshot of scheduler tier, cadence, and vigilance signals."""
        cur = time.time() if now_wall is None else float(now_wall)
        tier, mode = self.active_tier(now_wall=cur)
        eff_awake = self.elevated_awake_interval_sec if tier == "elevated" else self.awake_interval_sec
        eff_sleep = self.elevated_sleep_interval_sec if tier == "elevated" else self.sleep_interval_sec
        until_ep = self.manual_sick_until if mode == "sick_manual" else (
            self.auto_elevated_until if mode == "elevated_auto" else 0.0
        )
        rem_sec = max(0, int(round(until_ep - cur))) if until_ep > cur else 0
        return {
            "tier": tier,
            "mode": mode,
            "reasons": list(self.vigilance_reasons),
            "remainingSec": rem_sec,
            "untilEpoch": round(until_ep, 1) if until_ep > cur else None,
            "manualNote": self.manual_sick_note if mode == "sick_manual" else "",
            "effectiveAwakeIntervalSec": int(eff_awake),
            "effectiveSleepIntervalSec": int(eff_sleep),
            "retestIntervalSec": int(self.retest_interval_sec),
            "lowSpo2Threshold": int(self.low_spo2_threshold),
            "windowOpen": bool(self.window_open),
            "openedAt": round(self.opened_at, 1) if self.opened_at > 0 else None,
            "lastDoneAt": round(self.last_done_at, 1) if self.last_done_at > 0 else None,
            "confirmedLowSpo2": bool(self.confirmed_low_spo2),
            "confirmedLowReason": self.confirmed_low_reason,
            "confirmedLowSummary": self.confirmed_low_summary,
            "lastEvalAt": round(self.last_eval_at, 1) if self.last_eval_at > 0 else None,
            "signals": dict(self.last_signals),
        }

    def needs_recovery_close(self) -> bool:
        """Return True on connect/reconnect if a previous open window was left unclosed."""
        return self.window_open

    def should_close_window(self, *, now_wall: float | None = None) -> bool:
        if not self.window_open:
            return False
        cur = time.time() if now_wall is None else float(now_wall)
        return (cur - self.opened_at) >= self.window_sec

    def is_low_spo2_retest_eligible(
        self,
        *,
        latest_spo2_ts_ms: int | None,
        latest_spo2_value: int | None,
        latest_spo2_resting: bool = True,
        now_wall: float | None = None,
    ) -> bool:
        """Return True if a fresh resting SpO2 <= threshold warrants a 15-min confirmation retest.

        Only skips retest when already confirmed by TWO spaced low readings (`consecutive_low_spo2`);
        a single unverified severe `<= 91%` reading still gets one 15-min confirmation retest
        (strictly deduplicated by `retested_spo2_ts_ms` and `retest_cooldown_sec`).
        """
        if not latest_spo2_resting:
            return False
        if latest_spo2_value is None or latest_spo2_ts_ms is None or int(latest_spo2_ts_ms) <= 0:
            return False
        val = int(latest_spo2_value)
        if not (50 <= val <= self.low_spo2_threshold):
            return False
        if self.confirmed_low_spo2 and self.confirmed_low_reason == "consecutive_low_spo2":
            # Already confirmed by 2 spaced readings -> elevated cadence (45m/60m) handles ongoing tracking
            return False
        ts_ms = int(latest_spo2_ts_ms)
        if ts_ms == self.retested_spo2_ts_ms:
            return False
        cur = time.time() if now_wall is None else float(now_wall)
        sample_age = cur - (float(ts_ms) / 1000.0)
        if sample_age < -60.0 or sample_age > self.retest_max_age_sec:
            return False
        if self.last_retest_opened_at > 0.0 and (cur - self.last_retest_opened_at) < self.retest_cooldown_sec:
            return False
        return True

    def should_open_window(
        self,
        band_state_info: dict[str, Any],
        pc_presence: dict[str, Any] | None = None,
        *,
        latest_spo2_ts_ms: int | None = None,
        latest_spo2_value: int | None = None,
        latest_spo2_resting: bool = True,
        now_wall: float | None = None,
    ) -> tuple[bool, str]:
        if self.window_open:
            return False, "already_open"

        cur = time.time() if now_wall is None else float(now_wall)
        state = str((band_state_info or {}).get("state") or "UNKNOWN")
        if state not in ("AWAKE_SEDENTARY", "SLEEP"):
            return False, f"state={state}"

        tier, v_mode = self.active_tier(now_wall=cur)
        if tier == "elevated":
            eff_interval = self.elevated_sleep_interval_sec if state == "SLEEP" else self.elevated_awake_interval_sec
        else:
            eff_interval = self.sleep_interval_sec if state == "SLEEP" else self.awake_interval_sec

        is_retest = self.is_low_spo2_retest_eligible(
            latest_spo2_ts_ms=latest_spo2_ts_ms,
            latest_spo2_value=latest_spo2_value,
            latest_spo2_resting=latest_spo2_resting,
            now_wall=cur,
        )
        if is_retest:
            eff_interval = min(eff_interval, self.retest_interval_sec)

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
            if is_retest:
                return True, f"low_spo2_retest({int(latest_spo2_value or 0)}%)"
            if tier == "elevated":
                return True, f"sleep_rest_{v_mode}"
            return True, "sleep_rest"

        # AWAKE_SEDENTARY stillness gating
        sed_min = int(band_state_info.get("sedentary_minutes") or 0)
        steps = band_state_info.get("steps")
        if sed_min < self.min_sedentary_min:
            return False, f"sedentary_short({sed_min}m)"
        if steps is not None and int(steps) > self.max_recent_steps:
            return False, f"recent_steps({int(steps)})"

        busy_grace = self.retest_pc_busy_grace_sec if is_retest else self.pc_busy_grace_sec
        if isinstance(pc_presence, dict) and not pc_presence.get("locked", False):
            idle_sec = float(pc_presence.get("idleSec") or 0.0)
            if idle_sec < self.pc_idle_prefer_sec:
                if overdue < busy_grace:
                    return False, f"pc_typing(idle={int(idle_sec)}s,overdue={int(overdue)}s)"
                if is_retest:
                    return True, f"low_spo2_retest({int(latest_spo2_value or 0)}%)"
                return True, ("sedentary_grace" if tier == "normal" else f"sedentary_grace_{v_mode}")
            if is_retest:
                return True, f"low_spo2_retest({int(latest_spo2_value or 0)}%)"
            return True, (
                f"sedentary_pc_still(idle={int(idle_sec)}s)"
                if tier == "normal"
                else f"sedentary_pc_still_{v_mode}(idle={int(idle_sec)}s)"
            )

        if is_retest:
            return True, f"low_spo2_retest({int(latest_spo2_value or 0)}%)"
        return True, ("sedentary_rest" if tier == "normal" else f"sedentary_rest_{v_mode}")

    def mark_opened(
        self,
        *,
        now_wall: float | None = None,
        retest_for_ts_ms: int | None = None,
    ) -> None:
        cur = time.time() if now_wall is None else float(now_wall)

        def _apply(sec: dict[str, Any]) -> dict[str, Any]:
            sec["windowOpen"] = True
            sec["openedAt"] = round(cur, 1)
            if retest_for_ts_ms is not None and int(retest_for_ts_ms) > 0:
                sec["retestedSpo2TsMs"] = int(retest_for_ts_ms)
                sec["lastRetestOpenedAt"] = round(cur, 1)
            return sec

        self._mutate_fields(_apply)

    def mark_closed(self, *, now_wall: float | None = None, count_as_done: bool = True) -> None:
        cur = time.time() if now_wall is None else float(now_wall)

        def _apply(sec: dict[str, Any]) -> dict[str, Any]:
            prev_open = _safe_float(sec.get("openedAt"), 0.0)
            raw_hist = sec.get("windowHistory")
            hist: list[list[float]] = []
            if isinstance(raw_hist, list):
                for pair in raw_hist[-6:]:
                    if isinstance(pair, (list, tuple)) and len(pair) == 2:
                        a = _safe_float(pair[0], -1.0)
                        b = _safe_float(pair[1], -1.0)
                        if b >= a > 0.0:
                            hist.append([round(a, 1), round(b, 1)])
            if prev_open > 0.0 and cur >= prev_open:
                # Cap recorded close span to actual authorized window (+30s) so an offline/delayed
                # close never creates a multi-hour blind spot in `stuck_all_day_guard`.
                capped_close = min(cur, prev_open + self.window_sec + 30.0)
                hist.append([round(prev_open, 1), round(capped_close, 1)])
            elif count_as_done:
                hist.append([round(cur - self.window_sec, 1), round(cur, 1)])
            sec["windowHistory"] = hist[-6:]
            sec["windowOpen"] = False
            sec["openedAt"] = 0.0
            if count_as_done:
                sec["lastDoneAt"] = round(cur, 1)
            return sec

        self._mutate_fields(_apply)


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
    except (OSError, json.JSONDecodeError, ValueError):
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
    except (OSError, TypeError, ValueError) as exc:
        logger.warning("Failed to persist NAS master state %s: %s", path, exc)
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass

