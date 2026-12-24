"""Multi-device Desk Coach: 4-state wrist classifier + PC active heartbeat + WorkBench/Water synergy.

Runs 100% on NAS (zero extra Mi Band 11 battery draw) and delivers gentle native MiWear
wrist notifications when prolonged awake sedentary work is detected, while respecting:
- True sleep & off-wrist states (never disturbs sleep or charging)
- Active keyboard/mouse flow when a WorkBench NOW focus task is underway
- Video meetings (deferred when PC heartbeat reports `inMeeting=True`)
- Current biological-cycle hydration progress (`water_state.json`)
"""

from __future__ import annotations

import json
import logging
import os
import statistics
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import read_json_dict, write_json_atomic

logger = logging.getLogger("miband_sync.desk_coach")

PC_PRESENCE_FILE = "pc_presence.json"
PC_PRESENCE_HISTORY_FILE = "pc_presence_history.jsonl"
PC_PRESENCE_BLOCKS_FILE = "pc_presence_blocks.jsonl"
DESK_COACH_STATE_FILE = "desk_coach_state.json"


def _atomic_write_json(path: Path, obj: dict[str, Any]) -> None:
    try:
        write_json_atomic(path, obj)
    except (OSError, TypeError, ValueError) as exc:
        logger.warning("Failed atomic JSON write %s: %s", path, exc)
        try:
            path.with_name(f".{path.name}.{os.getpid()}.tmp").unlink(missing_ok=True)
        except OSError:
            pass


def save_pc_presence(data_dir: Path, payload: dict[str, Any], *, now_ts: float | None = None) -> dict[str, Any]:
    """Persist the latest PC active/idle heartbeat into `<data_dir>/pc_presence.json`."""
    ts = float(time.time() if now_ts is None else now_ts)
    try:
        idle_sec = max(0, int(payload.get("idleSec") or payload.get("idle_sec") or 0))
    except (TypeError, ValueError):
        idle_sec = 0
    locked = bool(payload.get("locked", False))
    in_meeting = bool(payload.get("inMeeting") or payload.get("in_meeting") or False)
    active = bool(payload.get("active", (not locked and idle_sec < 300)))
    record = {
        "ts": round(ts, 1),
        "host": str(payload.get("host") or "PC")[:40],
        "active": active and not locked,
        "idleSec": idle_sec,
        "locked": locked,
        "inMeeting": in_meeting,
        "app": str(payload.get("app") or "")[:48],
    }
    _atomic_write_json(Path(data_dir) / PC_PRESENCE_FILE, record)
    _append_pc_presence_history(Path(data_dir) / PC_PRESENCE_HISTORY_FILE, record)
    return record


def _parse_active_pc_point(raw: str) -> tuple[float, str, str] | None:
    s = raw.strip()
    if not s:
        return None
    try:
        obj = json.loads(s)
        if not isinstance(obj, dict) or not obj.get("active") or obj.get("locked"):
            return None
        idle_s = max(0, int(obj.get("idleSec", 999)))
        ts = float(obj.get("ts") or 0.0) - float(idle_s)
    except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
        return None
    if idle_s >= 300 or ts <= 0:
        return None
    return (ts, str(obj.get("host") or "PC")[:40], str(obj.get("app") or "")[:48])


def _compact_active_pc_spans(lines: list[str], *, max_gap_sec: float = 180.0) -> list[dict[str, Any]]:
    """Compact raw 60s heartbeat JSONL lines into durable active-input spans `[startTs, endTs]`."""
    pts = [pt for raw in lines if (pt := _parse_active_pc_point(raw)) is not None]
    if not pts:
        return []
    pts.sort(key=lambda x: x[0])
    spans: list[dict[str, Any]] = []
    for ts, host, app in pts:
        if spans and (ts - float(spans[-1]["endTs"])) <= max_gap_sec:
            spans[-1]["endTs"] = round(max(float(spans[-1]["endTs"]), ts), 1)
            if app:
                spans[-1]["app"] = app
        else:
            spans.append({"startTs": round(ts, 1), "endTs": round(ts, 1), "host": host, "app": app})
    return spans


def _archive_pruned_pc_spans(data_dir: Path, dropped_lines: list[str], *, keep_days: int = 120) -> None:
    """Persist compacted active PC spans for 120d so historical timeline `desk_work`/bed blockers never decay."""
    new_spans = _compact_active_pc_spans(dropped_lines)
    if not new_spans:
        return
    blocks_path = data_dir / PC_PRESENCE_BLOCKS_FILE
    existing: list[dict[str, Any]] = []
    if blocks_path.is_file():
        for ln in blocks_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            ln = ln.strip()
            if not ln:
                continue
            try:
                obj = json.loads(ln)
                if isinstance(obj, dict) and obj.get("startTs") is not None and obj.get("endTs") is not None:
                    existing.append(obj)
            except (json.JSONDecodeError, ValueError, TypeError):
                continue
    combined = sorted(existing + new_spans, key=lambda x: float(x.get("startTs") or 0.0))
    cutoff = max(float(sp.get("endTs") or 0.0) for sp in combined) - keep_days * 86400.0
    merged: list[dict[str, Any]] = []
    for sp in combined:
        a, b = float(sp.get("startTs") or 0.0), float(sp.get("endTs") or 0.0)
        if b < cutoff:
            continue
        if merged and (a - float(merged[-1]["endTs"])) <= 180.0:
            merged[-1]["endTs"] = round(max(float(merged[-1]["endTs"]), b), 1)
        else:
            merged.append(
                {
                    "startTs": round(a, 1),
                    "endTs": round(b, 1),
                    "host": str(sp.get("host") or "PC")[:40],
                    "app": str(sp.get("app") or "")[:48],
                }
            )
    tmp = blocks_path.with_name(f".{blocks_path.name}.{os.getpid()}.tmp")
    tmp.write_text(
        "\n".join(json.dumps(sp, ensure_ascii=False, separators=(",", ":")) for sp in merged) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, blocks_path)


