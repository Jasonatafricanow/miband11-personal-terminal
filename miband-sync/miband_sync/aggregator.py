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
        if self.sleep_episodes:
            episodes_payload: list[dict[str, Any]] = []
            for ep in self.sleep_episodes:
                if not ep.get("startAt") or not ep.get("totalMin"):
                    continue
                item: dict[str, Any] = {
                    "kind": ep.get("kind") or "main",
                    "start": ep["startAt"],
                    "durationMin": int(ep["totalMin"]),
                }
                if ep.get("wakeupAt"):
                    item["end"] = ep["wakeupAt"]
                stage_sum = (
                    int(ep.get("deepMin") or 0)
                    + int(ep.get("lightMin") or 0)
                    + int(ep.get("remMin") or 0)
                )
                if stage_sum > 0:
                    item["deepMin"] = int(ep["deepMin"] or 0)
                    item["lightMin"] = int(ep["lightMin"] or 0)
                    item["remMin"] = int(ep["remMin"] or 0)
                    if ep.get("awakeMin") is not None:
                        item["awakeMin"] = int(ep["awakeMin"])
                if ep.get("source"):
                    item["source"] = str(ep["source"])
                episodes_payload.append(item)
            if episodes_payload:
                metrics["sleepEpisodes"] = episodes_payload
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


def _episode_duration_min(s: dict[str, Any]) -> int | None:
    dur = s.get("total_min")
    if dur is not None and int(dur) > 0:
        return int(dur)
    if s.get("wakeup_ts_ms") and s.get("start_ts_ms"):
        diff = int(round((int(s["wakeup_ts_ms"]) - int(s["start_ts_ms"])) / 60_000.0))
        if diff > 0:
            return diff
    return None


def _episode_end_ms(s: dict[str, Any], dur_min: int | None) -> int:
    if s.get("wakeup_ts_ms") and int(s["wakeup_ts_ms"]) > int(s["start_ts_ms"]):
        return int(s["wakeup_ts_ms"])
    return int(s["start_ts_ms"]) + (dur_min or 0) * 60_000


def _has_real_stages(s: dict[str, Any]) -> bool:
    """Return True only when sleep stage minutes are actually populated (non-zero sum)."""
    total_stages = (
        int(s.get("deep_min") or 0)
        + int(s.get("light_min") or 0)
        + int(s.get("rem_min") or 0)
    )
    return s.get("deep_min") is not None and total_stages > 0


def _session_richness(s: dict[str, Any], dur_min: int | None) -> tuple[int, int, int]:
    real_stages = 1 if _has_real_stages(s) else 0
    has_all_nonzero = (
        1
        if real_stages and all(s.get(k) is not None for k in ("deep_min", "light_min", "rem_min"))
        else 0
    )
    return (has_all_nonzero, real_stages, dur_min or 0)


