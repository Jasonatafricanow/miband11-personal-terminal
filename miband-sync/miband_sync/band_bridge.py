"""Compact 4-module Band Bridge (diet, recipes, supplements, sleep) for Mi Band 11 Vela .rpk.

Pulls live data from local nutrition-tracker-mcp (http://127.0.0.1:3456) and merges it with
high-granularity sleep/vitals from HealthRawStore into a compact JSON payload (< 2 KB) ideal
for BLE RpkMessage (@system.interconnect) and HTTP preview.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import statistics
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .aggregator import aggregate_day
from .config import Config, read_json_dict
from .config import write_json_atomic as _atomic_write_json
from .http_utils import get_json, post_json
from .raw_store import HealthRawStore

logger = logging.getLogger("miband_sync.band_bridge")

WATER_TARGET_DEFAULT = 8
LONG_SLEEP_MIN_MINUTES = 180
MAX_SLEEP_CYCLE_AGE_SEC = 48 * 3600
RECENT_BASELINE_WINDOW_SEC = 14 * 24 * 3600


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    raw = read_json_dict(path)
    return raw if raw else None


def _water_state_path(data_dir: Path) -> Path:
    return Path(data_dir) / "water_state.json"


def _water_events_path(data_dir: Path) -> Path:
    return Path(data_dir) / "water_events.jsonl"


def _sleep_cycle_state_path(data_dir: Path) -> Path:
    return Path(data_dir) / "sleep_cycle_state.json"


def sync_water_state_cycle(
    data_dir: Path,
    cycle_key: str,
    *,
    target: int = WATER_TARGET_DEFAULT,
    tz: Any | None = None,
) -> dict[str, Any]:
    """Roll `water_state.json` forward when a new sleep cycle starts, preserving natural-day history.

    Before resetting `water_state.json` to 0 for `cycle_key`, if the previous cycle had `count > 0`
    and its natural day has no entries in `water_events.jsonl` yet, backfill a synthetic event so
    Health Connect (`load_water_daily_summary`) never loses previously recorded hydration.
    """
    ck = str(cycle_key or "").strip()
    if not ck:
        return load_water_state(data_dir, ck, target=target)

    path = _water_state_path(data_dir)
    raw = _read_json_dict(path)
    if raw is not None:
        old_ck = str(raw.get("cycleKey") or "").strip()
        if old_ck == ck:
            return load_water_state(data_dir, ck, target=target)
        old_cnt = max(0, int(raw.get("count") or 0))
        old_tgt = max(1, int(raw.get("target") or target))
        if old_cnt > 0:
            old_ms = int(raw.get("updatedAtMs") or 0)
            if old_ms <= 0 and raw.get("updatedAt"):
                odt = _parse_iso_ts(raw.get("updatedAt"))
                if odt is not None:
                    old_ms = int(odt.timestamp() * 1000)
            if old_ms <= 0:
                old_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
            old_dt = datetime.fromtimestamp(old_ms / 1000.0, tz=timezone.utc)
            old_local = old_dt.astimezone(tz) if tz is not None else old_dt
            old_day = old_local.strftime("%Y-%m-%d")
            existing_evs = load_water_events(data_dir, since_ms=0, limit=1000)
            has_cycle_ev = any(
                str(ev.get("cycleKey") or "") == old_ck and old_ck
                for ev in existing_evs
            )
            has_day_ev = any(
                (
                    datetime.fromtimestamp(int(ev.get("tsMs") or 0) / 1000.0, tz=timezone.utc)
                    .astimezone(tz)
                    .strftime("%Y-%m-%d")
                    if (tz is not None and int(ev.get("tsMs") or 0) > 0)
                    else str(ev.get("date") or "")
                )
                == old_day
                for ev in existing_evs
            )
            if not has_cycle_ev and not has_day_ev:
                ev = {
                    "tsMs": old_ms,
                    "date": old_day,
                    "delta": old_cnt,
                    "volumeMl": old_cnt * 250,
                    "cycleKey": old_ck,
                    "countAfter": old_cnt,
                    "backfilled": True,
                }
                try:
                    ev_path = _water_events_path(data_dir)
                    ev_path.parent.mkdir(parents=True, exist_ok=True)
                    with open(ev_path, "a", encoding="utf-8") as fh:
                        fh.write(json.dumps(ev, ensure_ascii=False, separators=(",", ":")) + "\n")
                except OSError as exc:
                    logger.warning("Failed appending backfilled water event: %s", exc)
        target = old_tgt

    now_utc = datetime.now(timezone.utc)
    now_ms = int(now_utc.timestamp() * 1000)
    rolled = {
        "cycleKey": ck,
        "count": 0,
        "target": int(target),
        "remaining": int(target),
        "updatedAt": now_utc.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "updatedAtMs": now_ms,
    }
    try:
        _atomic_write_json(path, rolled)
    except OSError as exc:
        logger.warning("Failed writing rolled water_state.json: %s", exc)
    return {
        "cycleKey": ck,
        "count": 0,
        "target": int(target),
        "remaining": int(target),
        "updatedAtMs": now_ms,
    }


def load_water_state(data_dir: Path, cycle_key: str, *, target: int = WATER_TARGET_DEFAULT) -> dict[str, Any]:
    """Load persistent water count for the active sleep-linked cycle (auto-resets on new cycle)."""
    path = _water_state_path(data_dir)
    count = 0
    updated_at_ms = 0
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and (not cycle_key or str(raw.get("cycleKey") or "") == str(cycle_key)):
                count = max(0, int(raw.get("count") or 0))
                if raw.get("updatedAtMs"):
                    updated_at_ms = int(raw["updatedAtMs"])
                elif raw.get("updatedAt"):
                    dt = _parse_iso_ts(raw.get("updatedAt"))
                    if dt is not None:
                        updated_at_ms = int(dt.timestamp() * 1000)
                if not cycle_key and raw.get("cycleKey"):
                    cycle_key = str(raw["cycleKey"])
        except (OSError, json.JSONDecodeError, ValueError, TypeError):
            count = 0
    return {
        "cycleKey": str(cycle_key),
        "count": count,
        "target": int(target),
        "remaining": int(target) - count,
        "updatedAtMs": updated_at_ms,
    }


def record_water_drink(
    data_dir: Path,
    cycle_key: str,
    *,
    delta: int = 1,
    abs_count: int | None = None,
    target: int = WATER_TARGET_DEFAULT,
    tz: Any | None = None,
) -> dict[str, Any]:
    """Increment or idempotently raise water intake for the active cycle (remaining may go negative)."""
    cur = load_water_state(data_dir, cycle_key, target=target)
    if abs_count is not None:
        new_count = max(cur["count"], max(0, int(abs_count)))
    else:
        inc = int(delta)
        new_count = max(0, cur["count"] + inc)
    actual_delta = new_count - cur["count"]
    now_utc = datetime.now(timezone.utc)
    now_ms = int(now_utc.timestamp() * 1000)
    local_dt = now_utc.astimezone(tz) if tz is not None else now_utc
    out = {
        "cycleKey": str(cycle_key),
        "count": new_count,
        "target": int(target),
        "remaining": int(target) - new_count,
        "updatedAt": now_utc.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "updatedAtMs": now_ms,
    }
    _atomic_write_json(_water_state_path(data_dir), out)
    if actual_delta != 0:
        ev = {
            "tsMs": now_ms,
            "date": local_dt.strftime("%Y-%m-%d"),
            "delta": actual_delta,
            "volumeMl": actual_delta * 250,
            "cycleKey": str(cycle_key),
            "countAfter": new_count,
        }
        try:
            ev_path = _water_events_path(data_dir)
            ev_path.parent.mkdir(parents=True, exist_ok=True)
            with open(ev_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(ev, ensure_ascii=False, separators=(",", ":")) + "\n")
        except OSError as exc:
            logger.warning("Failed appending water event log: %s", exc)
    return {
        "cycleKey": out["cycleKey"],
        "count": out["count"],
        "target": out["target"],
        "remaining": out["remaining"],
        "updatedAtMs": now_ms,
    }


def load_water_events(data_dir: Path, *, since_ms: int = 0, limit: int = 200) -> list[dict[str, Any]]:
    path = _water_events_path(data_dir)
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            ts = int(obj.get("tsMs") or 0)
            if ts > since_ms:
                rows.append(obj)
        except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
            continue
    rows.sort(key=lambda x: int(x.get("tsMs") or 0))
    return rows[-limit:] if len(rows) > limit else rows


def load_water_daily_summary(
    data_dir: Path,
    *,
    tz: Any,
    water_state: dict[str, Any] | None = None,
    days: int = 7,
) -> list[dict[str, Any]]:
    """Build natural-day clamped hydration totals for Health Connect (avoids 25h cross-midnight stretching)."""
    now_utc = datetime.now(timezone.utc)
    now_local = now_utc.astimezone(tz)
    cutoff_date = (now_local.date() - timedelta(days=max(1, days) - 1)).strftime("%Y-%m-%d")
    by_day: dict[str, dict[str, Any]] = {}

    for ev in load_water_events(data_dir, since_ms=0, limit=1000):
        ts = int(ev.get("tsMs") or 0)
        if ts <= 0:
            continue
        d_str = datetime.fromtimestamp(ts / 1000.0, tz=timezone.utc).astimezone(tz).strftime("%Y-%m-%d")
        if d_str < cutoff_date:
            continue
        slot = by_day.setdefault(
            d_str,
            {"dayDate": d_str, "count": 0, "volumeMl": 0, "firstTsMs": ts, "updatedAtMs": ts},
        )
        slot["count"] = max(0, slot["count"] + int(ev.get("delta") or 0))
        slot["volumeMl"] = max(0, slot["count"] * 250)
        slot["firstTsMs"] = min(slot["firstTsMs"], ts)
        slot["updatedAtMs"] = max(slot["updatedAtMs"], ts)

    # Fallback: if today (or updatedAt date) has water clicks recorded before water_events.jsonl existed,
    # inspect raw water_state.json directly so biological-cycle key shifts never drop today's hydration.
    raw_ws = _read_json_dict(_water_state_path(data_dir))
    cand_ws = raw_ws if (raw_ws and int(raw_ws.get("count") or 0) > 0) else (
        water_state if isinstance(water_state, dict) else None
    )
    if cand_ws and int(cand_ws.get("count") or 0) > 0:
        upd_ms = int(cand_ws.get("updatedAtMs") or 0)
        if upd_ms <= 0 and cand_ws.get("updatedAt"):
            udt = _parse_iso_ts(cand_ws.get("updatedAt"))
            if udt is not None:
                upd_ms = int(udt.timestamp() * 1000)
        if upd_ms <= 0:
            upd_ms = int(now_utc.timestamp() * 1000)
        ws_day = datetime.fromtimestamp(upd_ms / 1000.0, tz=timezone.utc).astimezone(tz).strftime("%Y-%m-%d")
        if ws_day >= cutoff_date and ws_day not in by_day:
            cnt = max(0, int(cand_ws.get("count") or 0))
            day_start_ms = int(datetime.strptime(ws_day, "%Y-%m-%d").replace(tzinfo=tz).timestamp() * 1000)
            by_day[ws_day] = {
                "dayDate": ws_day,
                "count": cnt,
                "volumeMl": cnt * 250,
                "firstTsMs": day_start_ms,
                "updatedAtMs": max(upd_ms, day_start_ms + 60_000),
            }

    out: list[dict[str, Any]] = []
    for d_str in sorted(by_day.keys()):
        it = by_day[d_str]
        day_start = datetime.strptime(d_str, "%Y-%m-%d").replace(tzinfo=tz)
        day_start_ms = int(day_start.timestamp() * 1000)
        day_end_cap = min(int((day_start + timedelta(days=1)).timestamp() * 1000) - 1000, int(now_utc.timestamp() * 1000))
        end_ms = max(day_start_ms + 60_000, min(day_end_cap, max(it["updatedAtMs"], day_start_ms + 60_000)))
        start_ms = max(day_start_ms, min(it["firstTsMs"], end_ms - 60_000))
        out.append(
            {
                "recordId": f"miband11:water:day:{d_str}",
                "dayDate": d_str,
                "count": it["count"],
                "volumeMl": it["volumeMl"],
                "startTsMs": start_ms,
                "endTsMs": end_ms,
                "updatedAtMs": it["updatedAtMs"],
            }
        )
    return out


def _load_saved_sleep_cycle(data_dir: Path) -> dict[str, Any] | None:
    raw = _read_json_dict(_sleep_cycle_state_path(data_dir))
    if raw is not None and raw.get("key") and raw.get("resetCalendarDate"):
        return raw
    return None


def _is_main_sleep_episode(ep: dict[str, Any], dynamic_min: int, same_day_eps: list[dict[str, Any]]) -> bool:
    """Judge whether a merged sleep episode qualifies as a main sleep (not a nap).

    Combines adaptive personal duration threshold, sleep-stage confirmation (when available),
    and within-day dominance so fragmented short naps never trigger a reset.
    """
    dur = int(ep.get("total_min") or 0)
    ep_stages = int(ep.get("deep_min") or 0) + int(ep.get("rem_min") or 0)
    # Confirmed staged sleep >= 180m (3h) always qualifies as a main sleep even if a recent
    # long recovery sleep temporarily pushed the adaptive threshold above 180m.
    if dur < dynamic_min and not (ep_stages > 0 and dur >= LONG_SLEEP_MIN_MINUTES):
        return False
    # If stages exist on the band, deep+REM > 0 strongly confirms real main sleep; if band
    # didn't report stages (both 0), accept purely on adaptive duration.
    has_stage_info = any((int(x.get("deep_min") or 0) + int(x.get("rem_min") or 0)) > 0 for x in same_day_eps)
    if has_stage_info and ep_stages == 0 and dur < max(dynamic_min + 45, 210):
        return False
    # Must be either the first main-grade sleep of its wake calendar day OR >= 85% of the day's max
    day_max = max((int(x.get("total_min") or 0) for x in same_day_eps), default=dur)
    return dur >= int(day_max * 0.85) or dur >= dynamic_min or (ep_stages > 0 and dur >= LONG_SLEEP_MIN_MINUTES)


def _resolve_same_day_locked_cycle(
    saved: dict[str, Any],
    chosen_ep: dict[str, Any],
    same_day_eps: list[dict[str, Any]],
    *,
    data_dir: Path,
    cand_date: str,
    baseline_min: int,
    dynamic_min: int,
) -> dict[str, Any]:
    """Keep once-per-day locked cycle unchanged, refreshing metadata in-place if primary sleep was re-calibrated."""
    saved_anchor = int(saved.get("anchorTs") or 0)
    cand_ts = int(chosen_ep["_wake_ts"])
    same_day_wakes = {int(ep["_wake_ts"]) for ep in same_day_eps}
    if saved_anchor not in same_day_wakes and cand_ts != saved_anchor:
        refreshed = {
            "key": str(saved["key"]),
            "anchorTs": cand_ts,
            "anchorLabel": chosen_ep["_local_wake"].strftime("%m-%d %H:%M") + "醒",
            "sleepMin": int(chosen_ep.get("total_min") or 0),
            "baselineMin": baseline_min,
            "thresholdMin": dynamic_min,
            "resetCalendarDate": cand_date,
            "mode": "sleep",
        }
        try:
            _atomic_write_json(_sleep_cycle_state_path(data_dir), refreshed)
        except OSError as exc:
            logger.warning("Failed refreshing sleep_cycle_state.json after calibration: %s", exc)
        return refreshed
    return {
        "key": str(saved["key"]),
        "anchorTs": saved_anchor,
        "anchorLabel": str(saved.get("anchorLabel") or ""),
        "sleepMin": int(saved.get("sleepMin") or 0),
        "baselineMin": baseline_min,
        "thresholdMin": dynamic_min,
        "resetCalendarDate": cand_date,
        "mode": "sleep",
    }


def resolve_sleep_cycle(
    store: HealthRawStore,
    config: Config,
    *,
    today_str: str,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Compute active biological day cycle using 3-layer adaptive rules:

    1. Recent sleep baseline (14-day personal median main-sleep duration) -> adaptive threshold
       `clamp(0.65 * baseline, 120..240 min)` instead of a rigid 180m cutoff.
    2. Main-sleep verification (duration + sleep-stage confirmation + daily dominance).
    3. Once-per-calendar-day guard: persisted in `<data_dir>/sleep_cycle_state.json`, so even
       if the user sleeps 4-5h twice within the same calendar day, quotas reset AT MOST ONCE
       per calendar date.
    """
    now = now_utc or datetime.now(timezone.utc)
    now_ts = int(now.timestamp())
    merged = store.list_merged_sleep_episodes(device_id=config.device_id, limit_rows=80, merge_gap_min=90)

    # Layer 1: Adaptive baseline from recent 14-day daily longest sleeps (>= 60m)
    recent_cutoff_ms = (now_ts - RECENT_BASELINE_WINDOW_SEC) * 1000
    day_longest: dict[str, int] = {}
    eps_by_local_date: dict[str, list[dict[str, Any]]] = {}
    valid_eps: list[dict[str, Any]] = []
    for ep in merged:
        wk_ms = int(ep.get("wakeup_ts_ms") or 0)
        wk_ts = wk_ms // 1000
        if not (1700000000 < wk_ts <= now_ts + 3600):
            continue
        local_wk = datetime.fromtimestamp(wk_ts, tz=timezone.utc).astimezone(config.tzinfo)
        local_date = local_wk.strftime("%Y-%m-%d")
        ep_enriched = dict(ep, _wake_ts=wk_ts, _local_wake=local_wk, _local_date=local_date)
        valid_eps.append(ep_enriched)
        eps_by_local_date.setdefault(local_date, []).append(ep_enriched)
        dur = int(ep.get("total_min") or 0)
        if wk_ms >= recent_cutoff_ms and dur >= 60:
            if dur > day_longest.get(local_date, 0):
                day_longest[local_date] = dur

    recent_samples = [v for v in day_longest.values() if v >= 120]
    if len(recent_samples) >= 3:
        baseline_min = int(round(statistics.median(recent_samples)))
        dynamic_min = max(165, min(195, int(round(baseline_min * 0.58))))
    elif recent_samples:
        baseline_min = int(round(statistics.median(recent_samples)))
        dynamic_min = max(165, min(195, int(round(baseline_min * 0.58))))
    else:
        baseline_min = LONG_SLEEP_MIN_MINUTES
        dynamic_min = LONG_SLEEP_MIN_MINUTES

    # Layer 2: Pick candidate main sleeps within the active 48h window.
    # For each calendar date, only the FIRST qualifying main sleep triggers that date's reset!
    first_main_by_date: dict[str, dict[str, Any]] = {}
    for ep in valid_eps:  # valid_eps is ascending by start_ts_ms
        wk_ts = int(ep["_wake_ts"])
        if (now_ts - wk_ts) > MAX_SLEEP_CYCLE_AGE_SEC:
            continue
        ldate = ep["_local_date"]
        if ldate in first_main_by_date:
            continue  # Once-per-calendar-day: ignore 2nd/3rd 4-5h sleeps on same calendar date
        if _is_main_sleep_episode(ep, dynamic_min, eps_by_local_date.get(ldate, [ep])):
            first_main_by_date[ldate] = ep

    saved = _load_saved_sleep_cycle(config.data_dir)
    if saved:
        saved_anchor = int(saved.get("anchorTs") or 0)
        if saved_anchor <= 1700000000 or (now_ts - saved_anchor) > MAX_SLEEP_CYCLE_AGE_SEC:
            saved = None

    chosen_ep: dict[str, Any] | None = None
    if first_main_by_date:
        latest_date = max(first_main_by_date.keys())
        chosen_ep = first_main_by_date[latest_date]

    # Layer 3: Persisted once-per-calendar-day guard
    if chosen_ep is not None:
        cand_date = str(chosen_ep["_local_date"])
        cand_ts = int(chosen_ep["_wake_ts"])
        if saved and str(saved.get("resetCalendarDate") or "") == cand_date:
            return _resolve_same_day_locked_cycle(
                saved,
                chosen_ep,
                eps_by_local_date.get(cand_date, []),
                data_dir=config.data_dir,
                cand_date=cand_date,
                baseline_min=baseline_min,
                dynamic_min=dynamic_min,
            )
        if saved and str(saved.get("resetCalendarDate") or "") > cand_date:
            # Never regress backward to an older calendar date
            return {
                "key": str(saved["key"]),
                "anchorTs": int(saved["anchorTs"]),
                "anchorLabel": str(saved.get("anchorLabel") or ""),
                "sleepMin": int(saved.get("sleepMin") or 0),
                "baselineMin": baseline_min,
                "thresholdMin": dynamic_min,
                "resetCalendarDate": str(saved["resetCalendarDate"]),
                "mode": "sleep",
            }

        new_cycle = {
            "key": f"sleep:{cand_ts}",
            "anchorTs": cand_ts,
            "anchorLabel": chosen_ep["_local_wake"].strftime("%m-%d %H:%M") + "醒",
            "sleepMin": int(chosen_ep.get("total_min") or 0),
            "baselineMin": baseline_min,
            "thresholdMin": dynamic_min,
            "resetCalendarDate": cand_date,
            "mode": "sleep",
        }
        try:
            _atomic_write_json(_sleep_cycle_state_path(config.data_dir), new_cycle)
        except OSError as exc:
            logger.warning("Failed persisting sleep_cycle_state.json: %s", exc)
        sync_water_state_cycle(config.data_dir, new_cycle["key"], target=WATER_TARGET_DEFAULT, tz=config.tzinfo)
        return new_cycle

    if saved:
        return {
            "key": str(saved["key"]),
            "anchorTs": int(saved["anchorTs"]),
            "anchorLabel": str(saved.get("anchorLabel") or ""),
            "sleepMin": int(saved.get("sleepMin") or 0),
            "baselineMin": baseline_min,
            "thresholdMin": dynamic_min,
            "resetCalendarDate": str(saved.get("resetCalendarDate") or ""),
            "mode": "sleep",
        }

    return {
        "key": f"date:{today_str}",
        "anchorTs": 0,
        "anchorLabel": today_str[-5:] + "自然日",
        "sleepMin": 0,
        "baselineMin": baseline_min,
        "thresholdMin": dynamic_min,
        "resetCalendarDate": today_str,
        "mode": "date",
    }