def _append_pc_presence_history(path: Path, record: dict[str, Any]) -> None:
    """Append compact 60s heartbeat to JSONL ring-buffer (~5d / 7200 rows) and archive pruned spans for 120d."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
        if path.stat().st_size > 1_200_000:
            all_lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
            keep_n = 7200
            if len(all_lines) > keep_n:
                _archive_pruned_pc_spans(path.parent, all_lines[:-keep_n])
            kept = all_lines[-keep_n:]
            tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
            tmp.write_text("\n".join(kept) + "\n", encoding="utf-8")
            os.replace(tmp, path)
    except (OSError, TypeError, ValueError) as exc:
        logger.debug("Failed appending PC presence history %s: %s", path, exc)


def _expand_archived_pc_blocks(data_dir: Path, start_ts: float, end_ts: float) -> list[dict[str, Any]]:
    """Expand durable archived active spans overlapping `[start_ts, end_ts]` into synthetic active samples."""
    blocks_path = Path(data_dir) / PC_PRESENCE_BLOCKS_FILE
    if not blocks_path.is_file():
        return []
    out: list[dict[str, Any]] = []
    try:
        for line in blocks_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
                a, b = float(obj.get("startTs") or 0.0), float(obj.get("endTs") or 0.0)
            except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
                continue
            if b < start_ts - 60 or a > end_ts + 60:
                continue
            lo, hi = max(a, start_ts - 60), min(b, end_ts + 60)
            host, app = str(obj.get("host") or "PC"), str(obj.get("app") or "")
            t = lo
            while t < hi:
                out.append({"ts": round(t, 1), "host": host, "active": True, "idleSec": 0, "locked": False, "app": app})
                t += 120.0
            out.append({"ts": round(hi, 1), "host": host, "active": True, "idleSec": 0, "locked": False, "app": app})
    except (OSError, UnicodeDecodeError):
        return []
    return out


def load_pc_presence_window(data_dir: Path, start_ts: float, end_ts: float) -> list[dict[str, Any]]:
    """Load PC presence heartbeats (raw ring-buffer + 120d archived active spans) inside [start_ts, end_ts]."""
    out: list[dict[str, Any]] = []
    raw_min_ts: float | None = None
    path = Path(data_dir) / PC_PRESENCE_HISTORY_FILE
    if path.is_file():
        try:
            for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    ts = float(obj.get("ts") or 0.0)
                    if ts > 0 and (raw_min_ts is None or ts < raw_min_ts):
                        raw_min_ts = ts
                    if start_ts - 60 <= ts <= end_ts + 60:
                        out.append(obj)
                except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
                    continue
        except (OSError, UnicodeDecodeError):
            pass
    # Only backfill archived spans earlier than the live raw buffer to avoid duplicating raw rows
    arch_hi = min(end_ts, (raw_min_ts - 60.0) if raw_min_ts is not None else end_ts)
    if arch_hi >= start_ts - 60:
        out.extend(_expand_archived_pc_blocks(Path(data_dir), start_ts, arch_hi))
    if out:
        out.sort(key=lambda r: float(r.get("ts") or 0.0))
    return out


_PASSIVE_MEDIA_APPS = ("potplayer", "vlc", "mpv", "bilibili", "iqiyi", "youku", "netflix", "kodi")


def _find_latest_pc_break_return_ts(
    data_dir: Path,
    since_ts: float,
    now_ts: float,
    *,
    active_wrist_ts: float | None = None,
    unconditional_away_sec: int = 420,
    wrist_confirmed_away_sec: int = 180,
) -> tuple[float | None, int]:
    """Scan `pc_presence_history.jsonl` for completed away-from-PC breaks within `[since_ts, now_ts]`.

    Eliminates the 3-minute heartbeat sampling blind spot where a user leaves the desk for 3-9 min
    (e.g. fetching water / bathroom / indoor stretch) and returns before DeskCoach next polls:
    - Any screen lock (`locked=True`) followed by active return counts as a break.
    - Any uninterrupted PC idle reaching `>= 420s` (7 min) on a non-media app counts as a break.
    - Any `>= 180s` (3 min) PC idle confirmed by wrist activity (`steps>=15`, `intensity>=2`, or
      `raw_kind in (2,3)`) overlapping `[away_start - 60s, return_ts + 180s]` counts as a break.
    Returns `(return_ts, peak_idle_sec)` for the most recent confirmed break, or `(None, 0)`.
    """
    hist = load_pc_presence_window(data_dir, since_ts - 600.0, now_ts)
    if len(hist) < 2:
        return None, 0
    hist.sort(key=lambda r: float(r.get("ts") or 0.0))

    in_away = False
    away_start_ts = 0.0
    peak_idle = 0
    saw_lock = False
    away_app = ""
    best_return_ts: float | None = None
    best_away_sec = 0

    for rec in hist:
        ts = float(rec.get("ts") or 0.0)
        if ts <= 0.0 or ts > now_ts + 60.0:
            continue
        locked = bool(rec.get("locked", False))
        idle_sec = max(0, int(rec.get("idleSec") or 0))
        app = str(rec.get("app") or "").lower()

        if locked or idle_sec >= wrist_confirmed_away_sec:
            if not in_away:
                in_away = True
                away_start_ts = max(0.0, ts - float(idle_sec))
                peak_idle = idle_sec
                saw_lock = locked
                away_app = app
            else:
                if idle_sec > peak_idle:
                    peak_idle = idle_sec
                if locked:
                    saw_lock = True
                if app:
                    away_app = app
        elif in_away and not locked and idle_sec < 120:
            # User just returned to keyboard/mouse at `return_ts`
            return_ts = round(max(away_start_ts, ts - float(idle_sec)), 1)
            is_media = any(m in away_app for m in _PASSIVE_MEDIA_APPS)
            wrist_ok = bool(
                active_wrist_ts is not None
                and (away_start_ts - 60.0) <= float(active_wrist_ts) <= (return_ts + 180.0)
            )
            confirmed = (
                saw_lock
                or (peak_idle >= unconditional_away_sec and (not is_media or wrist_ok or peak_idle >= 900))
                or (peak_idle >= wrist_confirmed_away_sec and wrist_ok)
            )
            if confirmed and return_ts >= since_ts:
                best_return_ts = return_ts
                best_away_sec = max(peak_idle, 60 if saw_lock else 0)
            in_away = False
            peak_idle = 0
            saw_lock = False
            away_app = ""

    return best_return_ts, best_away_sec


def load_pc_presence(data_dir: Path, *, now_ts: float | None = None, max_age_sec: int = 180) -> dict[str, Any] | None:
    """Load recent PC heartbeat; returns None if missing or stale beyond `max_age_sec`."""
    path = Path(data_dir) / PC_PRESENCE_FILE
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        ts = float(raw.get("ts") or 0.0)
        cur = float(time.time() if now_ts is None else now_ts)
        age = cur - ts
        if age < -60 or age > max_age_sec:
            return None
        out = dict(raw)
        out["ageSec"] = round(max(0.0, age), 1)
        return out
    except (OSError, json.JSONDecodeError, ValueError, TypeError):
        return None


def _load_water_state(data_dir: Path) -> dict[str, Any]:
    raw = read_json_dict(Path(data_dir) / "water_state.json")
    if not raw:
        return {}

    # Cross-check persisted biological sleep cycle so stale water_state.json from a prior
    # sleep cycle never leaks outdated cup counts into DeskCoach alerts.
    cyc = read_json_dict(Path(data_dir) / "sleep_cycle_state.json")
    if cyc:
        try:
            active_key = str(cyc.get("key") or "").strip()
            raw_key = str(raw.get("cycleKey") or "").strip()
            if active_key and raw_key and raw_key != active_key:
                tgt = max(1, int(raw.get("target") or 8))
                return {"cycleKey": active_key, "count": 0, "target": tgt, "remaining": tgt}
        except (ValueError, TypeError):
            pass
    return raw


@dataclass(frozen=True)
class DeskAlert:
    title: str
    body: str
    app_name: str
    reason: str
    seated_min: int
    launch_focus: bool = True


class DeskCoach:
    """Stateful sedentary/hydration/flow coach persisting across daemon restarts."""

    def __init__(
        self,
        data_dir: Path,
        *,
        sedentary_min: int = 55,
        flow_max_min: int = 70,
        flow_pause_idle_sec: int = 25,
        cooldown_min: int = 45,
        pc_fresh_sec: int = 180,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.state_path = self.data_dir / DESK_COACH_STATE_FILE
        self.sedentary_min = int(sedentary_min)
        self.flow_max_min = int(flow_max_min)
        self.flow_pause_idle_sec = int(flow_pause_idle_sec)
        self.cooldown_min = int(cooldown_min)
        self.pc_fresh_sec = int(pc_fresh_sec)
        self._state = self._load_state()

    def _load_state(self) -> dict[str, Any]:
        raw = read_json_dict(self.state_path)
        if raw:
            return raw
        return {
            "sedentaryStartTs": None,
            "lastAlertTs": None,
            "lastBandState": "UNKNOWN",
            "alertsToday": 0,
            "lastResetDay": "",
            "consecutiveAlerts": 0,
        }

    def _save_state(self) -> None:
        _atomic_write_json(self.state_path, self._state)

    def _reload_state(self) -> None:
        """Reload persisted state so external updates (e.g. mark_break_taken) are never clobbered."""
        self._state = self._load_state()

    def snapshot(self) -> dict[str, Any]:
        self._reload_state()
        return dict(self._state)

    def current_seated_minutes(
        self,
        *,
        band_state: dict[str, Any] | None = None,
        now_ts: float | None = None,
    ) -> int:
        """Return effective continuous seated minutes aligned with DeskCoach's timer, breaks & sleep."""
        self._reload_state()
        cur = float(time.time() if now_ts is None else now_ts)
        if band_state and (
            str(band_state.get("state") or "") in ("SLEEP", "SUSPECTED_SLEEP", "OFF_WRIST", "ACTIVE")
            or bool(band_state.get("sleep_signal"))
        ):
            return 0
        last_break = float(self._state.get("lastBreakTs") or 0.0)
        last_sleep = float(self._state.get("lastSleepTs") or 0.0)
        band_sleep_end = float((band_state or {}).get("last_sleep_end_ts") or 0.0)
        scan_since = max(last_break, last_sleep, band_sleep_end, cur - 6 * 3600.0)
        pc_break_ts, _ = _find_latest_pc_break_return_ts(
            self.data_dir,
            scan_since,
            cur,
            active_wrist_ts=(band_state or {}).get("last_active_ts"),
        )
        floor_ts = max(last_break, last_sleep, band_sleep_end, float(pc_break_ts or 0.0))
        start_ts = self._state.get("sedentaryStartTs")
        if start_ts is not None:
            eff_start = max(float(start_ts), floor_ts) if floor_ts > 0 else float(start_ts)
            return max(0, int(round((cur - eff_start) / 60.0)))
        if band_state and str(band_state.get("state") or "") == "AWAKE_SEDENTARY":
            band_sed = int(band_state.get("sedentary_minutes") or 0)
            if band_sed > 0:
                if floor_ts > 0:
                    since_floor = max(0.0, (cur - floor_ts) / 60.0)
                    return int(round(min(float(band_sed), since_floor)))
                return band_sed
        return 0

    def evaluate(
        self,
        band_state: dict[str, Any],
        *,
        now_ts: float | None = None,
        pc_presence: dict[str, Any] | None = None,
        wb_summary: dict[str, Any] | None = None,
        water_state: dict[str, Any] | None = None,
        stress_info: dict[str, Any] | None = None,
        local_day: str = "",
        away_from_home: bool = False,
    ) -> DeskAlert | None:
        """Evaluate fused Band + PC + WorkBench + Water state; return a DeskAlert when due."""
        # Always reload disk state first so mark_break_taken() from another instance/process is respected.
        self._reload_state()
        cur = float(time.time() if now_ts is None else now_ts)
        if local_day and self._state.get("lastResetDay") != local_day:
            self._state["alertsToday"] = 0
            self._state["lastResetDay"] = local_day

        bstate = str(band_state.get("state") or "UNKNOWN")
        self._state["lastBandState"] = bstate

        pc = pc_presence if pc_presence is not None else load_pc_presence(
            self.data_dir, now_ts=cur, max_age_sec=self.pc_fresh_sec
        )
        pc_idle_sec = int(pc.get("idleSec", 999)) if pc else 999
        pc_working = bool(pc and not pc.get("locked") and pc_idle_sec < 300)
        # Reading/reviewing at an unlocked PC for 5-9 min is still desk sitting, NOT sleeping!
        pc_at_desk = bool(pc and not pc.get("locked") and pc_idle_sec < 600)
        pc_away = bool(pc and (pc.get("locked") or pc_idle_sec >= 240))

        # 1. Hard stop on sleep, suspected sleep, off-wrist, or active walking
        is_sleep_state = bstate in ("SLEEP", "SUSPECTED_SLEEP") or bool(band_state.get("sleep_signal"))
        if is_sleep_state or bstate in ("OFF_WRIST", "ACTIVE"):
            dirty = (
                self._state.get("sedentaryStartTs") is not None
                or int(self._state.get("consecutiveAlerts") or 0) > 0
            )
            if is_sleep_state and not pc_at_desk:
                self._state["lastSleepTs"] = round(cur, 1)
                dirty = True
            if dirty:
                self._state["sedentaryStartTs"] = None
                self._state["consecutiveAlerts"] = 0
                self._save_state()
            return None

        # 1b. Sleep/Rest Silence Guard: ONLY when PC is NOT actively at desk (offline, locked, or
        # idle >= 10m), never alert when away/driving or when wrist shows sleep-kind ticks (>=8%),
        # low micro-motion (<12%), or quiet resting HR — prevents buzzing during daytime/afternoon
        # naps while ensuring 5-9m reading pauses at an unlocked PC never falsely stamp lastSleepTs!
        if away_from_home and not pc_at_desk:
            if self._state.get("sedentaryStartTs") is not None or int(self._state.get("consecutiveAlerts") or 0) > 0:
                self._state["sedentaryStartTs"] = None
                self._state["consecutiveAlerts"] = 0
                self._save_state()
            return None

        slp_ratio = band_state.get("sleep_kind_ratio")
        mot_ratio = band_state.get("motion_ratio")
        hr_mean = band_state.get("hr_mean")
        rhr_ref = band_state.get("rhr_ref")
        sleep_cap_ref = band_state.get("sleep_hr_cap")
        eff_rest_hr_cap = float(
            sleep_cap_ref
            if sleep_cap_ref is not None
            else (min(76.0, float(rhr_ref) + 5.0) if rhr_ref is not None else 73.0)
        )
        steps_val = band_state.get("steps")
        kcal_val = band_state.get("kcal")
        if not pc_at_desk:
            quiet_low_hr = (
                (steps_val is None or int(steps_val) == 0)
                and (kcal_val is None or int(kcal_val) <= 3)
                and hr_mean is not None
                and float(hr_mean) > 0
                and float(hr_mean) <= eff_rest_hr_cap
            )
            likely_sleeping_or_resting = (
                (slp_ratio is not None and float(slp_ratio) >= 0.08)
                or (mot_ratio is not None and float(mot_ratio) < 0.12)
                or quiet_low_hr
            )
            if likely_sleeping_or_resting:
                if self._state.get("sedentaryStartTs") is not None or int(self._state.get("consecutiveAlerts") or 0) > 0:
                    self._state["sedentaryStartTs"] = None
                    self._state["consecutiveAlerts"] = 0
                # Only stamp lastSleepTs when PC is offline/locked/>=15m idle or explicit sleep signal
                pc_briefly_away = pc is not None and not pc.get("locked") and pc_idle_sec < 900
                if not pc_briefly_away or (slp_ratio is not None and float(slp_ratio) >= 0.08) or quiet_low_hr:
                    self._state["lastSleepTs"] = round(cur, 1)
                self._save_state()
                return None

        # 1c. Extended PC away/locked guard: when PC heartbeat is online and explicitly reports
        # locked or >=7 min idle, the user has stepped away from the desk -> reset sedentary timer
        # immediately (still preserving <6 min reading pauses at an unlocked PC!).
        if pc is not None and (pc.get("locked") or pc_idle_sec >= 420):
            if self._state.get("sedentaryStartTs") is not None or int(self._state.get("consecutiveAlerts") or 0) > 0:
                self._state["sedentaryStartTs"] = None
                self._state["consecutiveAlerts"] = 0
                self._save_state()
            return None

        # 1d. History-based PC away-break check: catches completed 3-9 min away breaks (or screen locks)
        # that finished between 3-min band heartbeats, stamping `lastBreakTs` so `band_sed_min` cannot
        # back-date across the break even when indoor walking registered steps=0 on the wrist.
        prev_break_ts = float(self._state.get("lastBreakTs") or 0.0)
        scan_since = max(
            prev_break_ts,
            float(self._state.get("lastSleepTs") or 0.0),
            float(band_state.get("last_sleep_end_ts") or 0.0),
            cur - 6 * 3600.0,
        )
        pc_break_ts, pc_away_sec = _find_latest_pc_break_return_ts(
            self.data_dir,
            scan_since,
            cur,
            active_wrist_ts=band_state.get("last_active_ts"),
        )
        if pc_break_ts is not None and pc_break_ts > prev_break_ts + 30.0:
            self._state["lastBreakTs"] = round(pc_break_ts, 1)
            self._state["consecutiveAlerts"] = 0
            cur_start = self._state.get("sedentaryStartTs")
            if cur_start is not None and float(cur_start) < pc_break_ts:
                self._state["sedentaryStartTs"] = round(pc_break_ts, 1)
            blog = list(self._state.get("breakLog") or [])
            if not any(abs(float(b.get("ts") or 0.0) - pc_break_ts) < 60.0 for b in blog):
                blog.append({"ts": round(pc_break_ts, 1), "source": "pc_away_break", "awaySec": int(pc_away_sec)})
                self._state["breakLog"] = blog[-60:]
            self._save_state()

        # 2. Must have awake-sedentary proof from either wrist or active PC
        band_awake_sed = bstate == "AWAKE_SEDENTARY"
        if not band_awake_sed and not pc_working:
            if pc_away and self._state.get("sedentaryStartTs") is not None:
                self._state["sedentaryStartTs"] = None
                self._state["consecutiveAlerts"] = 0
                self._save_state()
            return None

        # 3. Anchor or maintain continuous seated timer (NEVER back-date earlier than lastBreakTs or lastSleepTs!)
        last_break_ts = float(self._state.get("lastBreakTs") or 0.0)
        last_sleep_ts = float(self._state.get("lastSleepTs") or 0.0)
        band_sleep_end_ts = float(band_state.get("last_sleep_end_ts") or 0.0)
        floor_ts = max(last_break_ts, last_sleep_ts, band_sleep_end_ts)
        band_sed_min = int(band_state.get("sedentary_minutes") or 0)
        start_ts = self._state.get("sedentaryStartTs")
        if start_ts is None:
            seed_back = min(band_sed_min, self.sedentary_min) if band_awake_sed else 0
            cand = cur - seed_back * 60.0
            if floor_ts > 0 and cand < floor_ts:
                cand = floor_ts
            start_ts = cand
            self._state["sedentaryStartTs"] = round(start_ts, 1)
            self._save_state()
        else:
            start_ts = float(start_ts)
            dirty = False
            if floor_ts > 0 and start_ts < floor_ts:
                start_ts = floor_ts
                self._state["sedentaryStartTs"] = round(start_ts, 1)
                dirty = True
            # If band history shows even longer unbroken seated streak, keep earlier anchor (bounded by floor_ts)
            if band_awake_sed and band_sed_min > 0:
                hist_start = cur - band_sed_min * 60.0
                if floor_ts > 0 and hist_start < floor_ts:
                    hist_start = floor_ts
                if hist_start < start_ts:
                    start_ts = hist_start
                    self._state["sedentaryStartTs"] = round(start_ts, 1)
                    dirty = True
            if dirty:
                self._save_state()

        seated_min = max(0.0, (cur - float(start_ts)) / 60.0)

        # 4. Respect video meetings and progressive anti-nag cooldown window
        if pc and pc.get("inMeeting"):
            return None

        consec = int(self._state.get("consecutiveAlerts") or 0)
        # When PC is offline/asleep (no desk proof), cap unacknowledged band-only alerts at 2
        # so an overlooked alert during rest/nap/offline can never drain the watch battery all day.
        if not pc_at_desk and consec >= 2:
            return None
        if not pc_at_desk and consec >= 1:
            cooldown_mult = 2.0
        else:
            cooldown_mult = 1.0 if consec <= 1 else (1.5 if consec == 2 else 2.0)
        eff_cooldown_sec = self.cooldown_min * 60.0 * cooldown_mult
        last_alert = self._state.get("lastAlertTs")
        if last_alert is not None and (cur - float(last_alert)) < eff_cooldown_sec:
            return None

        # 5. Flow protection & high-stress early relaxation cue
        s_val = (stress_info or {}).get("value")
        high_stress = isinstance(s_val, (int, float)) and int(s_val) >= 75

        now_slot = (wb_summary or {}).get("nowSlot") if isinstance(wb_summary, dict) else None
        has_now = bool(now_slot and (now_slot.get("title") or now_slot.get("id")))
        in_deep_flow = bool(
            pc
            and not pc.get("locked")
            and int(pc.get("idleSec", 999)) < self.flow_pause_idle_sec
            and has_now
            and not high_stress
        )
        if high_stress:
            eff_thresh = float(min(self.sedentary_min, 35))
        else:
            eff_thresh = float(self.flow_max_min if in_deep_flow else self.sedentary_min)
        if seated_min < eff_thresh:
            return None

        # 6. Build actionable, concise Chinese native wrist alert + hydration & stress synergy
        wat = water_state if water_state is not None else _load_water_state(self.data_dir)
        wat_rem = wat.get("remaining")
        if wat_rem is None and "count" in wat:
            wat_rem = int(wat.get("target") or 8) - int(wat.get("count") or 0)

        seated_int = int(round(seated_min))
        if high_stress:
            title = f"压力偏高({int(s_val)}) · 建议放松"
            parts = ["建议起身做 2 分钟呼吸放松"]
        else:
            title = f"久坐 {seated_int} 分钟 · 起身动动"
            parts = ["站起来走 2 分钟、活动肩颈"]
        if isinstance(wat_rem, int) and wat_rem > 0:
            parts.append(f"顺手喝杯水（还差 {wat_rem} 杯）")
        if has_now and in_deep_flow:
            parts.append("专注已满上限，小休一下更高效")
        body = "，".join(parts)

        self._state["lastAlertTs"] = round(cur, 1)
        self._state["alertsToday"] = int(self._state.get("alertsToday") or 0) + 1
        new_consec = int(self._state.get("consecutiveAlerts") or 0) + 1
        self._state["consecutiveAlerts"] = new_consec
        self._save_state()

        reason = "high_stress" if high_stress else ("flow_cap" if in_deep_flow else ("pc_band_fused" if pc_at_desk else "band_awake_sedentary"))
        return DeskAlert(
            title=title,
            body=body,
            app_name="办公护航",
            reason=reason,
            seated_min=seated_int,
            launch_focus=(new_consec <= 2),
        )

    def mark_break_taken(self, *, now_ts: float | None = None) -> None:
        """Reset sedentary timer when user completes a guided stand-up/stretch break."""
        self._reload_state()
        cur = float(time.time() if now_ts is None else now_ts)
        self._state["sedentaryStartTs"] = None
        self._state["lastBreakTs"] = round(cur, 1)
        self._state["consecutiveAlerts"] = 0
        blog = list(self._state.get("breakLog") or [])
        blog.append({"ts": round(cur, 1), "source": "desk_coach"})
        self._state["breakLog"] = blog[-60:]
        self._save_state()


