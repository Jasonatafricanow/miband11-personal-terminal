"""Daily health aggregation and nutrition-tracker-mcp webhook payload builder."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from .raw_store import HealthRawStore


@dataclass(frozen=True)
class DailyHealthRecord:
    day_date: str
    measured_at: str
    sleep_hours: float | None
    deep_sleep_pct: float | None
    light_hours: float | None
    rem_hours: float | None
    awake_hours: float | None
    rhr_bpm: int | None
    hr_avg: float | None
    hr_min: int | None
    hr_max: int | None
    spo2_avg: float | None
    spo2_min: int | None
    stress_avg: float | None
    steps: int | None
    active_kcal: int | None
    sleep_episodes: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "date": self.day_date,
            "measuredAt": self.measured_at,
            "sleepHours": self.sleep_hours,
            "deepSleepPct": self.deep_sleep_pct,
            "lightHours": self.light_hours,
            "remHours": self.rem_hours,
            "awakeHours": self.awake_hours,
            "rhrBpm": self.rhr_bpm,
            "hrAvg": self.hr_avg,
            "hrMin": self.hr_min,
            "hrMax": self.hr_max,
            "spo2Avg": self.spo2_avg,
            "spo2Min": self.spo2_min,
            "stressAvg": self.stress_avg,
            "steps": self.steps,
            "activeKcal": self.active_kcal,
            "sleepEpisodes": self.sleep_episodes,
        }

    def to_nutrition_event(self, source_prefix: str = "miband11") -> tuple[dict[str, Any], str] | None:
        """Build a nutrition-tracker-mcp /api/health-webhook event with content-addressed sourceEventId.

        nutrition-tracker-mcp rejects reusing the same sourceEventId for modified payload values
        (e.g., steps growing throughout the day or an afternoon nap updating sleepHours). Hashing the
        canonical metric payload into sourceEventId keeps unchanged retries 100% idempotent while
        allowing intra-day updates cleanly.
        """
        metrics: dict[str, Any] = {}
        if self.sleep_hours is not None:
            metrics["sleepHours"] = self.sleep_hours
        if self.deep_sleep_pct is not None:
            metrics["deepSleepPct"] = self.deep_sleep_pct
        if self.rhr_bpm is not None:
            metrics["rhrBpm"] = self.rhr_bpm
        if self.steps is not None:
            metrics["steps"] = self.steps
        if self.active_kcal is not None:
            metrics["activeKcal"] = self.active_kcal

        if not metrics:
            return None

        canonical = json.dumps(
            {"date": self.day_date, "metrics": metrics},
            sort_keys=True,
            separators=(",", ":"),
        )
        payload_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
        source_event_id = f"{source_prefix}:{self.day_date}:{payload_hash[:12]}"
        event = {
            "sourceEventId": source_event_id,
            "measuredAt": self.measured_at,
            **metrics,
        }
        return event, payload_hash


def _choose_measured_at(
    day_date: str,
    tz: ZoneInfo,
    now_dt: datetime | None = None,
    latest_ts_ms: int | None = None,
) -> str:
    now_local = (now_dt or datetime.now(timezone.utc)).astimezone(tz).replace(microsecond=0)
    today_str = now_local.strftime("%Y-%m-%d")
    if day_date < today_str:
        # Use stable end-of-day anchor for historical days so retries produce identical measuredAt
        y, m, d = (int(p) for p in day_date.split("-"))
        anchor = datetime(y, m, d, 23, 59, 0, tzinfo=tz)
        return anchor.isoformat()

    # For today (or edge clock cases), clamp to <= now_local so engine.js future-check never trips
    if latest_ts_ms:
        cand = datetime.fromtimestamp(latest_ts_ms / 1000.0, tz=timezone.utc).astimezone(tz).replace(microsecond=0)
        if cand.strftime("%Y-%m-%d") == day_date and cand <= now_local:
            return cand.isoformat()
    return now_local.isoformat()


def aggregate_day(
    store: HealthRawStore,
    day_date: str,
    *,
    device_id: str | None = None,
    tz: ZoneInfo | None = None,
    now_dt: datetime | None = None,
) -> DailyHealthRecord:
    tzinfo = tz or ZoneInfo("Asia/Shanghai")
    raw = store.query_day_raw(day_date, device_id=device_id)
    sleeps = raw["sleep_sessions"]
    summary = raw["daily_summary"]
    act = raw["activity_aggregate"] or {}

    # Aggregate sleep sessions attributed to this wake_date
    total_min = 0
    deep_min = 0
    light_min = 0
    rem_min = 0
    awake_min = 0
    has_sleep = False
    has_deep = False
    has_light = False
    has_rem = False
    has_awake = False
    episodes_out: list[dict[str, Any]] = []
    latest_ts_ms: int | None = act.get("last_ts_ms")

    for s in sleeps:
        dur = s.get("total_min")
        if dur is None and s.get("wakeup_ts_ms") and s.get("start_ts_ms"):
            diff = int(round((s["wakeup_ts_ms"] - s["start_ts_ms"]) / 60_000.0))
            if diff > 0:
                dur = diff
        if s.get("is_awake") == 1 and not dur:
            continue
        if dur and dur > 0:
            has_sleep = True
            total_min += int(dur)
        if s.get("deep_min") is not None:
            has_deep = True
            deep_min += int(s["deep_min"])
        if s.get("light_min") is not None:
            has_light = True
            light_min += int(s["light_min"])
        if s.get("rem_min") is not None:
            has_rem = True
            rem_min += int(s["rem_min"])
        if s.get("awake_min") is not None:
            has_awake = True
            awake_min += int(s["awake_min"])
        end_ts = s.get("wakeup_ts_ms") or s.get("start_ts_ms")
        if end_ts and (latest_ts_ms is None or end_ts > latest_ts_ms):
            latest_ts_ms = end_ts
        episodes_out.append(
            {
                "startAt": datetime.fromtimestamp(s["start_ts_ms"] / 1000.0, tz=timezone.utc)
                .astimezone(tzinfo)
                .isoformat(),
                "wakeupAt": datetime.fromtimestamp(s["wakeup_ts_ms"] / 1000.0, tz=timezone.utc)
                .astimezone(tzinfo)
                .isoformat()
                if s.get("wakeup_ts_ms")
                else None,
                "totalMin": dur,
                "deepMin": s.get("deep_min"),
                "lightMin": s.get("light_min"),
                "remMin": s.get("rem_min"),
                "awakeMin": s.get("awake_min"),
                "source": s.get("source"),
            }
        )

    sleep_hours = round(total_min / 60.0, 2) if (has_sleep and total_min > 0) else None
    deep_sleep_pct: float | None = None
    if has_sleep and total_min > 0 and has_deep:
        pct = round(100.0 * deep_min / total_min, 1)
        deep_sleep_pct = max(0.0, min(100.0, pct))

    light_hours = round(light_min / 60.0, 2) if has_light else None
    rem_hours = round(rem_min / 60.0, 2) if has_rem else None
    awake_hours = round(awake_min / 60.0, 2) if has_awake else None

    # Prefer DailySummary for resting HR / steps / calories; fall back to minute samples when absent
    sample_count = int(act.get("sample_count") or 0)
    rhr_bpm: int | None = summary.get("hr_resting") if summary else None

    steps: int | None = None
    if summary and summary.get("steps") is not None:
        steps = int(summary["steps"])
    elif sample_count > 0 and act.get("steps_sum") is not None:
        steps = int(act["steps_sum"])

    active_kcal: int | None = None
    if summary and summary.get("active_calories") is not None:
        active_kcal = int(summary["active_calories"])
    elif sample_count > 0 and act.get("active_kcal_sum") is not None and int(act["active_kcal_sum"]) > 0:
        active_kcal = int(act["active_kcal_sum"])

    hr_avg = float(summary["hr_avg"]) if (summary and summary.get("hr_avg") is not None) else (
        float(act["hr_avg"]) if act.get("hr_avg") is not None else None
    )
    hr_min = int(summary["hr_min"]) if (summary and summary.get("hr_min") is not None) else act.get("hr_min")
    hr_max = int(summary["hr_max"]) if (summary and summary.get("hr_max") is not None) else act.get("hr_max")

    spo2_avg = float(summary["spo2_avg"]) if (summary and summary.get("spo2_avg") is not None) else (
        float(act["spo2_avg"]) if act.get("spo2_avg") is not None else None
    )
    spo2_min = int(summary["spo2_min"]) if (summary and summary.get("spo2_min") is not None) else act.get("spo2_min")
    stress_avg = float(summary["stress_avg"]) if (summary and summary.get("stress_avg") is not None) else (
        float(act["stress_avg"]) if act.get("stress_avg") is not None else None
    )

    if summary and summary.get("ts_ms") and (latest_ts_ms is None or summary["ts_ms"] > latest_ts_ms):
        latest_ts_ms = summary["ts_ms"]

    measured_at = _choose_measured_at(day_date, tzinfo, now_dt=now_dt, latest_ts_ms=latest_ts_ms)

    return DailyHealthRecord(
        day_date=day_date,
        measured_at=measured_at,
        sleep_hours=sleep_hours,
        deep_sleep_pct=deep_sleep_pct,
        light_hours=light_hours,
        rem_hours=rem_hours,
        awake_hours=awake_hours,
        rhr_bpm=rhr_bpm,
        hr_avg=hr_avg,
        hr_min=hr_min,
        hr_max=hr_max,
        spo2_avg=spo2_avg,
        spo2_min=spo2_min,
        stress_avg=stress_avg,
        steps=steps,
        active_kcal=active_kcal,
        sleep_episodes=episodes_out,
    )