def _nutrition_service_token(config: Config | None = None) -> str:
    tok = os.getenv("NUTRITION_API_TOKEN", "").strip()
    if tok:
        return tok
    if config is not None and config.nutrition_webhook_token:
        return config.nutrition_webhook_token.strip()
    return os.getenv("HEALTH_WEBHOOK_TOKEN", "").strip()


def _get_json(url: str, timeout: float = 4.0) -> Any | None:
    return get_json(url, timeout=timeout)


def _post_json(url: str, payload: dict[str, Any], headers: dict[str, str] | None = None, timeout: float = 4.0) -> Any | None:
    status, body = post_json(url, payload, headers=headers, timeout=timeout)
    return body if 200 <= status < 300 else None


_DEFAULT_GET_JSON = _get_json


def _get_nutrition_json(url: str, *, token: str = "", timeout: float = 4.0) -> Any | None:
    if token and _get_json is _DEFAULT_GET_JSON:
        return get_json(url, token=token, timeout=timeout)
    return _get_json(url, timeout=timeout)


def _parse_iso_ts(raw: Any) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_elapsed(delta_sec: float) -> str:
    sec = max(0, int(delta_sec))
    if sec < 60:
        return "刚刚"
    mins = sec // 60
    if mins < 60:
        return f"{mins}分钟前"
    hours = mins // 60
    rem_min = mins % 60
    if hours < 24:
        if hours < 10 and rem_min >= 5:
            return f"{hours}时{rem_min}分前"
        return f"{hours}小时前"
    days = hours // 24
    rem_h = hours % 24
    if rem_h > 0:
        return f"{days}天{rem_h}小时前"
    return f"{days}天前"