def compute_focus_score(
    *,
    planned_min: int,
    actual_min: float,
    activity_rows: list[dict[str, Any]],
    rhr: int = 66,
    pc_rows: list[dict[str, Any]] | None = None,
    prior_scores: list[int] | None = None,
) -> dict[str, Any]:
    """Compute a transparent, multi-modal relative Focus Immersion Score (0..100).

    Combines wrist biometric signals (steps continuity, HR calmness & drowsiness check,
    hardware wrist micro-motion) with optional PC presence history (active ratio &
    app-switching stability) and completion ratio, then compares against personal baseline.
    """
    planned = max(1, int(planned_min))
    actual = max(0.5, float(actual_min))
    comp_ratio = min(1.0, actual / float(planned))
    completion_pts = round(15.0 * comp_ratio, 1)

    # 1. Wrist presence & continuity (30 pts max)
    n_act = len(activity_rows)
    total_steps = sum(int(r.get("steps") or 0) for r in activity_rows)
    hrs = [int(r["heart_rate"]) for r in activity_rows if r.get("heart_rate") and int(r["heart_rate"]) > 0]
    hr_cov = (len(hrs) / n_act) if n_act > 0 else 1.0
    if n_act >= 2:
        step_pen = min(18.0, max(0.0, (total_steps - 15) / 10.0))
        off_pen = 12.0 if hr_cov < 0.5 else (5.0 if hr_cov < 0.8 else 0.0)
        presence_pts = max(0.0, 30.0 - step_pen - off_pen)
    else:
        # Band hadn't synced latest minutes yet -> neutral baseline
        presence_pts = 24.0

    # 2. Biometric immersion (30 pts max: awake calmness, zero drowsiness, HRV stress & desk motion)
    sleep_hr_thresh = min(max(int(rhr) - 2, 58), 68)
    drowsy_min = 0
    motion_min = 0
    hr_mean = 0.0
    hr_sd = 0.0
    stresses = [int(r["stress"]) for r in activity_rows if r.get("stress") and 0 < int(r["stress"]) < 100]
    stress_avg = round(statistics.mean(stresses), 1) if stresses else None
    stress_max = max(stresses) if stresses else None
    if len(hrs) >= 2:
        hr_mean = statistics.mean(hrs)
        hr_sd = statistics.pstdev(hrs)
        for r in activity_rows:
            rk = r.get("raw_kind")
            hr_v = int(r.get("heart_rate") or 0)
            kcal_v = int(r.get("active_calories") or 0)
            ri = int(r.get("raw_intensity") or 0)
            if ri >= 1 or kcal_v > 0:
                motion_min += 1
            if (rk == 7 and hr_v > 0 and hr_v <= sleep_hr_thresh) or (hr_v > 0 and hr_v <= sleep_hr_thresh - 4 and kcal_v == 0):
                drowsy_min += 1
        drowsy_ratio = drowsy_min / max(1, n_act)
        calm_pen = min(10.0, max(0.0, (hr_sd - 8.5) * 1.4))
        drowsy_pen = min(16.0, drowsy_ratio * 24.0)
        stress_adj = 0.0
        if stress_avg is not None:
            if stress_avg >= 75 or (stress_max is not None and stress_max >= 82):
                stress_adj = -6.0
            elif stress_avg >= 62:
                stress_adj = -2.5
            elif stress_avg <= 50:
                stress_adj = 1.5
        motion_bonus = 2.0 if (0.08 <= (motion_min / max(1, n_act)) <= 0.65) else 0.0
        bio_pts = max(0.0, min(30.0, 28.0 - calm_pen - drowsy_pen + motion_bonus + stress_adj))
    else:
        bio_pts = 23.0

    # 3. PC engagement (25 pts max when PC heartbeats are present during session)
    pc_list = pc_rows or []
    has_pc = len(pc_list) >= 2
    pc_active_ratio = None
    app_switches = 0
    if has_pc:
        active_cnt = sum(1 for p in pc_list if not p.get("locked") and int(p.get("idleSec", 999)) < 180)
        pc_active_ratio = active_cnt / len(pc_list)
        prev_app = ""
        for p in pc_list:
            app = str(p.get("app") or "").lower()
            if app and prev_app and app != prev_app:
                app_switches += 1
            if app:
                prev_app = app
        switch_rate = app_switches / max(1.0, len(pc_list) - 1)
        switch_pen = min(7.0, max(0.0, (switch_rate - 0.35) * 14.0))
        pc_pts = max(0.0, min(25.0, 25.0 * pc_active_ratio - switch_pen))
        total_raw = presence_pts + bio_pts + pc_pts + completion_pts
    else:
        # Re-normalize 75 available pts -> 100 when pure wrist mode (no PC heartbeats)
        pc_pts = None
        total_raw = (presence_pts + bio_pts + completion_pts) * (100.0 / 75.0)

    score = max(0, min(100, int(round(total_raw))))
    grade = "S" if score >= 90 else ("A" if score >= 80 else ("B" if score >= 68 else "C"))

    hist = [int(x) for x in (prior_scores or []) if isinstance(x, (int, float))]
    if hist:
        base_avg = round(sum(hist) / len(hist), 1)
        rel_delta = int(round(score - base_avg))
        rel_label = f"较近期均值 {'+' if rel_delta >= 0 else ''}{rel_delta}分"
    else:
        base_avg = None
        rel_delta = 0
        rel_label = "首次专注基准"

    # Human diagnosis
    reasons = []
    if comp_ratio < 0.8:
        reasons.append(f"提前结束({int(round(actual))}/{planned}分)")
    if total_steps > 40:
        reasons.append(f"中途走动{total_steps}步")
    elif n_act >= 2 and hr_cov < 0.6:
        reasons.append("中途疑似摘表")
    if drowsy_min >= max(3, int(n_act * 0.25)):
        reasons.append("心率偏低趋近困倦")
    elif stress_avg is not None and (stress_avg >= 75 or (stress_max is not None and stress_max >= 82)):
        reasons.append(f"压力偏高(压{int(round(stress_avg))})建议放松")
    elif stress_avg is not None and stress_avg >= 62:
        reasons.append(f"略紧绷(压{int(round(stress_avg))})宜轻任务")
    elif hr_sd > 11.5:
        reasons.append("心率波动偏大")
    if pc_active_ratio is not None and pc_active_ratio < 0.6:
        reasons.append("电脑活跃偏低")
    elif app_switches >= max(6, int(len(pc_list) * 0.55)) and has_pc:
        reasons.append("切屏较频繁")

    if not reasons:
        if score >= 88:
            summary = "心率平稳无离座，高度投入"
        elif score >= 75:
            summary = "整体专注稳定，节奏不错"
        else:
            summary = "保持在位，可再提升连贯度"
    else:
        summary = " · ".join(reasons[:2])

    return {
        "score": score,
        "grade": grade,
        "relDelta": rel_delta,
        "relLabel": rel_label,
        "baselineAvg": base_avg,
        "summary": summary,
        "detail": {
            "presencePts": round(presence_pts, 1),
            "bioPts": round(bio_pts, 1),
            "pcPts": round(pc_pts, 1) if pc_pts is not None else None,
            "completionPts": completion_pts,
            "steps": total_steps,
            "hrMean": round(hr_mean, 1) if hr_mean else None,
            "hrSd": round(hr_sd, 1) if hr_sd else None,
            "stressAvg": stress_avg,
            "stressMax": stress_max,
            "drowsyMin": drowsy_min,
            "pcActivePct": round(pc_active_ratio * 100) if pc_active_ratio is not None else None,
            "appSwitches": app_switches if has_pc else None,
            "dataSource": "wrist+pc" if has_pc else ("wrist" if n_act >= 2 else "timer_only"),
        },
    }


