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
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger("miband_sync.desk_coach")

PC_PRESENCE_FILE = "pc_presence.json"
DESK_COACH_STATE_FILE = "desk_coach_state.json"


def _atomic_write_json(path: Path, obj: dict[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(obj, ensure_ascii=False, indent=2) + "\n"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception as exc:
        logger.warning("Failed atomic JSON write %s: %s", path, exc)
        try:
            tmp.unlink(missing_ok=True)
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
    return record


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
    except Exception:
        return None


def _load_water_state(data_dir: Path) -> dict[str, Any]:
    path = Path(data_dir) / "water_state.json"
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


@dataclass(frozen=True)
class DeskAlert:
    title: str
    body: str
    app_name: str
    reason: str
    seated_min: int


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
        if self.state_path.is_file():
            try:
                raw = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    return raw
            except Exception:
                pass
        return {
            "sedentaryStartTs": None,
            "lastAlertTs": None,
            "lastBandState": "UNKNOWN",
            "alertsToday": 0,
            "lastResetDay": "",
        }

    def _save_state(self) -> None:
        _atomic_write_json(self.state_path, self._state)

    def snapshot(self) -> dict[str, Any]:
        return dict(self._state)

    def evaluate(
        self,
        band_state: dict[str, Any],
        *,
        now_ts: float | None = None,
        pc_presence: dict[str, Any] | None = None,
        wb_summary: dict[str, Any] | None = None,
        water_state: dict[str, Any] | None = None,
        local_day: str = "",
    ) -> DeskAlert | None:
        """Evaluate fused Band + PC + WorkBench + Water state; return a DeskAlert when due."""
        cur = float(time.time() if now_ts is None else now_ts)
        if local_day and self._state.get("lastResetDay") != local_day:
            self._state["alertsToday"] = 0
            self._state["lastResetDay"] = local_day

        bstate = str(band_state.get("state") or "UNKNOWN")
        self._state["lastBandState"] = bstate

        pc = pc_presence if pc_presence is not None else load_pc_presence(
            self.data_dir, now_ts=cur, max_age_sec=self.pc_fresh_sec
        )
        pc_working = bool(pc and not pc.get("locked") and int(pc.get("idleSec", 999)) < 300)

        # 1. Hard stop on sleep, off-wrist, or active walking
        if bstate in ("SLEEP", "OFF_WRIST", "ACTIVE"):
            if self._state.get("sedentaryStartTs") is not None:
                self._state["sedentaryStartTs"] = None
                self._save_state()
            return None

        # 2. Must have awake-sedentary proof from either wrist or active PC
        band_awake_sed = bstate == "AWAKE_SEDENTARY"
        if not band_awake_sed and not pc_working:
            return None

        # 3. Anchor or maintain continuous seated timer
        band_sed_min = int(band_state.get("sedentary_minutes") or 0)
        start_ts = self._state.get("sedentaryStartTs")
        if start_ts is None:
            seed_back = min(band_sed_min, self.sedentary_min) if band_awake_sed else 0
            start_ts = cur - seed_back * 60.0
            self._state["sedentaryStartTs"] = round(start_ts, 1)
            self._save_state()
        else:
            # If band history shows even longer unbroken seated streak, keep earlier anchor
            if band_awake_sed and band_sed_min > 0:
                hist_start = cur - band_sed_min * 60.0
                if hist_start < float(start_ts):
                    start_ts = hist_start
                    self._state["sedentaryStartTs"] = round(start_ts, 1)
                    self._save_state()

        seated_min = max(0.0, (cur - float(start_ts)) / 60.0)

        # 4. Respect video meetings and cooldown window
        if pc and pc.get("inMeeting"):
            return None

        last_alert = self._state.get("lastAlertTs")
        if last_alert is not None and (cur - float(last_alert)) < self.cooldown_min * 60.0:
            return None

        # 5. Flow protection: active typing + WorkBench NOW focus defers up to `flow_max_min`,
        #    firing either at a natural >=25s pause past `sedentary_min` or at `flow_max_min`.
        now_slot = (wb_summary or {}).get("nowSlot") if isinstance(wb_summary, dict) else None
        has_now = bool(now_slot and (now_slot.get("title") or now_slot.get("id")))
        in_deep_flow = bool(
            pc
            and not pc.get("locked")
            and int(pc.get("idleSec", 999)) < self.flow_pause_idle_sec
            and has_now
        )
        eff_thresh = float(self.flow_max_min if in_deep_flow else self.sedentary_min)
        if seated_min < eff_thresh:
            return None

        # 6. Build actionable, concise Chinese native wrist alert + hydration synergy
        wat = water_state if water_state is not None else _load_water_state(self.data_dir)
        wat_rem = wat.get("remaining")
        if wat_rem is None and "count" in wat:
            wat_rem = int(wat.get("target") or 8) - int(wat.get("count") or 0)

        seated_int = int(round(seated_min))
        title = f"久坐 {seated_int} 分钟 · 起身动动"
        parts = ["站起来走 2 分钟、活动肩颈"]
        if isinstance(wat_rem, int) and wat_rem > 0:
            parts.append(f"顺手喝杯水（还差 {wat_rem} 杯）")
        if has_now and in_deep_flow:
            parts.append("专注已满上限，小休一下更高效")
        body = "，".join(parts)

        self._state["lastAlertTs"] = round(cur, 1)
        self._state["alertsToday"] = int(self._state.get("alertsToday") or 0) + 1
        self._save_state()

        reason = "flow_cap" if in_deep_flow else ("pc_band_fused" if pc_working else "band_awake_sedentary")
        return DeskAlert(
            title=title,
            body=body,
            app_name="办公护航",
            reason=reason,
            seated_min=seated_int,
        )

    def mark_break_taken(self, *, now_ts: float | None = None) -> None:
        """Reset sedentary timer when user completes a guided stand-up/stretch break."""
        cur = float(time.time() if now_ts is None else now_ts)
        self._state["sedentaryStartTs"] = None
        self._state["lastBreakTs"] = round(cur, 1)
        self._save_state()


FOCUS_STATE_FILE = "focus_state.json"


class FocusSessionStore:
    """NAS-side Pomodoro & 2-min break state so wrist focus timers fire on time with screen OFF."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / FOCUS_STATE_FILE
        self._state = self._load()

    def _load(self) -> dict[str, Any]:
        if self.path.is_file():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    return raw
            except Exception:
                pass
        return {
            "active": None,
            "todayDate": "",
            "todayPomodoros": 0,
            "todayBreaks": 0,
            "todayFocusMin": 0,
        }

    def _save(self) -> None:
        _atomic_write_json(self.path, self._state)

    def _roll_day(self, local_day: str) -> None:
        if local_day and self._state.get("todayDate") != local_day:
            self._state["todayDate"] = local_day
            self._state["todayPomodoros"] = 0
            self._state["todayBreaks"] = 0
            self._state["todayFocusMin"] = 0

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

    def stop_pomodoro(self, *, now_ts: float | None = None) -> dict[str, Any]:
        self._state["active"] = None
        self._save()
        return self.snapshot(now_ts=now_ts)

    def record_break_done(
        self,
        *,
        active_score: int = 0,
        now_ts: float | None = None,
        local_day: str = "",
    ) -> dict[str, Any]:
        cur = float(time.time() if now_ts is None else now_ts)
        self._roll_day(local_day)
        self._state["todayBreaks"] = int(self._state.get("todayBreaks") or 0) + 1
        self._state["lastBreakScore"] = max(0, min(100, int(active_score)))
        self._state["lastBreakTs"] = round(cur, 1)
        self._save()
        return self.snapshot(now_ts=cur)

    def pop_due_alert(self, *, now_ts: float | None = None, local_day: str = "") -> DeskAlert | None:
        """Check whether an active Pomodoro reached endTs; fires once and increments stats."""
        cur = float(time.time() if now_ts is None else now_ts)
        self._roll_day(local_day)
        act = self._state.get("active")
        if not isinstance(act, dict) or act.get("notified"):
            return None
        end_ts = float(act.get("endTs") or 0.0)
        if cur < end_ts:
            return None
        mins = int(act.get("totalMin") or 25)
        ttl = str(act.get("title") or "专注")
        self._state["todayPomodoros"] = int(self._state.get("todayPomodoros") or 0) + 1
        self._state["todayFocusMin"] = int(self._state.get("todayFocusMin") or 0) + mins
        self._state["active"] = None
        self._save()
        return DeskAlert(
            title=f"番茄完成 · {mins}分钟",
            body=f"「{ttl[:16]}」已到点，起身做 2 分钟拉伸并喝口水",
            app_name="专注起身",
            reason="pomodoro_done",
            seated_min=mins,
        )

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
        return {
            "active": active_out,
            "todayPomodoros": int(self._state.get("todayPomodoros") or 0),
            "todayBreaks": int(self._state.get("todayBreaks") or 0),
            "todayFocusMin": int(self._state.get("todayFocusMin") or 0),
        }