def _fetch_meal_history_for_date(
    base: str,
    member_id: str,
    dt_str: str,
    *,
    headers: dict[str, str] | None = None,
    token: str = "",
) -> dict[str, Any] | None:
    """Fetch full day meal history from nutrition-tracker-mcp via /api/mcp-dispatch."""
    hdrs = dict(headers) if headers is not None else None
    if hdrs is None:
        if token:
            hdrs = {"Authorization": f"Bearer {token}", "Origin": base}
        else:
            sess = _get_json(f"{base}/api/session", timeout=3.0) or {}
            csrf = str(sess.get("csrfToken") or "")
            if not csrf:
                return None
            hdrs = {"X-Nutrition-CSRF": csrf, "Origin": base}
    resp = _post_json(
        f"{base}/api/mcp-dispatch",
        {"memberId": member_id, "tool": "get_meal_history", "args": {"date": dt_str}},
        headers=hdrs,
        timeout=4.0,
    )
    return resp if isinstance(resp, dict) else None


def _extract_latest_meal_meta(
    raw_meals: list[dict[str, Any]],
    dt_str: str,
    now_utc: datetime,
    tzinfo: Any,
) -> dict[str, Any] | None:
    """Extract timestamp & elapsed metadata of the most recent meal in `raw_meals`."""
    if not raw_meals:
        return None
    dated: list[tuple[datetime | None, dict[str, Any]]] = [(_parse_iso_ts(m.get("created_at")), m) for m in raw_meals]
    valid_dts = [t for t, _ in dated if t is not None]
    latest_dt = max(valid_dts) if valid_dts else None
    latest_slot = ""
    if latest_dt is not None:
        for t, m in reversed(dated):
            if t == latest_dt:
                latest_slot = str(m.get("slot") or "")
                break
        local_dt = latest_dt.astimezone(tzinfo)
        return {
            "date": local_dt.strftime("%m-%d"),
            "time": local_dt.strftime("%H:%M"),
            "slot": latest_slot or "进食",
            "ago": _format_elapsed((now_utc - latest_dt).total_seconds()),
            "ts": int(latest_dt.timestamp()),
        }
    latest_slot = str(raw_meals[-1].get("slot") or "")
    return {
        "date": dt_str[-5:],
        "time": "",
        "slot": latest_slot or "进食",
        "ago": "",
        "ts": 0,
    }