FOCUS_STATE_FILE = "focus_state.json"


class FocusSessionStore:
    """NAS-side Pomodoro, 2-min stretch, and daily 2-min Kettlebell state + focus scoring."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / FOCUS_STATE_FILE
        self._state = self._load()

    def _load(self) -> dict[str, Any]:
        raw = read_json_dict(self.path)
        if raw:
            return raw
        return {
            "active": None,
            "todayDate": "",
            "todayPomodoros": 0,
            "todayBreaks": 0,
            "todayFocusMin": 0,
            "todayKbSets": 0,
            "todayKbReps": 0,
            "todayKbVolKg": 0,
            "kbWeightKg": 16,
            "lastFocusScore": None,
            "scoreHistory": [],
            "kbHistory": [],
        }

    def _save(self) -> None:
        _atomic_write_json(self.path, self._state)

    def _roll_day(self, local_day: str) -> None:
        if local_day and self._state.get("todayDate") != local_day:
            self._state["todayDate"] = local_day
            self._state["todayPomodoros"] = 0
            self._state["todayBreaks"] = 0
            self._state["todayFocusMin"] = 0
            self._state["todayKbSets"] = 0
            self._state["todayKbReps"] = 0
            self._state["todayKbVolKg"] = 0

    def start_pomodoro(
        self,
        minutes: int,
        *,
        title: str = "",
        task_id: str = "",
        now_ts: float | None = None,
        local_day: str = "",
    ) -> dict[str, Any]:
        cur = float(time.time() if now_ts is None else now_ts)
        self._roll_day(local_day)
        mins = max(1, min(120, int(minutes)))
        self._state["active"] = {
            "mode": "focus",
            "title": (title or "自由专注")[:40],
            "taskId": str(task_id or "")[:64],
            "totalMin": mins,
            "startTs": round(cur, 1),
            "endTs": round(cur + mins * 60.0, 1),
            "notified": False,
        }
        self._save()
        return self.snapshot(now_ts=cur)

    def stop_pomodoro(
        self,
        *,
        activity_rows: list[dict[str, Any]] | None = None,
        rhr: int = 66,
        pc_rows: list[dict[str, Any]] | None = None,
        now_ts: float | None = None,
        local_day: str = "",
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """Stop an active Pomodoro; if >= 3 min elapsed, compute and save a relative focus score."""
        cur = float(time.time() if now_ts is None else now_ts)
        self._roll_day(local_day)
        act = self._state.get("active")
        score_obj = None
        if isinstance(act, dict):
            start_ts = float(act.get("startTs") or cur)
            actual_min = max(0.0, (cur - start_ts) / 60.0)
            planned_min = int(act.get("totalMin") or 25)
            if actual_min >= 3.0:
                score_obj = self._record_scored_session(
                    planned_min=planned_min,
                    actual_min=actual_min,
                    title=str(act.get("title") or "自由专注"),
                    activity_rows=activity_rows or [],
                    rhr=rhr,
                    pc_rows=pc_rows if pc_rows is not None else load_pc_presence_window(self.data_dir, start_ts, cur),
                    completed=False,
                    now_ts=cur,
                )
        self._state["active"] = None
        self._save()
        return self.snapshot(now_ts=cur), score_obj

    def _record_scored_session(
        self,
        *,
        planned_min: int,
        actual_min: float,
        title: str,
        activity_rows: list[dict[str, Any]],
        rhr: int,
        pc_rows: list[dict[str, Any]],
        completed: bool,
        now_ts: float,
    ) -> dict[str, Any]:
        hist = list(self._state.get("scoreHistory") or [])
        prior = [int(x.get("score")) for x in hist[-10:] if isinstance(x, dict) and x.get("score") is not None]
        sc = compute_focus_score(
            planned_min=planned_min,
            actual_min=actual_min,
            activity_rows=activity_rows,
            rhr=rhr,
            pc_rows=pc_rows,
            prior_scores=prior,
        )
        entry = {
            "ts": round(now_ts, 1),
            "title": title[:32],
            "plannedMin": planned_min,
            "actualMin": round(actual_min, 1),
            "completed": completed,
            **sc,
        }
        hist.append(entry)
        self._state["scoreHistory"] = hist[-20:]
        self._state["lastFocusScore"] = entry
        return entry

    def record_break_done(
        self,
        *,
        active_score: int = 0,
        walk_steps: int = 0,
        walk_verified: bool | None = None,
        step_audit: str = "",
        duration_sec: int = 120,
        now_ts: float | None = None,
        local_day: str = "",
    ) -> dict[str, Any]:
        cur = float(time.time() if now_ts is None else now_ts)
        self._roll_day(local_day)
        score = max(0, min(100, int(active_score)))
        steps = max(0, int(walk_steps))
        audit_s = str(step_audit)[:48] if step_audit else ""
        self._state["todayBreaks"] = int(self._state.get("todayBreaks") or 0) + 1
        self._state["lastBreakScore"] = score
        self._state["lastBreakWalkSteps"] = steps
        if walk_verified is not None:
            self._state["lastBreakWalkVerified"] = bool(walk_verified)
        if audit_s:
            self._state["lastBreakStepAudit"] = audit_s
        self._state["lastBreakTs"] = round(cur, 1)
        b_hist = list(self._state.get("breakHistory") or [])
        b_hist.append(
            {
                "ts": round(cur, 1),
                "date": local_day,
                "durationSec": max(30, int(duration_sec)),
                "activeScore": score,
                "walkSteps": steps,
                "walkVerified": bool(walk_verified) if walk_verified is not None else None,
                "stepAudit": audit_s,
            }
        )
        self._state["breakHistory"] = b_hist[-60:]
        self._save()
        return self.snapshot(now_ts=cur)

    def record_kettlebell_done(
        self,
        *,
        reps: int,
        weight_kg: int = 16,
        duration_sec: int = 120,
        peak_g: float = 0.0,
        pace_rpm: float = 0.0,
        now_ts: float | None = None,
        local_day: str = "",
    ) -> dict[str, Any]:
        cur = float(time.time() if now_ts is None else now_ts)
        self._roll_day(local_day)
        r = max(0, min(500, int(reps)))
        w = max(4, min(48, int(weight_kg)))
        vol = r * w
        self._state["kbWeightKg"] = w
        self._state["todayKbSets"] = int(self._state.get("todayKbSets") or 0) + 1
        self._state["todayKbReps"] = int(self._state.get("todayKbReps") or 0) + r
        self._state["todayKbVolKg"] = int(self._state.get("todayKbVolKg") or 0) + vol
        kb_hist = list(self._state.get("kbHistory") or [])
        kb_hist.append(
            {
                "ts": round(cur, 1),
                "date": local_day,
                "reps": r,
                "weightKg": w,
                "volumeKg": vol,
                "durationSec": max(1, int(duration_sec)),
                "peakG": round(float(peak_g), 2),
                "paceRpm": round(float(pace_rpm), 1),
            }
        )
        self._state["kbHistory"] = kb_hist[-30:]
        self._save()
        return self.snapshot(now_ts=cur)

    def peek_due_session(self, *, now_ts: float | None = None) -> dict[str, Any] | None:
        cur = float(time.time() if now_ts is None else now_ts)
        act = self._state.get("active")
        if not isinstance(act, dict) or act.get("notified"):
            return None
        if cur >= float(act.get("endTs") or 0.0):
            return dict(act)
        return None

    def pop_due_alert(
        self,
        *,
        activity_rows: list[dict[str, Any]] | None = None,
        rhr: int = 66,
        pc_rows: list[dict[str, Any]] | None = None,
        now_ts: float | None = None,
        local_day: str = "",
    ) -> DeskAlert | None:
        """Finalize a due Pomodoro, compute its relative immersion score, and return alert."""
        cur = float(time.time() if now_ts is None else now_ts)
        self._roll_day(local_day)
        act = self._state.get("active")
        if not isinstance(act, dict) or act.get("notified"):
            return None
        end_ts = float(act.get("endTs") or 0.0)
        if cur < end_ts:
            return None
        mins = int(act.get("totalMin") or 25)
        start_ts = float(act.get("startTs") or (end_ts - mins * 60.0))
        ttl = str(act.get("title") or "专注")
        scored = self._record_scored_session(
            planned_min=mins,
            actual_min=float(mins),
            title=ttl,
            activity_rows=activity_rows or [],
            rhr=rhr,
            pc_rows=pc_rows if pc_rows is not None else load_pc_presence_window(self.data_dir, start_ts, cur),
            completed=True,
            now_ts=cur,
        )
        self._state["todayPomodoros"] = int(self._state.get("todayPomodoros") or 0) + 1
        self._state["todayFocusMin"] = int(self._state.get("todayFocusMin") or 0) + mins
        self._state["active"] = None
        self._save()
        return DeskAlert(
            title=f"番茄完成 · {scored['score']}分({scored['grade']})",
            body=f"{scored['relLabel']}｜{scored['summary']}，起来拉伸2分钟",
            app_name="专注起身",
            reason="pomodoro_done",
            seated_min=mins,
        )

    def set_pending_alert(
        self,
        *,
        tab: str,
        title: str,
        body: str,
        reason: str = "",
        now_ts: float | None = None,
    ) -> None:
        cur = float(time.time() if now_ts is None else now_ts)
        self._state["pendingAlert"] = {
            "ts": round(cur, 1),
            "tab": tab if tab in ("focus", "break", "kb") else "break",
            "title": str(title or "")[:36],
            "body": str(body or "")[:80],
            "reason": str(reason or ""),
        }
        self._save()

    def pop_pending_alert(self, *, now_ts: float | None = None, max_age_sec: int = 180) -> dict[str, Any] | None:
        cur = float(time.time() if now_ts is None else now_ts)
        pa = self._state.get("pendingAlert")
        if not isinstance(pa, dict):
            return None
        self._state["pendingAlert"] = None
        self._save()
        if (cur - float(pa.get("ts") or 0.0)) > max_age_sec:
            return None
        return pa

    def snapshot(self, *, now_ts: float | None = None) -> dict[str, Any]:
        cur = float(time.time() if now_ts is None else now_ts)
        act = self._state.get("active")
        active_out = None
        if isinstance(act, dict):
            rem = max(0, int(round(float(act.get("endTs") or 0.0) - cur)))
            if rem > 0:
                active_out = {
                    **act,
                    "remainSec": rem,
                    "endTsMs": int(round(float(act.get("endTs") or 0.0) * 1000)),
                }
        last_sc = self._state.get("lastFocusScore")
        return {
            "active": active_out,
            "todayPomodoros": int(self._state.get("todayPomodoros") or 0),
            "todayBreaks": int(self._state.get("todayBreaks") or 0),
            "todayFocusMin": int(self._state.get("todayFocusMin") or 0),
            "todayKbSets": int(self._state.get("todayKbSets") or 0),
            "todayKbReps": int(self._state.get("todayKbReps") or 0),
            "todayKbVolKg": int(self._state.get("todayKbVolKg") or 0),
            "kbWeightKg": int(self._state.get("kbWeightKg") or 16),
            "lastBreakWalkSteps": int(self._state.get("lastBreakWalkSteps") or 0),
            "lastBreakWalkVerified": self._state.get("lastBreakWalkVerified"),
            "lastBreakStepAudit": str(self._state.get("lastBreakStepAudit") or ""),
            "lastFocusScore": last_sc if isinstance(last_sc, dict) else None,
        }