def _deduplicate_sleep_sessions(sleeps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate overlapping sleep sessions from multiple sources (e.g. SleepDetails + SleepStages).

    Distinct non-overlapping episodes (night sleep + daytime nap) are preserved.
    When two rows represent the same episode (start times within 5 minutes or >=50% interval
    overlap), keep the richer record (preferring full stage breakdown) while filling any missing fields.
    """
    valid: list[dict[str, Any]] = []
    for s in sleeps:
        dur = _episode_duration_min(s)
        if s.get("is_awake") == 1 and not dur:
            continue
        if not dur or dur <= 0:
            continue
        valid.append(dict(s))

    valid.sort(key=lambda s: (int(s["start_ts_ms"]), -_session_richness(s, _episode_duration_min(s))[0]))

    merged: list[dict[str, Any]] = []
    for cand in valid:
        c_start = int(cand["start_ts_ms"])
        c_dur = _episode_duration_min(cand) or 0
        c_end = _episode_end_ms(cand, c_dur)

        matched_idx: int | None = None
        for i, existing in enumerate(merged):
            e_start = int(existing["start_ts_ms"])
            e_dur = _episode_duration_min(existing) or 0
            e_end = _episode_end_ms(existing, e_dur)

            overlap_ms = max(0, min(c_end, e_end) - max(c_start, e_start))
            shorter_ms = max(60_000, min(c_end - c_start, e_end - e_start))
            near_start = abs(c_start - e_start) <= 5 * 60_000
            if overlap_ms * 2 >= shorter_ms or (near_start and abs(c_dur - e_dur) <= max(15, int(0.2 * max(c_dur, e_dur)))):
                matched_idx = i
                break

        if matched_idx is None:
            merged.append(cand)
        else:
            existing = merged[matched_idx]
            e_dur = _episode_duration_min(existing)
            if _session_richness(cand, c_dur) > _session_richness(existing, e_dur):
                winner, loser = dict(cand), existing
            else:
                winner, loser = dict(existing), cand
            if not _has_real_stages(winner) and _has_real_stages(loser):
                for k in ("deep_min", "light_min", "rem_min", "awake_min"):
                    if loser.get(k) is not None:
                        winner[k] = loser[k]
            for k in ("wakeup_ts_ms", "into_bed_ts_ms", "total_min", "deep_min", "light_min", "rem_min", "awake_min"):
                if winner.get(k) is None and loser.get(k) is not None:
                    winner[k] = loser[k]
            merged[matched_idx] = winner

    merged.sort(key=lambda s: int(s["start_ts_ms"]))
    return merged


def _classify_sleep_kind(
    s: dict[str, Any],
    dur_min: int,
    tzinfo: ZoneInfo,
    max_day_dur_min: int,
) -> str:
    """Distinguish daytime naps from primary sleep using duration, local hour, and stage presence."""
    start_local = datetime.fromtimestamp(int(s["start_ts_ms"]) / 1000.0, tz=timezone.utc).astimezone(tzinfo)
    if dur_min < 180 and (
        (10 <= start_local.hour < 20)
        or (not _has_real_stages(s) and max_day_dur_min >= 180)
    ):
        return "nap"
    return "main"


def aggregate_day(
    store: HealthRawStore,
    day_date: str,
    *,
    device_id: str | None = None,
    tz: ZoneInfo | None = None,
    now_dt: datetime | None = None,
) -> DailyHealthRecord:
    from .config import load_timezone

    tzinfo = tz or load_timezone("Asia/Shanghai")
    raw = store.query_day_raw(day_date, device_id=device_id)
    sleeps = _deduplicate_sleep_sessions(raw["sleep_sessions"])
    summary = raw["daily_summary"]
    act = raw["activity_aggregate"] or {}

    # Aggregate sleep sessions attributed to this wake_date
    total_min = 0
    staged_total_min = 0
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

    max_day_dur_min = max((_episode_duration_min(s) or 0 for s in sleeps), default=0)

    for s in sleeps:
        dur = _episode_duration_min(s)
        if not dur or dur <= 0:
            continue
        has_sleep = True
        total_min += int(dur)
        if _has_real_stages(s):
            has_deep = True
            deep_min += int(s["deep_min"])
            # Denominator for deep_sleep_pct only counts episodes with real stage breakdown
            # so an unstaged or zero-stage daytime nap never dilutes nighttime deep-sleep percentage.
            staged_total_min += int(dur)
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
        kind = _classify_sleep_kind(s, int(dur), tzinfo, max_day_dur_min)
        episodes_out.append(
            {
                "kind": kind,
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
    if has_sleep and staged_total_min > 0 and has_deep:
        pct = round(100.0 * deep_min / staged_total_min, 1)
        deep_sleep_pct = max(0.0, min(100.0, pct))

    light_hours = round(light_min / 60.0, 2) if has_light else None
    rem_hours = round(rem_min / 60.0, 2) if has_rem else None
    awake_hours = round(awake_min / 60.0, 2) if has_awake else None

    # Prefer DailySummary for resting HR / steps / calories, but cross-check against minute PPG
    # so early-morning partial snapshots or awake-window delta summaries cannot truncate steps or inflate RHR.
    sample_count = int(act.get("sample_count") or 0)
    act_hr_min = int(act["hr_min"]) if (act.get("hr_min") is not None and 30 <= int(act["hr_min"]) <= 230) else None
    act_hr_max = int(act["hr_max"]) if (act.get("hr_max") is not None and 30 <= int(act["hr_max"]) <= 230) else None
    act_hr_floor = int(act["hr_floor_35"]) if act.get("hr_floor_35") is not None else None
    act_hr_p05 = int(act["hr_p05"]) if act.get("hr_p05") is not None else None
    act_hr_samples = int(act.get("hr_sample_count") or 0)

    rhr_bpm: int | None = None
    if summary and summary.get("hr_resting") is not None:
        cand_rhr = int(summary["hr_resting"])
        if 35 <= cand_rhr <= 140:
            rhr_bpm = cand_rhr
    if rhr_bpm is not None and act_hr_samples >= 180 and act_hr_p05 is not None and act_hr_floor is not None:
        # Mi Band 11 incremental DailySummary resets HR stats across syncs; only override when we have
        # >=3h of minute PPG AND summary RHR sits unmistakably above both the 35..220 floor (+12 bpm)
        # and the 5th-percentile resting band (+8 bpm), avoiding false overrides on normal healthy days.
        if (rhr_bpm - act_hr_floor) >= 12 and (rhr_bpm - act_hr_p05) >= 8:
            rhr_bpm = act_hr_p05
    elif rhr_bpm is None and act_hr_p05 is not None and act_hr_samples >= 180:
        rhr_bpm = act_hr_p05

    steps: int | None = None
    ds_steps = int(summary["steps"]) if (summary and summary.get("steps") is not None) else None
    am_steps = int(act["steps_sum"]) if (sample_count > 0 and act.get("steps_sum") is not None) else None
    if ds_steps is not None and am_steps is not None:
        steps = max(ds_steps, am_steps)
    elif ds_steps is not None:
        steps = ds_steps
    elif am_steps is not None:
        steps = am_steps

    active_kcal: int | None = None
    if summary and summary.get("active_calories") is not None:
        active_kcal = int(summary["active_calories"])
    elif sample_count > 0 and act.get("active_kcal_sum") is not None and int(act["active_kcal_sum"]) > 0:
        active_kcal = int(act["active_kcal_sum"])

    hr_avg = float(summary["hr_avg"]) if (summary and summary.get("hr_avg") is not None and 30 <= float(summary["hr_avg"]) <= 230) else (
        float(act["hr_avg"]) if act.get("hr_avg") is not None else None
    )
    ds_hr_min = int(summary["hr_min"]) if (summary and summary.get("hr_min") is not None and 30 <= int(summary["hr_min"]) <= 230) else None
    ds_hr_max = int(summary["hr_max"]) if (summary and summary.get("hr_max") is not None and 30 <= int(summary["hr_max"]) <= 230) else None
    if ds_hr_min is not None and act_hr_min is not None:
        hr_min = min(ds_hr_min, act_hr_min)
    else:
        hr_min = ds_hr_min if ds_hr_min is not None else act_hr_min
    if ds_hr_max is not None and act_hr_max is not None:
        hr_max = max(ds_hr_max, act_hr_max)
    else:
        hr_max = ds_hr_max if ds_hr_max is not None else act_hr_max

    spo2_avg = float(summary["spo2_avg"]) if (summary and summary.get("spo2_avg") is not None and 50 <= float(summary["spo2_avg"]) <= 100) else (
        float(act["spo2_avg"]) if act.get("spo2_avg") is not None else None
    )
    ds_spo2_min = int(summary["spo2_min"]) if (summary and summary.get("spo2_min") is not None and 50 <= int(summary["spo2_min"]) <= 100) else None
    act_spo2_min = int(act["spo2_min"]) if (act.get("spo2_min") is not None and 50 <= int(act["spo2_min"]) <= 100) else None
    spo2_min = ds_spo2_min if ds_spo2_min is not None else act_spo2_min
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