def _fetch_last_meal_session(
    base: str,
    member_id: str,
    snap: dict[str, Any],
    today_str: str,
    now_utc: datetime,
    tzinfo: Any,
    *,
    token: str = "",
) -> dict[str, Any] | None:
    """When today has no logged meals, fetch the most recent prior meal session via /api/mcp-dispatch."""
    hist = snap.get("history") or []
    candidate_dates: list[str] = []
    for row in reversed(hist):
        d_str = str(row.get("date") or "").strip()
        if not d_str or d_str == today_str:
            continue
        if (row.get("intake_kcal") or 0) > 0:
            candidate_dates.append(d_str)
            if len(candidate_dates) >= 3:
                break
    if not candidate_dates:
        return None

    if token:
        headers = {"Authorization": f"Bearer {token}", "Origin": base}
    else:
        sess = _get_json(f"{base}/api/session", timeout=3.0) or {}
        csrf = str(sess.get("csrfToken") or "")
        if not csrf:
            return None
        headers = {"X-Nutrition-CSRF": csrf, "Origin": base}
    for dt_str in candidate_dates:
        resp = _post_json(
            f"{base}/api/mcp-dispatch",
            {"memberId": member_id, "tool": "get_meal_history", "args": {"date": dt_str}},
            headers=headers,
            timeout=4.0,
        )
        raw_meals = (resp or {}).get("meals") or []
        if not raw_meals:
            continue

        # Identify the latest meal batch/slot on that date
        dated: list[tuple[datetime | None, dict[str, Any]]] = [(_parse_iso_ts(m.get("created_at")), m) for m in raw_meals]
        valid_dts = [t for t, _ in dated if t is not None]
        latest_dt = max(valid_dts) if valid_dts else None
        latest_slot = ""
        if latest_dt is not None:
            for t, m in reversed(dated):
                if t == latest_dt:
                    latest_slot = str(m.get("slot") or "")
                    break
            batch = [
                m
                for t, m in dated
                if (t is not None and abs((latest_dt - t).total_seconds()) <= 1800)
                or (latest_slot and str(m.get("slot") or "") == latest_slot)
            ]
        else:
            latest_slot = str(raw_meals[-1].get("slot") or "")
            batch = [m for m in raw_meals if not latest_slot or str(m.get("slot") or "") == latest_slot]

        if not batch:
            batch = raw_meals
        batch = sorted(batch, key=lambda x: _meal_kcal(x) or 0, reverse=True)

        if latest_dt is not None:
            local_dt = latest_dt.astimezone(tzinfo)
            date_short = local_dt.strftime("%m-%d")
            time_str = local_dt.strftime("%H:%M")
            ago_str = _format_elapsed((now_utc - latest_dt).total_seconds())
            ts_sec = int(latest_dt.timestamp())
        else:
            date_short = dt_str[-5:]
            time_str = ""
            ago_str = date_short
            ts_sec = 0

        return {
            "date": date_short,
            "time": time_str,
            "slot": latest_slot or "进食",
            "ago": ago_str,
            "ts": ts_sec,
            "meals": batch,
        }
    return None


def _nutrition_base_url(config: Config) -> str:
    url = config.nutrition_webhook_url.rstrip("/")
    if url.endswith("/api/health-webhook"):
        return url[: -len("/api/health-webhook")]
    return url


def _short_name(name: str, limit: int = 12) -> str:
    s = (name or "").strip()
    for sep in ("（", "("):
        if sep in s:
            s = s.split(sep, 1)[0].strip()
    return s[:limit]


def _meal_kcal(m: dict[str, Any]) -> int | None:
    """Resolve meal calories from explicit kcal or Atwater macros (4P + 4C + 9F)."""
    raw_kcal = m.get("kcal")
    if raw_kcal is not None:
        try:
            val = float(raw_kcal)
            if val > 0:
                return int(round(val))
        except (TypeError, ValueError):
            pass
    p, c, f = m.get("p"), m.get("c"), m.get("f")
    if any(v is not None for v in (p, c, f)):
        try:
            est = float(p or 0.0) * 4.0 + float(c or 0.0) * 4.0 + float(f or 0.0) * 9.0
            if est > 0:
                return int(round(est))
        except (TypeError, ValueError):
            pass
    return None


def kcal_to_exercise(kcal: int | float | None, weight_kg: float | None = None) -> dict[str, int]:
    """Convert kcal into intuitive exercise minutes using MET * weight_kg / 60.

    - runMin:  jogging ~8 km/h (MET 8.3)
    - ballMin: recreational football/soccer (MET 7.0)
    - walkMin: brisk walking ~5.5 km/h (MET 3.8)
    """
    if kcal is None:
        return {"runMin": 0, "ballMin": 0, "walkMin": 0}
    try:
        k = float(kcal)
    except (TypeError, ValueError):
        return {"runMin": 0, "ballMin": 0, "walkMin": 0}
    if k <= 0:
        return {"runMin": 0, "ballMin": 0, "walkMin": 0}
    try:
        w = float(weight_kg) if weight_kg else 70.0
    except (TypeError, ValueError):
        w = 70.0
    w = max(40.0, min(150.0, w))
    return {
        "runMin": max(1, int(round(k / (8.3 * w / 60.0)))),
        "ballMin": max(1, int(round(k / (7.0 * w / 60.0)))),
        "walkMin": max(1, int(round(k / (3.8 * w / 60.0)))),
    }


def build_band_summary(
    store: HealthRawStore,
    config: Config,
    *,
    nutrition_base_url: str | None = None,
) -> dict[str, Any]:
    """Assemble compact 4-tab payload: diet, recipes, supplements, sleep."""
    base = (nutrition_base_url or _nutrition_base_url(config)).rstrip("/")
    svc_tok = _nutrition_service_token(config)
    snap_raw = _get_nutrition_json(f"{base}/api/snapshot", token=svc_tok)
    hh_raw = _get_nutrition_json(f"{base}/api/household", token=svc_tok)
    kitchen_raw = _get_nutrition_json(f"{base}/api/household?view=kitchen", token=svc_tok)
    meds_raw = _get_nutrition_json(f"{base}/api/household?view=meds", token=svc_tok)
    nutrition_online = snap_raw is not None or hh_raw is not None
    snap = snap_raw or {}
    hh = hh_raw or {}
    kitchen = kitchen_raw or {}
    meds = meds_raw or {}

    owner_member: dict[str, Any] = {}
    for m in hh.get("members") or []:
        if m.get("memberId") == config.nutrition_member_id:
            owner_member = m
            break

    now_utc = datetime.now(timezone.utc)
    now_local = now_utc.astimezone(config.tzinfo)
    today_str = snap.get("date") or now_local.strftime("%Y-%m-%d")
    latest_hh = owner_member.get("latest") or {}
    profile = snap.get("profile") or {}
    weight_kg = latest_hh.get("weightTrendKg") or profile.get("ewma_weight_kg") or profile.get("weight_kg") or 70.0

    # Resolve sleep-linked biological day cycle first so diet, supplements, and water all stay in sync
    cycle = resolve_sleep_cycle(store, config, today_str=today_str, now_utc=now_utc)
    cycle_anchor_ts = int(cycle.get("anchorTs") or 0)
    water = sync_water_state_cycle(config.data_dir, cycle["key"], target=WATER_TARGET_DEFAULT, tz=config.tzinfo)

    # 1. Diet (饮食 — aligned to active biological day across midnight before main sleep!)
    today_row = snap.get("today") or {}
    nut = owner_member.get("nutrition") or {}
    rem = dict(nut.get("remaining") or {})
    tgt = dict(nut.get("targets") or {})
    diet_date = today_str
    meals_raw = list(snap.get("meals") or [])
    meals_scope = "today"
    last_meal_info: dict[str, Any] | None = None
    bio_intake_kcal: int | None = None

    if not meals_raw and nutrition_online and (today_row.get("intake_kcal") or 0) <= 0:
        # Cross-midnight biological-day carryover: if the user hasn't woken from a main sleep on
        # `today_str` yet (e.g. awake at 03:50–05:00 logging late-night dinner/snack onto yesterday),
        # keep showing yesterday's full active diet day instead of resetting to 0 kcal!
        prev_date = (now_local.date() - timedelta(days=1)).strftime("%Y-%m-%d")
        cycle_reset = str(cycle.get("resetCalendarDate") or "")
        hist_by_date = {str(r.get("date") or ""): r for r in (snap.get("history") or []) if isinstance(r, dict)}
        prev_hist = hist_by_date.get(prev_date) or {}
        still_in_prev_bio_day = (
            cycle.get("mode") == "sleep"
            and bool(cycle_reset)
            and cycle_reset < today_str
            and (prev_hist.get("intake_kcal") or 0) > 0
        )
        if still_in_prev_bio_day:
            prev_resp = _fetch_meal_history_for_date(base, config.nutrition_member_id, prev_date, token=svc_tok)
            prev_meals = (prev_resp or {}).get("meals") or []
            if prev_meals:
                diet_date = prev_date
                meals_raw = list(prev_meals)
                meals_scope = "today"
                if prev_hist:
                    today_row = prev_hist
                ik = prev_resp.get("intakeKcal") if prev_resp else None
                if ik is None:
                    ik = prev_hist.get("intake_kcal")
                if ik is not None:
                    bio_intake_kcal = int(round(float(ik)))
                p_used = float((prev_resp or {}).get("proteinG") or prev_hist.get("p_g") or 0.0)
                c_used = float((prev_resp or {}).get("carbG") or prev_hist.get("c_g") or 0.0)
                f_used = float((prev_resp or {}).get("fatG") or prev_hist.get("f_g") or 0.0)
                if tgt.get("kcal") is not None and bio_intake_kcal is not None:
                    rem["kcal"] = int(round(float(tgt["kcal"]) - bio_intake_kcal))
                if tgt.get("p") is not None:
                    rem["p"] = int(round(float(tgt["p"]) - p_used))
                if tgt.get("c") is not None:
                    rem["c"] = int(round(float(tgt["c"]) - c_used))
                if tgt.get("f") is not None:
                    rem["f"] = int(round(float(tgt["f"]) - f_used))

    if not meals_raw and nutrition_online:
        last_meal_info = _fetch_last_meal_session(
            base, config.nutrition_member_id, snap, today_str, now_utc, config.tzinfo, token=svc_tok
        )
        if last_meal_info and last_meal_info.get("meals"):
            meals_scope = "last"
            meals_raw = list(last_meal_info["meals"])

    if meals_raw and meals_scope == "today":
        # Always expose latest-meal timestamp/elapsed even when today has logged meals,
        # and sort newest-first so the latest entry sits at the top of the 212x520 screen.
        last_meal_info = _extract_latest_meal_meta(meals_raw, diet_date, now_utc, config.tzinfo)
        if any(_parse_iso_ts(m.get("created_at")) is not None for m in meals_raw):
            meals_raw = sorted(
                meals_raw,
                key=lambda m: (_parse_iso_ts(m.get("created_at")) or datetime.min.replace(tzinfo=timezone.utc)),
                reverse=True,
            )

    meals_compact: list[dict[str, Any]] = []
    for m in meals_raw[:12]:
        mkcal = _meal_kcal(m)
        ex = kcal_to_exercise(mkcal, weight_kg)
        raw_g = m.get("weight_g")
        g_val: int | None = None
        if raw_g is not None:
            try:
                g_val = int(round(float(raw_g)))
            except (TypeError, ValueError):
                g_val = None
        meals_compact.append(
            {
                "slot": str(m.get("slot") or ""),
                "name": _short_name(str(m.get("name") or ""), 12),
                "g": g_val,
                "kcal": mkcal,
                "runMin": ex["runMin"],
                "ballMin": ex["ballMin"],
                "walkMin": ex["walkMin"],
            }
        )
    intake_kcal = (
        bio_intake_kcal
        if bio_intake_kcal is not None
        else (int(round(today_row["intake_kcal"])) if today_row.get("intake_kcal") is not None else None)
    )
    if meals_scope == "today" and (intake_kcal is None or intake_kcal == 0) and meals_compact:
        summed = sum(int(x["kcal"] or 0) for x in meals_compact)
        if summed > 0:
            intake_kcal = summed
    tot_ex = kcal_to_exercise(intake_kcal, weight_kg)

    last_meal_kcal = 0
    last_ex = {"runMin": 0, "ballMin": 0, "walkMin": 0}
    if meals_scope == "last" and meals_compact:
        last_meal_kcal = sum(int(x["kcal"] or 0) for x in meals_compact)
        last_ex = kcal_to_exercise(last_meal_kcal, weight_kg)

    carb_map = {"low": "低碳", "medium": "中碳", "high": "高碳"}
    diet = {
        "date": diet_date,
        "carb": carb_map.get(str(today_row.get("carb_level") or nut.get("carbLevel") or ""), "常规"),
        "train": bool(today_row.get("is_training_day") or nut.get("training")),
        "intakeKcal": intake_kcal,
        "intakeRunMin": tot_ex["runMin"],
        "intakeBallMin": tot_ex["ballMin"],
        "intakeWalkMin": tot_ex["walkMin"],
        "remKcal": rem.get("kcal"),
        "targetKcal": tgt.get("kcal"),
        "remP": rem.get("p"),
        "remC": rem.get("c"),
        "remF": rem.get("f"),
        "targetP": tgt.get("p"),
        "targetC": tgt.get("c"),
        "targetF": tgt.get("f"),
        "mealsScope": meals_scope,
        "lastMealDate": (last_meal_info or {}).get("date") or "",
        "lastMealTime": (last_meal_info or {}).get("time") or "",
        "lastMealSlot": (last_meal_info or {}).get("slot") or "",
        "lastMealAgo": (last_meal_info or {}).get("ago") or "",
        "lastMealTs": int((last_meal_info or {}).get("ts") or 0),
        "lastMealKcal": last_meal_kcal,
        "lastMealRunMin": last_ex["runMin"],
        "lastMealBallMin": last_ex["ballMin"],
        "lastMealWalkMin": last_ex["walkMin"],
        "meals": meals_compact,
    }

    # 2. Recipes (菜谱)
    open_menus = kitchen.get("openMenus") or []
    cookbook = kitchen.get("cookbook") or []
    recent_dishes = kitchen.get("recentDishes") or []
    recipes = {
        "menus": [
            {
                "id": m.get("menuId") or m.get("id") or "",
                "title": _short_name(str(m.get("title") or m.get("name") or "待做菜单"), 14),
                "dishes": [_short_name(str(d.get("name") if isinstance(d, dict) else d), 12) for d in (m.get("dishes") or [])[:4]],
            }
            for m in open_menus[:3]
        ],
        "cookbook": [
            {
                "id": r.get("recipeId") or "",
                "name": _short_name(str(r.get("name") or ""), 12),
                "kind": r.get("kind") or "",
            }
            for r in cookbook[:8]
        ],
        "recent": [
            {
                "name": _short_name(str(d.get("name") or ""), 12),
                "date": str(d.get("date") or "")[-5:],
            }
            for d in recent_dishes[:4]
        ],
    }

    # 3. Supplements & Meds (补剂 — anchored to latest long-sleep wakeup cycle!)
    def _norm_key(text: str) -> str:
        s = _short_name(text, 32).lower()
        return "".join(ch for ch in s if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")

    recent_by_med = {
        str(r.get("medication") or ""): r
        for r in (meds.get("recent") or [])
        if r.get("memberId") == config.nutrition_member_id
    }
    recent_by_norm = {
        _norm_key(str(r.get("medication") or "")): r
        for r in (meds.get("recent") or [])
        if r.get("memberId") == config.nutrition_member_id and _norm_key(str(r.get("medication") or ""))
    }
    cabinet_by_id = {
        str(c.get("id") or ""): c
        for c in (meds.get("cabinet") or [])
        if c.get("id")
    }

    def _recent_taken_in_cycle(rec_row: dict[str, Any] | None) -> bool | None:
        if not rec_row:
            return None
        last_dt = _parse_iso_ts(rec_row.get("lastTakenAt"))
        if cycle_anchor_ts > 0:
            if last_dt is not None:
                return int(last_dt.timestamp()) >= cycle_anchor_ts
            return False
        return int(rec_row.get("dosesLast24h") or 0) > 0

    supps_out: list[dict[str, Any]] = []
    seen_med_ids: set[str] = set()
    seen_keys: set[str] = set()
    for s in snap.get("supplements") or []:
        if s.get("muted"):
            continue
        med_id = str(s.get("medicationId") or "").strip()
        if med_id:
            seen_med_ids.add(med_id)
        name_raw = str(s.get("name") or "")
        nk = _norm_key(name_raw)
        seen_keys.add(nk)
        alias_keys = [nk]
        for al in s.get("aliases") or []:
            ak = _norm_key(str(al))
            if ak:
                seen_keys.add(ak)
                alias_keys.append(ak)

        rec_row: dict[str, Any] | None = None
        if med_id and med_id in cabinet_by_id:
            cab_name = str(cabinet_by_id[med_id].get("name") or "")
            rec_row = recent_by_med.get(cab_name)
        if rec_row is None:
            for ak in alias_keys:
                if ak in recent_by_norm:
                    rec_row = recent_by_norm[ak]
                    break

        cycle_taken = _recent_taken_in_cycle(rec_row)
        if cycle_taken is not None:
            taken = cycle_taken
        elif cycle_anchor_ts > 0 and med_id:
            # Linked to household meds cabinet, no recent intake after long sleep wakeup -> not taken yet
            taken = False
        else:
            taken = bool(s.get("taken"))

        supps_out.append(
            {
                "id": str(s.get("id") or ""),
                "name": _short_name(name_raw, 10),
                "fullName": name_raw,
                "dose": str(s.get("dose") or ""),
                "timing": _short_name(str(s.get("timing") or ""), 8),
                "taken": taken,
                "kind": "supp",
            }
        )

    for c in meds.get("cabinet") or []:
        if not c.get("active", True):
            continue
        for_members = c.get("forMembers") or []
        if for_members and config.nutrition_member_id not in for_members:
            continue
        cid = str(c.get("id") or "").strip()
        full_name = str(c.get("name") or "")
        # Skip cabinet entries already represented by a linked/matching supplement
        if cid and cid in seen_med_ids:
            continue
        cand_keys = {_norm_key(full_name)} | {_norm_key(str(al)) for al in (c.get("aliases") or [])}
        cand_keys.discard("")
        if cand_keys & seen_keys:
            continue
        seen_keys.update(cand_keys)
        rec_info = recent_by_med.get(full_name)
        cycle_taken = _recent_taken_in_cycle(rec_info)
        taken_today = bool(cycle_taken) if cycle_taken is not None else False
        supps_out.append(
            {
                "id": cid,
                "name": _short_name(full_name, 10),
                "fullName": full_name,
                "dose": "1份",
                "timing": "每日",
                "taken": taken_today,
                "kind": "med",
            }
        )

    # 4. Sleep & Vitals (睡眠: 主睡眠 + 距上次睡眠时长 + 主睡眠后/间零星小睡明细)
    dates = store.list_all_dates(device_id=config.device_id)
    latest_raw = (
        aggregate_day(store, dates[-1], device_id=config.device_id, tz=config.tzinfo)
        if dates
        else None
    )
    # Distinct sleep segments (merge only brief <=15m awakenings so distinct naps/re-sleeps stay visible)
    distinct_eps = store.list_merged_sleep_episodes(
        device_id=config.device_id, limit_rows=80, merge_gap_min=15
    )
    distinct_eps = [e for e in distinct_eps if int(e.get("total_min") or 0) >= 15]

    # Identify main sleeps (matching sleep-cycle adaptive threshold or >=180m) so we can show:
    # (a) lastSleepEndTs / lastSleepAgo from the chronologically LATEST sleep (main OR nap), and
    # (b) extraSleeps occurring AFTER the latest main sleep (or BETWEEN previous & latest main sleep).
    dyn_min = max(LONG_SLEEP_MIN_MINUTES, int(cycle.get("thresholdMin") or cycle.get("dynamicMin") or 180))
    main_candidates: list[dict[str, Any]] = []
    seen_main_days: set[str] = set()
    for e in distinct_eps:
        wk_dt = datetime.fromtimestamp(int(e["wakeup_ts_ms"]) / 1000.0, tz=config.tzinfo)
        ld = wk_dt.strftime("%Y-%m-%d")
        tm = int(e.get("total_min") or 0)
        has_stage = (int(e.get("deep_min") or 0) + int(e.get("rem_min") or 0)) > 0
        if tm >= dyn_min and (ld not in seen_main_days or (has_stage and tm >= 240)):
            if ld not in seen_main_days:
                seen_main_days.add(ld)
                main_candidates.append(e)
    if not main_candidates and distinct_eps:
        # Fallback: longest recent sleep in last 48h
        cutoff_ms = int((now_local.timestamp() - 48 * 3600) * 1000)
        rec = [e for e in distinct_eps if int(e["wakeup_ts_ms"]) >= cutoff_ms] or distinct_eps[-3:]
        main_candidates = [max(rec, key=lambda e: int(e.get("total_min") or 0))]

    main_ep = main_candidates[-1] if main_candidates else None
    prev_main_ep = main_candidates[-2] if len(main_candidates) >= 2 else None
    latest_ep = distinct_eps[-1] if distinct_eps else None

    extra_scope = "since_main"
    extra_raw: list[dict[str, Any]] = []
    if main_ep is not None:
        after_main = [e for e in distinct_eps if int(e["start_ts_ms"]) > int(main_ep["wakeup_ts_ms"])]
        if after_main:
            extra_scope = "since_main"
            extra_raw = after_main
        elif prev_main_ep is not None:
            between = [
                e
                for e in distinct_eps
                if int(e["start_ts_ms"]) > int(prev_main_ep["wakeup_ts_ms"])
                and int(e["wakeup_ts_ms"]) < int(main_ep["start_ts_ms"])
            ]
            if between:
                extra_scope = "between_mains"
                extra_raw = between

    extra_sleeps: list[dict[str, Any]] = []
    for e in extra_raw[-5:]:
        st_dt = datetime.fromtimestamp(int(e["start_ts_ms"]) / 1000.0, tz=config.tzinfo)
        wk_dt = datetime.fromtimestamp(int(e["wakeup_ts_ms"]) / 1000.0, tz=config.tzinfo)
        extra_sleeps.append(
            {
                "s": st_dt.strftime("%H:%M"),
                "e": wk_dt.strftime("%H:%M"),
                "m": int(e.get("total_min") or 0),
                "d": st_dt.strftime("%m-%d"),
            }
        )

    last_sleep_end_ts = 0
    last_sleep_ago = ""
    if latest_ep is not None:
        wk_sec = int(int(latest_ep["wakeup_ts_ms"]) // 1000)
        last_sleep_end_ts = wk_sec
        delta_s = max(0, int(now_local.timestamp()) - wk_sec)
        if delta_s < 3600:
            last_sleep_ago = f"{max(1, delta_s // 60)}分钟前"
        elif delta_s < 48 * 3600:
            hrs10 = round(delta_s / 360.0) / 10.0
            last_sleep_ago = f"{hrs10:.1f}小时前" if hrs10 < 10 and (hrs10 % 1) != 0 else f"{int(round(hrs10))}小时前"
        else:
            last_sleep_ago = f"{delta_s // 86400}天前"

    # If latest calendar date has no sleep yet (e.g. awake past midnight), anchor sleep stats to latest main_ep!
    sleep_raw = latest_raw
    if (not sleep_raw or sleep_raw.sleep_hours is None) and main_ep is not None:
        m_date = str(main_ep.get("wake_date") or "") or datetime.fromtimestamp(
            int(main_ep["wakeup_ts_ms"]) / 1000.0, tz=config.tzinfo
        ).strftime("%Y-%m-%d")
        if m_date:
            sleep_raw = aggregate_day(store, m_date, device_id=config.device_id, tz=config.tzinfo)

    latest_hh = owner_member.get("latest") or {}
    main_hours = round(int(main_ep["total_min"]) / 60.0, 1) if main_ep is not None else None
    main_deep_pct = (
        round(int(main_ep["deep_min"]) * 100.0 / int(main_ep["total_min"]), 1)
        if (main_ep is not None and int(main_ep.get("total_min") or 0) > 0 and int(main_ep.get("deep_min") or 0) > 0)
        else None
    )
    sleep_hours = (
        main_hours
        if main_hours is not None
        else (
            sleep_raw.sleep_hours
            if (sleep_raw and sleep_raw.sleep_hours is not None)
            else latest_hh.get("sleepHours")
        )
    )
    deep_pct = (
        main_deep_pct
        if main_deep_pct is not None
        else (
            sleep_raw.deep_sleep_pct
            if (sleep_raw and sleep_raw.deep_sleep_pct is not None)
            else latest_hh.get("deepSleepPct")
        )
    )
    rhr_bpm = (
        latest_raw.rhr_bpm
        if (latest_raw and latest_raw.rhr_bpm is not None)
        else (
            sleep_raw.rhr_bpm
            if (sleep_raw and sleep_raw.rhr_bpm is not None)
            else latest_hh.get("restingHeartRate")
        )
    )
    sleep_date = (
        str(main_ep.get("wake_date") or "")
        if (main_ep is not None and main_ep.get("wake_date"))
        else (
            sleep_raw.day_date
            if (sleep_raw and sleep_raw.sleep_hours is not None)
            else latest_hh.get("sleepDate")
        )
    )
    main_start = (
        datetime.fromtimestamp(int(main_ep["start_ts_ms"]) / 1000.0, tz=config.tzinfo).strftime("%H:%M")
        if main_ep is not None
        else None
    )
    main_wake = (
        datetime.fromtimestamp(int(main_ep["wakeup_ts_ms"]) / 1000.0, tz=config.tzinfo).strftime("%H:%M")
        if main_ep is not None
        else None
    )
    eps = sleep_raw.sleep_episodes if (sleep_raw and sleep_raw.sleep_episodes) else []
    main_eps_agg = [e for e in eps if e.get("kind") == "main"]
    ep = max(main_eps_agg or eps, key=lambda e: int(e.get("totalMin") or 0)) if eps else {}
    stress_info = store.get_latest_stress(config.device_id)
    sleep = {
        "date": sleep_date,
        "hours": sleep_hours,
        "deepPct": deep_pct,
        "lightH": round(int(main_ep["light_min"]) / 60.0, 1) if (main_ep and int(main_ep.get("light_min") or 0) > 0) else (sleep_raw.light_hours if sleep_raw else None),
        "remH": round(int(main_ep["rem_min"]) / 60.0, 1) if (main_ep and int(main_ep.get("rem_min") or 0) > 0) else (sleep_raw.rem_hours if sleep_raw else None),
        "rhr": rhr_bpm,
        "spo2": latest_raw.spo2_avg if (latest_raw and latest_raw.spo2_avg is not None) else (sleep_raw.spo2_avg if sleep_raw else None),
        "stress": stress_info.get("value"),
        "stressAvg": stress_info.get("avg"),
        "stressLevel": stress_info.get("level") or "none",
        "stressHint": stress_info.get("watchHint") or "",
        "start": main_start or (str(ep.get("startAt") or "")[11:16] or None),
        "wake": main_wake or (str(ep.get("wakeupAt") or "")[11:16] or None),
        "lastSleepEndTs": last_sleep_end_ts,
        "lastSleepAgo": last_sleep_ago,
        "extraSleepsScope": extra_scope,
        "extraSleeps": extra_sleeps,
        "weightKg": latest_hh.get("weightTrendKg") or (snap.get("profile") or {}).get("ewma_weight_kg"),
    }

    return {
        "ok": True,
        "nutritionOnline": nutrition_online,
        "updatedAt": now_local.strftime("%H:%M"),
        "memberId": config.nutrition_member_id,
        "cycle": cycle,
        "water": water,
        "diet": diet,
        "recipes": recipes,
        "supplements": supps_out[:10],
        "sleep": sleep,
    }


def compact_summary_for_rpk(summary: dict[str, Any], *, max_bytes: int = 1750) -> dict[str, Any]:
    """Shrink health summary strictly below Band 11's 2 KB `@system.interconnect` RPK limit.

    Strips redundant fields that the QuickApp/watchface computes locally (per-meal and total
    exercise minutes from kcal + weightKg, recipe UUIDs, verbose cycle stats) and enforces a
    hard UTF-8 byte ceiling so Mi Band 11 never silently drops `get_summary` replies.
    """
    out: dict[str, Any] = {
        "ok": bool(summary.get("ok", True)),
        "updatedAt": str(summary.get("updatedAt") or "--:--"),
    }
    if "autoClose" in summary:
        out["autoClose"] = bool(summary["autoClose"])
    if summary.get("actionResult"):
        out["actionResult"] = str(summary["actionResult"])

    cyc = summary.get("cycle")
    if isinstance(cyc, dict):
        out["cycle"] = {
            "key": str(cyc.get("key") or ""),
            "anchorLabel": str(cyc.get("anchorLabel") or ""),
        }

    wat = summary.get("water")
    if isinstance(wat, dict):
        out["water"] = {
            "count": int(wat.get("count") or 0),
            "target": int(wat.get("target") or WATER_TARGET_DEFAULT),
            "remaining": int(wat.get("remaining") if wat.get("remaining") is not None else WATER_TARGET_DEFAULT),
        }

    d = summary.get("diet")
    if isinstance(d, dict):
        meals_slim = []
        for m in (d.get("meals") or [])[:8]:
            if not isinstance(m, dict):
                continue
            item: dict[str, Any] = {
                "slot": str(m.get("slot") or ""),
                "name": str(m.get("name") or "")[:12],
                "kcal": m.get("kcal"),
            }
            if m.get("g") is not None:
                item["g"] = m["g"]
            meals_slim.append(item)
        diet_slim: dict[str, Any] = {
            "date": str(d.get("date") or ""),
            "carb": str(d.get("carb") or "常规"),
            "intakeKcal": d.get("intakeKcal"),
            "remKcal": d.get("remKcal"),
            "targetKcal": d.get("targetKcal"),
            "remP": d.get("remP"),
            "remC": d.get("remC"),
            "remF": d.get("remF"),
            "targetP": d.get("targetP"),
            "targetC": d.get("targetC"),
            "targetF": d.get("targetF"),
            "mealsScope": str(d.get("mealsScope") or "today"),
            "lastMealDate": str(d.get("lastMealDate") or ""),
            "lastMealSlot": str(d.get("lastMealSlot") or ""),
            "lastMealAgo": str(d.get("lastMealAgo") or ""),
            "lastMealTs": int(d.get("lastMealTs") or 0),
            "meals": meals_slim,
        }
        if d.get("lastMealKcal"):
            diet_slim["lastMealKcal"] = int(d["lastMealKcal"])
        out["diet"] = diet_slim

    rec = summary.get("recipes")
    if isinstance(rec, dict):
        out["recipes"] = {
            "menus": [
                {"title": str(m.get("title") or "")[:12], "dishes": [str(x)[:10] for x in (m.get("dishes") or [])[:3]]}
                for m in (rec.get("menus") or [])[:2]
                if isinstance(m, dict)
            ],
            "cookbook": [
                {"name": str(r.get("name") or "")[:12]}
                for r in (rec.get("cookbook") or [])[:6]
                if isinstance(r, dict) and r.get("name")
            ],
            "recent": [
                {"name": str(r.get("name") or "")[:10], "date": str(r.get("date") or "")[-5:]}
                for r in (rec.get("recent") or [])[:3]
                if isinstance(r, dict) and r.get("name")
            ],
        }

    supps_slim = []
    for s in (summary.get("supplements") or [])[:10]:
        if not isinstance(s, dict):
            continue
        nm = str(s.get("name") or "")[:10]
        it: dict[str, Any] = {
            "name": nm,
            "dose": str(s.get("dose") or "")[:10],
            "taken": bool(s.get("taken")),
        }
        fn = str(s.get("fullName") or "")
        if fn and fn != nm:
            it["fullName"] = fn[:18]
        supps_slim.append(it)
    out["supplements"] = supps_slim

    sl = summary.get("sleep")
    if isinstance(sl, dict):
        sl_out = {
            k: sl.get(k)
            for k in (
                "date",
                "hours",
                "deepPct",
                "lightH",
                "remH",
                "rhr",
                "spo2",
                "stress",
                "stressLevel",
                "stressHint",
                "start",
                "wake",
                "lastSleepEndTs",
                "lastSleepAgo",
                "extraSleepsScope",
                "weightKg",
            )
            if sl.get(k) is not None and sl.get(k) != ""
        }
        es_list = [
            {
                "s": str(e.get("s") or "")[:5],
                "e": str(e.get("e") or "")[:5],
                "m": int(e.get("m") or 0),
                "d": str(e.get("d") or "")[:5],
            }
            for e in (sl.get("extraSleeps") or [])[:5]
            if isinstance(e, dict) and e.get("s") and e.get("e")
        ]
        if es_list:
            sl_out["extraSleeps"] = es_list
        out["sleep"] = sl_out

    def _wire_len(obj: dict[str, Any]) -> int:
        return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    # Progressive fallback trimming if ever above max_bytes
    if _wire_len(out) > max_bytes and isinstance(out.get("recipes"), dict):
        out["recipes"]["recent"] = []
    if _wire_len(out) > max_bytes and isinstance(out.get("recipes"), dict):
        out["recipes"]["menus"] = []
    if _wire_len(out) > max_bytes and isinstance(out.get("recipes"), dict):
        out["recipes"]["cookbook"] = out["recipes"]["cookbook"][:4]
    if _wire_len(out) > max_bytes and isinstance(out.get("sleep"), dict) and out["sleep"].get("extraSleeps"):
        out["sleep"]["extraSleeps"] = out["sleep"]["extraSleeps"][:3]
    if _wire_len(out) > max_bytes and isinstance(out.get("diet"), dict):
        while len(out["diet"].get("meals") or []) > 4 and _wire_len(out) > max_bytes:
            out["diet"]["meals"].pop()
    return out


def fetch_health_connect_nutrition_bundle(
    config: Config,
    *,
    days: int = 7,
    nutrition_base_url: str | None = None,
) -> dict[str, Any]:
    """Fetch 7-day nutrition meals (with stable mealId, macros, timestamps) and body profile for Health Connect."""
    base = (nutrition_base_url or _nutrition_base_url(config)).rstrip("/")
    if not base:
        return {"meals": [], "bodyProfile": None}

    svc_tok = _nutrition_service_token(config)
    snap = _get_nutrition_json(f"{base}/api/snapshot", timeout=4.0, token=svc_tok) or {}
    hh = _get_nutrition_json(f"{base}/api/household", timeout=4.0, token=svc_tok) or {}
    if not snap and not hh:
        return {"meals": [], "bodyProfile": None}

    owner_member: dict[str, Any] = {}
    for m in hh.get("members") or []:
        if m.get("memberId") == config.nutrition_member_id:
            owner_member = m
            break
    latest_hh = owner_member.get("latest") or {}
    profile = snap.get("profile") or {}
    today_row = snap.get("today") or {}
    today_str = str(snap.get("date") or datetime.now(config.tzinfo).strftime("%Y-%m-%d"))

    # 1. Body Profile (Height, BMR, Weight, plus optional BP/Temp/Glucose)
    def _num(v: Any) -> float | None:
        if v is None:
            return None
        try:
            f = float(v)
            return f if f > 0 else None
        except (TypeError, ValueError):
            return None

    scale_w = _num(today_row.get("scale_weight_kg")) or _num(latest_hh.get("weightKg"))
    ewma_w = _num(latest_hh.get("weightTrendKg")) or _num(profile.get("ewma_weight_kg")) or _num(profile.get("weight_kg"))
    w_measured_dt = _parse_iso_ts(today_row.get("weight_measured_at"))
    prof_upd_dt = _parse_iso_ts(profile.get("updated_at"))
    body_profile = {
        "heightCm": _num(profile.get("height_cm")),
        "bmr": int(round(float(profile["bmr"]))) if _num(profile.get("bmr")) is not None else None,
        "weightKg": round(scale_w if scale_w is not None else ewma_w, 2) if (scale_w or ewma_w) else None,
        "weightIsActual": scale_w is not None,
        "ewmaWeightKg": round(ewma_w, 2) if ewma_w is not None else None,
        "weightDate": str(latest_hh.get("weightDate") or (today_str if scale_w is not None else "")),
        "weightMeasuredAtMs": int(w_measured_dt.timestamp() * 1000) if w_measured_dt is not None else (
            int(prof_upd_dt.timestamp() * 1000) if prof_upd_dt is not None else 0
        ),
        "profileUpdatedAtMs": int(prof_upd_dt.timestamp() * 1000) if prof_upd_dt is not None else 0,
        "bloodPressure": latest_hh.get("bloodPressure"),
        "temperatureC": _num(latest_hh.get("temperatureC")),
        "glucoseMgDl": _num(latest_hh.get("glucoseMgDl")),
    }

    # 2. Recent Meals (today + up to `days - 1` active prior days)
    raw_meals_by_id: dict[str, dict[str, Any]] = {}

    def _add_raw_meals(items: list[dict[str, Any]], fallback_date: str) -> None:
        for idx, m in enumerate(items):
            if not isinstance(m, dict):
                continue
            mkcal = _meal_kcal(m)
            if not mkcal or mkcal <= 0:
                continue
            mid = str(m.get("id") or "").strip()
            d_str = str(m.get("date") or fallback_date or today_str)
            cdt = _parse_iso_ts(m.get("created_at"))
            c_ms = int(cdt.timestamp() * 1000) if cdt is not None else 0
            if not mid:
                h = hashlib.sha256(f"{d_str}:{m.get('slot')}:{m.get('name')}:{c_ms}:{idx}".encode()).hexdigest()[:12]
                mid = f"anon_{h}"
            rev = int(m.get("revision") or 0)
            raw_meals_by_id[mid] = {
                "recordId": f"miband11:meal:{mid}",
                "mealId": mid,
                "date": d_str,
                "slot": str(m.get("slot") or ""),
                "name": str(m.get("name") or "")[:64],
                "kcal": mkcal,
                "proteinG": round(float(m["p"]), 1) if m.get("p") is not None else None,
                "carbsG": round(float(m["c"]), 1) if m.get("c") is not None else None,
                "fatG": round(float(m["f"]), 1) if m.get("f") is not None else None,
                "weightG": int(round(float(m["weight_g"]))) if _num(m.get("weight_g")) is not None else None,
                "createdAtMs": c_ms,
                "revision": rev,
            }

    _add_raw_meals(list(snap.get("meals") or []), today_str)

    # Fetch recent historical days that have logged calories
    hist = snap.get("history") or []
    prior_dates: list[str] = []
    for row in reversed(hist):
        if not isinstance(row, dict):
            continue
        d_str = str(row.get("date") or "").strip()
        if not d_str or d_str == today_str:
            continue
        if (row.get("intake_kcal") or 0) > 0:
            prior_dates.append(d_str)
            if len(prior_dates) >= max(0, days - 1):
                break
    if prior_dates:
        hdrs: dict[str, str] | None = None
        if svc_tok:
            hdrs = {"Authorization": f"Bearer {svc_tok}", "Origin": base}
        else:
            sess = _get_json(f"{base}/api/session", timeout=3.0) or {}
            csrf = str(sess.get("csrfToken") or "")
            if csrf:
                hdrs = {"X-Nutrition-CSRF": csrf, "Origin": base}
        if hdrs:
            for d_str in prior_dates:
                resp = _fetch_meal_history_for_date(
                    base, config.nutrition_member_id, d_str, headers=hdrs, token=svc_tok
                )
                if resp and resp.get("meals"):
                    _add_raw_meals(list(resp["meals"]), d_str)

    meals_out = sorted(raw_meals_by_id.values(), key=lambda x: (x["date"], x["createdAtMs"], x["mealId"]))
    return {"meals": meals_out, "bodyProfile": body_profile}


def forward_band_dose_action(
    config: Config,
    *,
    medication: str,
    amount: str = "1份",
    note: str = "小米手环快捷打卡",
    nutrition_base_url: str | None = None,
    event_id: str | int | None = None,
    taken_at_ms: int | None = None,
    dedup_window_sec: int = 300,
) -> tuple[int, Any]:
    """Forward a one-tap supplement/medication check-in from the band to /api/dose-webhook."""
    base = (nutrition_base_url or _nutrition_base_url(config)).rstrip("/")
    valid_taken_ms: int | None = None
    if taken_at_ms is not None and not isinstance(taken_at_ms, bool):
        try:
            cand_ms = int(taken_at_ms)
            # Accept realistic Unix epoch ms between 2020-01-01 and 2100-01-01
            if 1_577_836_800_000 <= cand_ms <= 4_102_444_800_000:
                valid_taken_ms = cand_ms
        except (TypeError, ValueError):
            pass
    if valid_taken_ms is not None:
        taken_dt = datetime.fromtimestamp(valid_taken_ms / 1000.0, tz=timezone.utc).replace(microsecond=0)
    else:
        taken_dt = datetime.now(timezone.utc).replace(microsecond=0)
    taken_iso = taken_dt.isoformat().replace("+00:00", "Z")
    win = max(60, int(dedup_window_sec))
    ev_str = "" if (event_id is None or isinstance(event_id, bool)) else str(event_id).strip()
    # Prefer client-supplied event_id or tap timestamp so replayed offline queues never duplicate doses across minutes.
    if ev_str != "":
        dedup_seed = f"{config.nutrition_member_id}:{medication}:ev:{ev_str}"
    elif valid_taken_ms is not None:
        bucket = (valid_taken_ms // 1000) // win
        dedup_seed = f"{config.nutrition_member_id}:{medication}:ts{win}:{bucket}"
    else:
        bucket = int(taken_dt.timestamp()) // win
        dedup_seed = f"{config.nutrition_member_id}:{medication}:win{win}:{bucket}"
    digest = hashlib.sha256(dedup_seed.encode("utf-8")).hexdigest()[:12]
    payload = {
        "memberId": config.nutrition_member_id,
        "medication": medication,
        "amount": amount,
        "takenAt": taken_iso,
        "sourceEventId": f"miband11:dose:{digest}",
        "source": config.nutrition_source,
        "note": note,
    }
    return post_json(
        f"{base}/api/dose-webhook",
        payload,
        token=config.nutrition_webhook_token,
        timeout=10.0,
    )
