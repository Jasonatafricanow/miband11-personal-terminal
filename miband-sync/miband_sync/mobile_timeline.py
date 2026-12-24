"""7-source fused daily activity timeline for Mi Band 11 + Android Mobile Bridge.

Extracted from `mobile_bridge.py` to keep timeline fusion modular and readable:
1. Band Sleep (`sleep_main` / `sleep_nap`, with Sleep HRV when present)
2. Car Bluetooth driving & Phone Home-LAN Wi-Fi / Geofence Outings (`driving`, `outing`)
3. Structured Workouts (`workout`: Native Band Sports, Kettlebell, Football, Auto-Detected %HRR)
4. Native Mi Band 11 Breathing Mindfulness (`breathing`) & High/Low HR Alerts (`hr_alert`)
5. Standalone Clustered Meals (`meal`) & Walking Bursts (`walk`)
6. PC Desk Work (`desk_work`) + Guided / Micro-Break Splits (`desk_break`)
7. Adaptive Bed Rest / Lying-Down Rest (`bed_rest`)
"""

from __future__ import annotations

import http.client
import json
import logging
import sqlite3
import struct
import time
import urllib.error
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .band_bridge import (
    load_water_daily_summary,
    load_water_state,
    resolve_sleep_cycle,
    sync_water_state_cycle,
)
from .config import Config, read_json_dict
from .desk_coach import load_pc_presence_window
from .raw_store import HealthRawStore
from .xiaomi_health import parse_hr_alert_file

logger = logging.getLogger("miband_sync.mobile_bridge")

MOBILE_TIMELINE_FILE = "mobile_timeline.jsonl"
_JSONL_LINE_ERRORS = (json.JSONDecodeError, ValueError, TypeError, AttributeError)
_ACTIVITY_CN_MAP = {"WALKING": "步行", "RUNNING": "跑步", "IN_VEHICLE": "乘车", "ON_BICYCLE": "骑行"}


def _median_float(vals: list[float]) -> float:
    sv = sorted(vals)
    n = len(sv)
    mid = n // 2
    return float(sv[mid]) if (n % 2 == 1) else 0.5 * (sv[mid - 1] + sv[mid])


def _load_recent_timeline_keys(path: Path) -> set[tuple[int, str]]:
    seen_keys: set[tuple[int, str]] = set()
    if not path.is_file():
        return seen_keys
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines()[-250:]:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            seen_keys.add((int(obj.get("tsMs") or 0), str(obj.get("kind") or "")))
        except _JSONL_LINE_ERRORS:
            continue
    return seen_keys


def _resolve_event_place(config: Config, place_v: str, lat_v: float | None, lon_v: float | None) -> str:
    if place_v or lat_v is None or lon_v is None:
        return place_v
    try:
        from .geo_calibration import lookup_calibrated_place

        hit = lookup_calibrated_place(config.archive_dir, lat_v, lon_v)
        if hit and hit.get("name"):
            return str(hit["name"])[:48]
    except (sqlite3.Error, OSError, ValueError, TypeError):
        pass
    return place_v


def append_mobile_timeline_events(config: Config, events: list[dict[str, Any]]) -> dict[str, Any]:
    """Persist low-power phone context transitions (WiFi/geofence/activity/place) into JSONL with deduplication."""
    path = config.data_dir / MOBILE_TIMELINE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    seen_keys = _load_recent_timeline_keys(path)

    accepted = 0
    deduped = 0
    rows_to_write: list[str] = []
    for ev in events:
        if not isinstance(ev, dict):
            continue
        ts_ms = int(ev.get("tsMs") or ev.get("ts_ms") or int(time.time() * 1000))
        kind = str(ev.get("kind") or ev.get("type") or "").strip()[:32]
        if not kind:
            continue
        key = (ts_ms, kind)
        if key in seen_keys:
            deduped += 1
            continue
        seen_keys.add(key)
        lat_v = round(float(ev["lat"]), 5) if ev.get("lat") is not None else None
        lon_v = round(float(ev["lon"]), 5) if ev.get("lon") is not None else None
        place_v = _resolve_event_place(config, str(ev.get("place") or "")[:48], lat_v, lon_v)
        rec = {
            "tsMs": ts_ms,
            "kind": kind,
            "label": str(ev.get("label") or "")[:48],
            "place": place_v,
            "activity": str(ev.get("activity") or "")[:24],
            "wifiSsid": str(ev.get("wifiSsid") or "")[:40],
            "lat": lat_v,
            "lon": lon_v,
        }
        rows_to_write.append(json.dumps(rec, ensure_ascii=False, separators=(",", ":")))
        accepted += 1
    if rows_to_write:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(rows_to_write) + "\n")
    return {"ok": True, "accepted": accepted, "deduped": deduped}


def _load_mobile_events_window(data_dir: Path, start_ms: int, end_ms: int) -> list[dict[str, Any]]:
    path = Path(data_dir) / MOBILE_TIMELINE_FILE
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    seen: set[tuple[int, str]] = set()
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            ts = int(obj.get("tsMs") or 0)
            kind = str(obj.get("kind") or "")
            if start_ms <= ts <= end_ms and (ts, kind) not in seen:
                seen.add((ts, kind))
                out.append(obj)
        except _JSONL_LINE_ERRORS:
            continue
    out.sort(key=lambda x: int(x.get("tsMs") or 0))
    return out


def _subtract_intervals(
    base: tuple[int, int],
    cutouts: list[tuple[int, int]],
    *,
    min_len_ms: int = 0,
) -> list[tuple[int, int]]:
    """Subtract a list of `[start, end]` intervals from `base`, returning disjoint slices >= `min_len_ms`."""
    b_start, b_end = base
    if b_end <= b_start:
        return []
    clipped = sorted((max(b_start, a), min(b_end, b)) for a, b in cutouts if b > b_start and a < b_end and b > a)
    if not clipped:
        return [(b_start, b_end)] if (b_end - b_start) >= min_len_ms else []

    merged: list[tuple[int, int]] = [clipped[0]]
    for a, b in clipped[1:]:
        pa, pb = merged[-1]
        if a <= pb:
            merged[-1] = (pa, max(pb, b))
        else:
            merged.append((a, b))

    rem: list[tuple[int, int]] = []
    cur = b_start
    for a, b in merged:
        if a > cur and (a - cur) >= min_len_ms:
            rem.append((cur, a))
        cur = max(cur, b)
    if b_end > cur and (b_end - cur) >= min_len_ms:
        rem.append((cur, b_end))
    return rem


def _load_hr_alerts_window(data_dir: Path, start_ms: int, end_ms: int) -> list[dict[str, Any]]:
    """Load Mi Band 11 High/Low HR Alert (`00_09_00_v2.bin`) episodes overlapping `[start_ms, end_ms]`."""
    raw_dir = Path(data_dir) / "raw_bin"
    if not raw_dir.is_dir():
        return []
    seen: set[tuple[int, int]] = set()
    out: list[dict[str, Any]] = []
    for p in sorted(raw_dir.glob("*_00_09_00_*.bin")):
        try:
            rec = parse_hr_alert_file(p.read_bytes())
        except (OSError, ValueError, struct.error):
            continue
        if not rec:
            continue
        a_ms, b_ms = int(rec["startTsMs"]), int(rec["endTsMs"])
        if b_ms < start_ms or a_ms > end_ms or (a_ms, b_ms) in seen:
            continue
        seen.add((a_ms, b_ms))
        out.append(rec)
    out.sort(key=lambda r: int(r["startTsMs"]))
    return out


def _cluster_meals_for_day(
    meals: list[dict[str, Any]],
    start_ms: int,
    end_ms: int,
    *,
    gap_ms: int = 25 * 60_000,
) -> list[dict[str, Any]]:
    """Group nutrition meal items logged within `[start_ms, end_ms)` into dining episodes by `createdAtMs`."""
    in_day = [
        m
        for m in meals
        if isinstance(m, dict)
        and start_ms <= int(m.get("createdAtMs") or 0) < end_ms
        and int(m.get("kcal") or 0) > 0
    ]
    if not in_day:
        return []
    in_day.sort(key=lambda m: (int(m["createdAtMs"]), str(m.get("mealId") or "")))

    groups: list[list[dict[str, Any]]] = [[in_day[0]]]
    for m in in_day[1:]:
        prev = groups[-1][-1]
        dt = int(m["createdAtMs"]) - int(prev["createdAtMs"])
        same_slot = bool(m.get("slot") and prev.get("slot") and m.get("slot") == prev.get("slot"))
        if dt <= (gap_ms if same_slot else 15 * 60_000):
            groups[-1].append(m)
        else:
            groups.append([m])

    clusters: list[dict[str, Any]] = []
    for grp in groups:
        first_ts = int(grp[0]["createdAtMs"])
        last_ts = int(grp[-1]["createdAtMs"])
        seg_end = min(end_ms, max(last_ts + 8 * 60_000, first_ts + (12 if len(grp) == 1 else 15) * 60_000))
        slots = [str(x.get("slot") or "").strip() for x in grp if str(x.get("slot") or "").strip()]
        uniq_names = list(
            dict.fromkeys(str(x.get("name") or "").strip() for x in grp if str(x.get("name") or "").strip())
        )
        name_str = "+".join(uniq_names[:2]) + f" 等{len(uniq_names)}项" if len(uniq_names) > 2 else "+".join(uniq_names)
        clusters.append(
            {
                "startTsMs": first_ts,
                "endTsMs": max(first_ts + 60_000, seg_end),
                "slot": slots[0] if slots else "用餐",
                "nameSummary": name_str,
                "kcal": sum(int(x.get("kcal") or 0) for x in grp),
                "itemCount": len(grp),
                "items": grp,
            }
        )
    return clusters


def _iter_step_bursts(
    act_rows: list[dict[str, Any]],
    *,
    min_step_per_min: int,
    max_gap_ms: int = 3 * 60_000,
) -> list[tuple[int, int, int]]:
    """Cluster contiguous active step minutes into `(start_ms, end_ms, total_steps)` bursts."""
    bursts: list[tuple[int, int, int]] = []
    start: int | None = None
    end: int | None = None
    steps = 0
    for r in act_rows:
        ts = int(r.get("ts_ms") or 0)
        st_n = int(r.get("steps") or 0)
        if st_n < min_step_per_min:
            continue
        if start is None:
            start, end, steps = ts, ts + 60_000, st_n
        elif ts - (end or ts) <= max_gap_ms:
            end = ts + 60_000
            steps += st_n
        else:
            bursts.append((start, end or (start + 60_000), steps))
            start, end, steps = ts, ts + 60_000, st_n
    if start is not None:
        bursts.append((start, end or (start + 60_000), steps))
    return bursts


def _collect_pc_presence(data_dir: Path, s_ms: int, e_ms: int) -> tuple[list[tuple[int, int]], list[int]]:
    pc_rows = load_pc_presence_window(data_dir, s_ms / 1000.0, e_ms / 1000.0)
    active_pc = [p for p in pc_rows if p.get("active") and not p.get("locked") and int(p.get("idleSec", 999)) < 300]
    active_pc.sort(key=lambda p: float(p.get("ts") or 0.0))
    # Anchor bed-rest PC blockers to actual last input (`ts - idleSec`) to avoid ~5-7m walk-away lag
    active_ts_ms = sorted(
        {int((float(p.get("ts") or 0.0) - max(0, int(p.get("idleSec") or 0))) * 1000) for p in active_pc}
    )

    blocks: list[tuple[int, int]] = []
    blk_start: float | None = None
    blk_end: float | None = None
    for p in active_pc:
        ts = float(p.get("ts") or 0.0)
        if blk_start is None:
            blk_start = blk_end = ts
        elif ts - float(blk_end or ts) <= 8 * 60.0:
            blk_end = ts
        else:
            if float(blk_end or 0) - blk_start >= 10 * 60.0:
                blocks.append((max(s_ms, int(blk_start * 1000)), min(e_ms, int(float(blk_end) * 1000))))
            blk_start = blk_end = ts
    if blk_start is not None and blk_end is not None and (blk_end - blk_start) >= 10 * 60.0:
        blocks.append((max(s_ms, int(blk_start * 1000)), min(e_ms, int(float(blk_end) * 1000))))
    return blocks, active_ts_ms


def _extract_screen_intervals(
    mob_events: list[dict[str, Any]], s_ms: int, e_ms: int, now_ms: int
) -> tuple[list[tuple[int, int]], bool]:
    screen_evs = [
        (int(ev.get("tsMs") or 0), str(ev.get("kind") or ""))
        for ev in mob_events
        if str(ev.get("kind") or "") in ("phone_screen_on", "phone_screen_off")
    ]
    intervals: list[tuple[int, int]] = []
    open_ms: int | None = None

    def _push(a_raw: int, b_raw: int) -> None:
        a_c, b_c = max(s_ms, a_raw), min(e_ms, b_raw)
        if b_c > a_c:
            intervals.append((a_c, b_c))

    for ts_e, k in screen_evs:
        if k == "phone_screen_on":
            if open_ms is None:
                open_ms = ts_e
            elif ts_e - open_ms > 2 * 60_000:
                # Missing `phone_screen_off`: cap orphaned ON conservatively and restart from fresh ON
                _push(open_ms, min(ts_e, open_ms + 3 * 60_000))
                open_ms = ts_e
        else:
            if open_ms is not None and ts_e > open_ms:
                _push(open_ms, min(ts_e, open_ms + 3 * 3600_000))
            open_ms = None
    if open_ms is not None:
        is_live_today = s_ms <= now_ms <= e_ms and open_ms <= now_ms
        tail_cap = 60 * 60_000 if (is_live_today and (now_ms - open_ms) <= 90 * 60_000) else 10 * 60_000
        _push(open_ms, min(now_ms, open_ms + tail_cap))
    has_telemetry = bool(intervals) or any(s_ms <= ts_e <= e_ms for ts_e, _ in screen_evs)
    return intervals, has_telemetry


def _smooth_and_split_screen_flags(raw_flags: list[bool]) -> list[tuple[int, int]]:
    """Smooth <=3 min screen blinks and return slice bounds when major ON & OFF spans both >=15 min exist."""
    sm_flags = list(raw_flags)
    n_f = len(sm_flags)
    i = 0
    while i < n_f:
        j = i
        while j < n_f and sm_flags[j] == sm_flags[i]:
            j += 1
        if (j - i) <= 3 and i > 0 and j < n_f and sm_flags[i - 1] == sm_flags[j]:
            for k_i in range(i, j):
                sm_flags[k_i] = sm_flags[i - 1]
        i = j

    sub_spans: list[tuple[int, int, bool]] = []
    i = 0
    while i < n_f:
        j = i
        while j < n_f and sm_flags[j] == sm_flags[i]:
            j += 1
        sub_spans.append((i, j, sm_flags[i]))
        i = j
    major_spans = [sp for sp in sub_spans if (sp[1] - sp[0]) >= 15]
    if len(major_spans) >= 2 and any(sp[2] for sp in major_spans) and any(not sp[2] for sp in major_spans):
        return [
            (0 if idx_m == 0 else sa, n_f if idx_m == len(major_spans) - 1 else major_spans[idx_m + 1][0])
            for idx_m, (sa, _sb, _st) in enumerate(major_spans)
        ]
    return [(0, n_f)]


def _format_meal_desc(meals: list[dict[str, Any]]) -> str:
    return " / ".join(f"{m['slot']}{(' ' + m['nameSummary']) if m['nameSummary'] else ''}" for m in meals)


class _DayTimelineBuilder:
    """Stateful builder fusing 7 wearable/phone/PC sources for one calendar day."""

    def __init__(
        self,
        store: HealthRawStore,
        config: Config,
        *,
        day_str: str,
        now_local: datetime,
        s_ms: int,
        e_ms: int,
    ) -> None:
        self.store = store
        self.config = config
        self.tz = config.tzinfo
        self.day_str = day_str
        self.now_local = now_local
        self.now_ms = int(now_local.timestamp() * 1000)
        self.s_ms = s_ms
        self.e_ms = e_ms
        raw_act, self.rhr_raw = store.get_activity_window(config.device_id, s_ms, e_ms)
        self.act_rows = [r for r in raw_act if s_ms <= int(r.get("ts_ms") or 0) < e_ms]
        self.segments: list[dict[str, Any]] = []
        self.meal_clusters: list[dict[str, Any]] = []
        self.consumed_meal_idx: set[int] = set()
        self.sleep_ranges: list[tuple[int, int]] = []
        self.driving_ranges: list[tuple[int, int]] = []
        self.workout_ranges: list[tuple[int, int]] = []
        self.workout_entries: list[tuple[int, int, dict[str, Any]]] = []
        self.timeline_workout_ends_ms: list[int] = []
        self.pre_day_workout_blocks: list[tuple[int, int]] = []
        self.mob_events = _load_mobile_events_window(config.data_dir, s_ms - 12 * 3600_000, e_ms)
        self.raw_pc_blocks, self.active_pc_ts_ms = _collect_pc_presence(config.data_dir, s_ms, e_ms)
        self.rhr_base = 60

    def _ranges_for(self, *kinds: str) -> list[tuple[int, int]]:
        return [(seg["startTsMs"], seg["endTsMs"]) for seg in self.segments if seg["kind"] in kinds]

    def window_stats(self, a_ms: int, b_ms: int) -> dict[str, Any]:
        sub = [r for r in self.act_rows if a_ms <= int(r.get("ts_ms") or 0) < b_ms]
        if not sub:
            sub = [r for r in self.act_rows if a_ms <= int(r.get("ts_ms") or 0) <= b_ms]
        steps = sum(int(r.get("steps") or 0) for r in sub)
        hrs = [int(r["heart_rate"]) for r in sub if r.get("heart_rate") and int(r["heart_rate"]) > 0]
        sts = [int(r["stress"]) for r in sub if r.get("stress") and 0 < int(r["stress"]) < 100]
        return {
            "steps": steps,
            "avgHr": round(sum(hrs) / len(hrs), 1) if hrs else None,
            "maxHr": max(hrs) if hrs else None,
            "avgStress": round(sum(sts) / len(sts), 1) if sts else None,
        }

    def add_seg(
        self,
        a_ms: int,
        b_ms: int,
        kind: str,
        title: str,
        *,
        place: str = "",
        source: str = "",
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        if b_ms <= a_ms:
            return None
        dur = max(1, int(round((b_ms - a_ms) / 60_000.0)))
        st_dt = datetime.fromtimestamp(a_ms / 1000.0, tz=self.tz)
        en_dt = datetime.fromtimestamp(b_ms / 1000.0, tz=self.tz)
        seg: dict[str, Any] = {
            "startTsMs": a_ms,
            "endTsMs": b_ms,
            "start": st_dt.strftime("%H:%M"),
            "end": en_dt.strftime("%H:%M"),
            "durationMin": dur,
            "kind": kind,
            "title": title,
            "place": place,
            "source": source,
            **self.window_stats(a_ms, b_ms),
        }
        if extra:
            for ek, ev in extra.items():
                if ev is not None:
                    seg[ek] = ev
        self.segments.append(seg)
        return seg

    def load_meals(self, fetch_nutrition_fn: Any) -> None:
        try:
            nut_bundle = fetch_nutrition_fn(self.config, days=3)
            self.meal_clusters = _cluster_meals_for_day(list(nut_bundle.get("meals") or []), self.s_ms, self.e_ms)
        except (
            OSError,
            http.client.HTTPException,
            urllib.error.URLError,
            json.JSONDecodeError,
            ValueError,
            KeyError,
            TypeError,
        ) as exc:
            logger.debug("Skipping nutrition fetch for timeline %s: %s", self.day_str, exc)

    def add_sleep_segments(self) -> None:
        eps = self.store.list_merged_sleep_episodes(device_id=self.config.device_id, limit_rows=40, merge_gap_min=15)
        for ep in eps:
            st, wk = int(ep["start_ts_ms"]), int(ep["wakeup_ts_ms"])
            if wk <= self.s_ms or st >= self.e_ms:
                continue
            tm = int(ep.get("total_min") or 0)
            kind = "sleep_main" if tm >= 180 else "sleep_nap"
            hrs = round(tm / 60.0, 1)
            hrv_avg = int(ep["hrv_avg"]) if ep.get("hrv_avg") is not None else None
            hrv_suffix = f" · HRV {hrv_avg}ms" if hrv_avg else ""
            lbl = f"主睡眠 ({hrs}h{hrv_suffix})" if kind == "sleep_main" else f"补觉小睡 ({hrs}h{hrv_suffix})"
            sa_s, sb_s = max(st, self.s_ms), min(wk, self.e_ms)
            if self.add_seg(sa_s, sb_s, kind, lbl, place="居家", source="band_sleep", extra={"hrvAvg": hrv_avg}):
                self.sleep_ranges.append((sa_s, sb_s))

    def _emit_driving_span(self, drive_ev: dict[str, Any], raw_end_ms: int, *, ongoing: bool) -> None:
        da = max(int(drive_ev["tsMs"]), self.s_ms)
        db = min(raw_end_ms, self.e_ms)
        if db <= da + 60_000:
            return
        car_name = str(drive_ev.get("place") or drive_ev.get("label") or "").strip()
        prefix = "驾车中" if ongoing else "驾车出行"
        title = f"{prefix} · {car_name}" if car_name else prefix
        self.add_seg(da, db, "driving", title, place=car_name or "车内", source="phone_car_bt")
        self.driving_ranges.append((da, db))

    def add_driving_segments(self) -> None:
        drive_start: dict[str, Any] | None = None
        for ev in self.mob_events:
            k = str(ev.get("kind") or "")
            if k == "car_bt_connect" and drive_start is None:
                drive_start = ev
            elif k == "car_bt_disconnect" and drive_start is not None:
                self._emit_driving_span(drive_start, int(ev.get("tsMs") or 0), ongoing=False)
                drive_start = None
        if drive_start is not None:
            self._emit_driving_span(drive_start, min(self.e_ms, self.now_ms), ongoing=True)

    def add_workout_segments(self, load_workouts_fn: Any) -> None:
        for w in load_workouts_fn(
            self.config.data_dir, since_ms=self.s_ms - 6 * 3600_000, store=self.store, device_id=self.config.device_id
        ):
            st, en = int(w["startTsMs"]), int(w["endTsMs"])
            if (self.s_ms - 15 * 60_000) <= en <= self.e_ms:
                self.timeline_workout_ends_ms.append(en)
            if en <= self.s_ms or st >= self.e_ms:
                if en > (self.s_ms - 2 * 3600_000) and st < self.e_ms:
                    self.pre_day_workout_blocks.append((st, en))
                continue
            notes = str(w.get("notes") or "").strip()
            title = str(w.get("title") or "运动训练")
            if notes:
                title = f"{title} · {notes}"
            wa, wb = max(st, self.s_ms), min(en, self.e_ms)
            w_seg = self.add_seg(
                wa,
                wb,
                "workout",
                title,
                source=str(w.get("source") or "workout"),
                extra={"exerciseType": w.get("exerciseType"), "distanceM": w.get("distanceM")},
            )
            if w_seg is not None:
                self.workout_ranges.append((wa, wb))
                self.workout_entries.append((wa, wb, w_seg))

    def _consume_meals_in_span(self, a_ms: int, b_ms: int) -> list[dict[str, Any]]:
        fused: list[dict[str, Any]] = []
        for idx, mc in enumerate(self.meal_clusters):
            if idx not in self.consumed_meal_idx and (a_ms - 5 * 60_000) <= mc["startTsMs"] <= (b_ms + 5 * 60_000):
                self.consumed_meal_idx.add(idx)
                fused.append(mc)
        return fused

    def _has_unconsumed_meal(self, a_ms: int, b_ms: int) -> bool:
        return any(
            idx not in self.consumed_meal_idx and (a_ms - 5 * 60_000) <= mc["startTsMs"] <= (b_ms + 5 * 60_000)
            for idx, mc in enumerate(self.meal_clusters)
        )

    def _emit_outing_slice(
        self, a_ms: int, b_ms: int, places: list[str], acts: list[str], *, ongoing: bool = False
    ) -> None:
        if b_ms <= a_ms + 30_000:
            return
        fused_meals = self._consume_meals_in_span(a_ms, b_ms)
        place_txt = " / ".join(dict.fromkeys(p for p in places if p)) or ("外出中" if ongoing else "外出")
        act_txt = "·".join(dict.fromkeys(a for a in acts if a))
        meal_kcal = sum(int(m["kcal"]) for m in fused_meals)
        meal_desc = _format_meal_desc(fused_meals)
        if meal_desc:
            base_lbl = (
                f"外出 · {place_txt} · {meal_desc}" if place_txt not in ("外出", "外出中") else f"外出 · {meal_desc}"
            )
            title = f"{base_lbl} ({meal_kcal} kcal)"
        elif place_txt != "外出":
            title = f"外出 · {place_txt}"
        elif act_txt:
            title = f"外出 ({act_txt})"
        else:
            title = "外出活动"
        self.add_seg(
            a_ms,
            b_ms,
            "outing",
            title,
            place=place_txt,
            source="phone_wifi+nutrition+band" if fused_meals else "phone_wifi+band",
            extra={"kcal": meal_kcal} if meal_kcal > 0 else None,
        )

    def _fuse_outing_into_workout(self, a_ms: int, b_ms: int, places: list[str]) -> None:
        best_w: dict[str, Any] | None = None
        best_ov = 0
        for wa, wb, w_seg in self.workout_entries:
            ov = min(b_ms, wb) - max(a_ms, wa)
            if ov > best_ov:
                best_ov, best_w = ov, w_seg
        if best_w is None or best_ov <= 0:
            return
        fused_meals = self._consume_meals_in_span(a_ms, b_ms)
        if fused_meals:
            meal_kcal = sum(int(m["kcal"]) for m in fused_meals)
            best_w["title"] = f"{best_w['title']} · 含{_format_meal_desc(fused_meals)} ({meal_kcal} kcal)"
            best_w["kcal"] = int(best_w.get("kcal") or 0) + meal_kcal
        place_txt = " / ".join(dict.fromkeys(p for p in places if p))
        if place_txt and not best_w.get("place"):
            best_w["place"] = place_txt

    def _is_phantom_outing_slice(
        self,
        sa: int,
        sb: int,
        *,
        span_ms: int,
        sleep_ov_ms: int,
        span_band_count: int,
        screen_on_ts: list[int],
        screen_off_ts: list[int],
    ) -> bool:
        if self._has_unconsumed_meal(sa, sb):
            return False
        sl_steps = int(self.window_stats(sa, sb).get("steps") or 0)
        if sleep_ov_ms >= 0.40 * span_ms and sl_steps <= 15:
            return True
        has_still_ev = sleep_ov_ms > 0 or bool(screen_off_ts) or span_band_count >= 10
        return (
            (sb - sa) >= 20 * 60_000
            and sl_steps <= 10
            and has_still_ev
            and not any(sa <= t <= sb for t in screen_on_ts)
        )

    def _emit_outing(
        self, raw_a_ms: int, raw_b_ms: int, places: list[str], acts: list[str], *, ongoing: bool = False
    ) -> None:
        a_ms, b_ms = max(raw_a_ms, self.s_ms), min(raw_b_ms, self.e_ms)
        if b_ms <= a_ms + 30_000:
            return
        sleep_ov_ms = sum(max(0, min(b_ms, sb) - max(a_ms, sa)) for sa, sb in self.sleep_ranges)
        pc_ov_ms = sum(max(0, min(b_ms, pb) - max(a_ms, pa)) for pa, pb in self.raw_pc_blocks)
        has_driving = any(min(b_ms, db) > max(a_ms, da) for da, db in self.driving_ranges)
        has_ctx = bool(places or acts or has_driving or self._has_unconsumed_meal(a_ms, b_ms))

        span_rows = [r for r in self.act_rows if a_ms <= int(r.get("ts_ms") or 0) <= b_ms]
        span_steps = sum(int(r.get("steps") or 0) for r in span_rows)
        span_min = max(1.0, (b_ms - a_ms) / 60_000.0)
        if not has_ctx:
            pc_heavy = pc_ov_ms >= 5 * 60_000 or (pc_ov_ms / float(max(1, b_ms - a_ms))) >= 0.25
            if pc_heavy and (span_steps < 150 or (span_steps / span_min) < 5.0):
                return
            if not ongoing and len(span_rows) >= 5 and span_steps < 150 and (span_steps / span_min) < 4.0:
                return

        extra_cutouts = [] if has_ctx else self.raw_pc_blocks
        cutouts = self.driving_ranges + self.workout_ranges + self.sleep_ranges + extra_cutouts
        slices = _subtract_intervals((a_ms, b_ms), cutouts, min_len_ms=3 * 60_000) if cutouts else [(a_ms, b_ms)]
        if not slices:
            if self.workout_entries:
                self._fuse_outing_into_workout(a_ms, b_ms, places)
            return

        screen_on_ts = [
            int(e.get("tsMs") or 0) for e in self.mob_events if str(e.get("kind") or "") == "phone_screen_on"
        ]
        screen_off_ts = [
            int(e.get("tsMs") or 0) for e in self.mob_events if str(e.get("kind") or "") == "phone_screen_off"
        ]
        for idx_s, (sa, sb) in enumerate(slices):
            sl_ongoing = ongoing and idx_s == len(slices) - 1
            if not has_ctx and not sl_ongoing and self._is_phantom_outing_slice(
                sa,
                sb,
                span_ms=b_ms - a_ms,
                sleep_ov_ms=sleep_ov_ms,
                span_band_count=len(span_rows),
                screen_on_ts=screen_on_ts,
                screen_off_ts=screen_off_ts,
            ):
                continue
            self._emit_outing_slice(sa, sb, places, acts, ongoing=sl_ongoing)

    def _handle_place_event(
        self, ev: dict[str, Any], ts: int, away_start: dict[str, Any] | None, away_places: list[str]
    ) -> None:
        pl = str(ev.get("place") or ev.get("label") or ev.get("wifiSsid") or "").strip()
        if not pl:
            return
        if away_start is not None:
            away_places.append(pl)
        elif ts >= self.s_ms:
            self.add_seg(ts, min(self.e_ms, ts + 15 * 60_000), "place", pl, place=pl, source="phone_place")

    def add_outing_segments(self) -> None:
        away_start: dict[str, Any] | None = None
        away_places: list[str] = []
        away_acts: list[str] = []
        for ev in self.mob_events:
            k = str(ev.get("kind") or "")
            ts = int(ev.get("tsMs") or 0)
            if k == "wifi_home_exit" and away_start is None:
                away_start = ev
                pl0 = str(ev.get("place") or "").strip()
                away_places, away_acts = ([pl0] if pl0 else []), []
            elif k == "wifi_home_enter" and away_start is not None:
                self._emit_outing(int(away_start["tsMs"]), ts, away_places, away_acts)
                away_start, away_places, away_acts = None, [], []
            elif k in ("geofence_enter", "place_note", "note", "other_wifi_enter"):
                self._handle_place_event(ev, ts, away_start, away_places)
            elif k == "activity" and away_start is not None:
                cn = _ACTIVITY_CN_MAP.get(str(ev.get("activity") or "").upper())
                if cn:
                    away_acts.append(cn)
        if away_start is not None:
            end_cap = min(self.e_ms, self.now_ms)
            if end_cap > max(int(away_start["tsMs"]), self.s_ms) + 60_000:
                self._emit_outing(int(away_start["tsMs"]), end_cap, away_places, away_acts, ongoing=True)

    def add_breathing_and_hr_alerts(self) -> None:
        for mr in self.store.list_mindfulness_sessions(self.config.device_id, since_ms=self.s_ms - 3600_000, limit=100):
            st, en = int(mr["start_ts_ms"]), int(mr["end_ts_ms"])
            if en <= self.s_ms or st >= self.e_ms:
                continue
            dur_sec = max(1, int(mr.get("duration_sec") or ((en - st) // 1000)))
            hr_b, hr_a = mr.get("hr_before"), mr.get("hr_after")
            dur_txt = f"{dur_sec // 60}分{dur_sec % 60}秒" if dur_sec >= 60 else f"{dur_sec}秒"
            hr_txt = f" · 心率 {hr_b}→{hr_a}" if (hr_b and hr_a) else ""
            self.add_seg(
                max(st, self.s_ms),
                min(en, self.e_ms),
                "breathing",
                f"呼吸放松 ({dur_txt}{hr_txt})",
                source=str(mr.get("source") or "band_breathing"),
                extra={"hrBefore": hr_b, "hrAfter": hr_a},
            )

        for al in _load_hr_alerts_window(self.config.data_dir, self.s_ms, self.e_ms):
            st, en = max(int(al["startTsMs"]), self.s_ms), min(int(al["endTsMs"]), self.e_ms)
            thr, peak = int(al.get("thresholdBpm") or 0), al.get("maxHr")
            if al.get("alertKind") == "high_hr":
                detail = f">{thr}" if thr else ""
                if peak:
                    detail = f"{detail} · 峰值 {peak} bpm".strip(" ·")
                title = f"高心率警报 ({detail})" if detail else "高心率警报"
            else:
                title = f"心率异常警报 ({peak} bpm)" if peak else "心率异常警报"
            seg = self.add_seg(st, en, "hr_alert", title, source="band_hr_alert", extra={"thresholdBpm": thr or None})
            if seg is not None:
                if al.get("avgHr") is not None:
                    seg["avgHr"] = al["avgHr"]
                if peak is not None:
                    seg["maxHr"] = peak

    def add_standalone_meals(self) -> None:
        for idx, mc in enumerate(self.meal_clusters):
            if idx in self.consumed_meal_idx:
                continue
            name_part = f" · {mc['nameSummary']}" if mc["nameSummary"] else ""
            title = f"{mc['slot']}{name_part} ({mc['kcal']} kcal)"
            self.add_seg(
                mc["startTsMs"],
                mc["endTsMs"],
                "meal",
                title,
                source="nutrition_tracker",
                extra={"kcal": mc["kcal"], "mealCount": mc["itemCount"]},
            )

    def add_auto_workouts(self, resolve_hrr_fn: Any, extract_phone_fn: Any, detect_auto_fn: Any) -> None:
        auto_blockers = list(self.pre_day_workout_blocks) + self._ranges_for(
            "sleep_main", "sleep_nap", "workout", "hr_alert", "breathing", "driving"
        )
        rhr_bpm, hr_max_bpm = resolve_hrr_fn(
            self.store,
            self.config.device_id,
            fallback_rhr=self.rhr_raw,
            default_hr_max=getattr(self.config, "user_hr_max", 190),
        )
        self.rhr_base = int(round(rhr_bpm))
        phone_act_ivs = extract_phone_fn(self.mob_events, end_cap_ms=min(self.e_ms, self.now_ms))
        seg_workout_ends = [int(seg["endTsMs"]) for seg in self.segments if seg["kind"] == "workout"]
        workout_ends_ms = sorted(set(self.timeline_workout_ends_ms + seg_workout_ends))
        pre_act_rows, _ = self.store.get_activity_window(
            self.config.device_id, max(0, self.s_ms - 2 * 3600_000), max(0, self.s_ms - 1)
        )
        for aw in detect_auto_fn(
            list(pre_act_rows) + list(self.act_rows),
            blocked_ranges=auto_blockers,
            post_workout_ends_ms=workout_ends_ms,
            phone_activity_intervals=phone_act_ivs,
            rhr_bpm=rhr_bpm,
            hr_max_bpm=hr_max_bpm,
            now_ms=self.now_ms,
            settled_only=False,
        ):
            aw_st, aw_en = int(aw["startTsMs"]), int(aw["endTsMs"])
            if aw_en <= self.s_ms or aw_st >= self.e_ms:
                continue
            self.add_seg(
                max(aw_st, self.s_ms),
                min(aw_en, self.e_ms),
                "workout",
                str(aw["title"]),
                source="auto_detected",
                extra={
                    "autoDetected": True,
                    "exerciseType": aw["exerciseType"],
                    "distanceM": aw.get("distanceM"),
                    "avgHrrPct": aw.get("avgHrrPct"),
                    "peakHrrPct": aw.get("peakHrrPct"),
                },
            )

    def add_walk_segments(self) -> None:
        walk_blockers = self._ranges_for("outing", "driving", "sleep_main", "sleep_nap", "workout")
        for w_start, w_end, w_steps in _iter_step_bursts(self.act_rows, min_step_per_min=15):
            dur_m = max(1, int(round((w_end - w_start) / 60_000.0)))
            mid = (w_start + w_end) // 2
            is_walk = w_steps >= 120 or (w_steps >= 80 and dur_m >= 3)
            if is_walk and not any(ba <= mid <= bb for ba, bb in walk_blockers):
                self.add_seg(w_start, w_end, "walk", f"步行活动 ({w_steps}步)", source="band_steps")

    def _add_focus_breaks(self, recorded_centers: list[int]) -> None:
        focus_raw = read_json_dict(self.config.data_dir / "focus_state.json")
        bh = focus_raw.get("breakHistory")
        f_breaks = [x for x in bh if isinstance(x, dict)] if isinstance(bh, list) else []
        last_f_ts = float(focus_raw.get("lastBreakTs") or 0.0)
        if last_f_ts > 1_700_000_000 and not any(abs(float(x.get("ts") or 0.0) - last_f_ts) < 60.0 for x in f_breaks):
            f_breaks.append(
                {
                    "ts": last_f_ts,
                    "durationSec": 120,
                    "activeScore": int(focus_raw.get("lastBreakScore") or 0),
                    "walkSteps": int(focus_raw.get("lastBreakWalkSteps") or 0),
                    "stepAudit": str(focus_raw.get("lastBreakStepAudit") or ""),
                }
            )
        for fb in f_breaks:
            end_ts = float(fb.get("ts") or 0.0)
            if end_ts <= 1_700_000_000:
                continue
            b_en_ms = int(round(end_ts * 1000))
            b_st_ms = b_en_ms - max(60, int(fb.get("durationSec") or 120)) * 1000
            if b_en_ms <= self.s_ms or b_st_ms >= self.e_ms:
                continue
            band_steps = sum(
                int(r.get("steps") or 0)
                for r in self.act_rows
                if (b_st_ms - 60_000) <= int(r.get("ts_ms") or 0) <= (b_en_ms + 120_000)
            )
            sc = int(fb.get("activeScore") or 0)
            eff_steps = max(int(fb.get("walkSteps") or 0), band_steps)
            bits = ([f"活动度{sc}%"] if sc > 0 else []) + ([f"{eff_steps}步"] if eff_steps > 0 else [])
            audit_s = str(fb.get("stepAudit") or "").strip()
            if audit_s and not bits:
                bits.append(audit_s)
            lbl = f"起身拉伸 ({' · '.join(bits)})" if bits else "起身拉伸 (2分钟)"
            self.add_seg(
                max(self.s_ms, b_st_ms),
                min(self.e_ms, b_en_ms),
                "desk_break",
                lbl,
                place="书房",
                source="focus_break",
                extra={"activeScore": sc or None, "steps": eff_steps or None},
            )
            recorded_centers.append((b_st_ms + b_en_ms) // 2)

    def _add_coach_breaks(self, recorded_centers: list[int], non_desk_blockers: list[tuple[int, int]]) -> None:
        coach_raw = read_json_dict(self.config.data_dir / "desk_coach_state.json")
        bl = coach_raw.get("breakLog")
        c_breaks: list[tuple[float, str]] = (
            [
                (float(item["ts"]), str(item.get("source") or ""))
                for item in bl
                if isinstance(item, dict) and float(item.get("ts") or 0.0) > 1_700_000_000
            ]
            if isinstance(bl, list)
            else []
        )
        last_c_ts = float(coach_raw.get("lastBreakTs") or 0.0)
        if last_c_ts > 1_700_000_000 and not any(abs(t - last_c_ts) < 60.0 for t, _ in c_breaks):
            c_breaks.append((last_c_ts, "manual"))
        for c_ts, c_src in c_breaks:
            b_en_ms = int(round(c_ts * 1000))
            b_st_ms = b_en_ms - 120_000
            mid = (b_st_ms + b_en_ms) // 2
            if b_en_ms <= self.s_ms or b_st_ms >= self.e_ms:
                continue
            if any(ba <= mid <= bb for ba, bb in non_desk_blockers):
                continue
            if any(abs(mid - prev) <= 4 * 60_000 for prev in recorded_centers):
                continue
            band_steps = sum(
                int(r.get("steps") or 0)
                for r in self.act_rows
                if (b_st_ms - 180_000) <= int(r.get("ts_ms") or 0) <= (b_en_ms + 180_000)
            )
            if c_src == "pc_away_break" and band_steps < 15:
                continue
            lbl = f"久坐起身活动 ({band_steps}步)" if band_steps >= 15 else "久坐起身活动 (已打卡)"
            self.add_seg(
                max(self.s_ms, b_st_ms),
                min(self.e_ms, b_en_ms),
                "desk_break",
                lbl,
                place="书房",
                source="desk_coach",
                extra={"steps": band_steps} if band_steps >= 15 else None,
            )
            recorded_centers.append(mid)

    def add_desk_breaks_and_work(self) -> None:
        recorded_centers: list[int] = []
        non_desk_blockers = self._ranges_for("sleep_main", "sleep_nap", "outing", "driving", "workout", "breathing")
        self._add_focus_breaks(recorded_centers)
        self._add_coach_breaks(recorded_centers, non_desk_blockers)

        if self.raw_pc_blocks:
            db_blockers = [
                (a - 120_000, b + 120_000)
                for a, b in self._ranges_for(
                    "sleep_main", "sleep_nap", "outing", "driving", "workout", "walk", "meal", "desk_break", "breathing"
                )
            ]
            for d_start, d_end, d_steps in _iter_step_bursts(self.act_rows, min_step_per_min=10):
                mid = (d_start + d_end) // 2
                in_pc = any((pa - 120_000) <= mid <= (pb + 120_000) for pa, pb in self.raw_pc_blocks)
                if d_steps >= 20 and in_pc and not any(ba <= mid <= bb for ba, bb in db_blockers):
                    self.add_seg(
                        d_start,
                        d_end,
                        "desk_break",
                        f"久坐起身活动 ({d_steps}步)",
                        place="书房",
                        source="band_steps+pc",
                        extra={"steps": d_steps},
                    )

        higher_priority = [(seg["startTsMs"], seg["endTsMs"]) for seg in self.segments]
        for b_a, b_b in self.raw_pc_blocks:
            for sl_a, sl_b in _subtract_intervals((b_a, b_b), higher_priority, min_len_ms=5 * 60_000):
                self.add_seg(sl_a, sl_b, "desk_work", "书房办公", place="书房", source="pc_heartbeat+band")

    def _hr_values_in(self, ranges: list[tuple[int, int]], *, zero_steps_only: bool = False) -> list[float]:
        if not ranges:
            return []
        return [
            float(r["heart_rate"])
            for r in self.act_rows
            if r.get("heart_rate")
            and int(r["heart_rate"]) > 0
            and (not zero_steps_only or int(r.get("steps") or 0) == 0)
            and int(r.get("is_worn") if r.get("is_worn") is not None else 1) != 0
            and any(a <= int(r.get("ts_ms") or 0) < b for a, b in ranges)
        ]

    def _compute_bed_hr_ceilings(self) -> tuple[float, float, float]:
        main_sleep_ranges = self._ranges_for("sleep_main")
        sleep_hrs = self._hr_values_in(main_sleep_ranges or self._ranges_for("sleep_nap"))
        desk_hrs = self._hr_values_in(self._ranges_for("desk_work"), zero_steps_only=True)
        rhr_anchor = float(self.rhr_base)
        if len(sleep_hrs) >= 15:
            max_sleep_ref = rhr_anchor + (10.0 if main_sleep_ranges else 8.0)
            sleep_hr_ref = min(_median_float(sleep_hrs), max_sleep_ref)
        else:
            sleep_hr_ref = rhr_anchor + 4.0
        desk_hr_ref = _median_float(desk_hrs) if len(desk_hrs) >= 10 else None
        upper_cap = min(88.0, max(80.0, rhr_anchor + 22.0))
        if desk_hr_ref is not None:
            desk_ceil = min(desk_hr_ref - 5.0, sleep_hr_ref + 0.60 * (desk_hr_ref - sleep_hr_ref))
            bed_hr_ceil = max(sleep_hr_ref + 4.0, desk_ceil)
        else:
            bed_hr_ceil = sleep_hr_ref + 9.5
        bed_hr_ceil = max(62.0, min(upper_cap, bed_hr_ceil))
        elevated_ceil = max(bed_hr_ceil, min(upper_cap, sleep_hr_ref + 13.0))
        return sleep_hr_ref, bed_hr_ceil, elevated_ceil

    def _collect_bed_runs(
        self, bed_blockers: list[tuple[int, int]], elevated_bed_hr_ceil: float
    ) -> list[list[dict[str, Any]]]:
        bed_runs: list[list[dict[str, Any]]] = []
        cur_bed: list[dict[str, Any]] = []
        gap_steps = 0
        for r in self.act_rows:
            ts_m = int(r.get("ts_ms") or 0)
            if any(a <= ts_m < b for a, b in bed_blockers):
                if cur_bed:
                    bed_runs.append(cur_bed)
                    cur_bed = []
                gap_steps = 0
                continue
            worn_m = int(r.get("is_worn") if r.get("is_worn") is not None else 1)
            hr_m = int(r.get("heart_rate") or 0)
            st_m = int(r.get("steps") or 0)
            is_cand = (
                worn_m != 0
                and 35 <= hr_m <= (elevated_bed_hr_ceil + 4.0)
                and st_m <= 5
                and int(r.get("raw_intensity") or 0) <= 2
            )
            if is_cand:
                if cur_bed:
                    prev_ts = int(cur_bed[-1]["ts_ms"])
                    blocked_gap = any(ba < ts_m and bb > prev_ts + 60_000 for ba, bb in bed_blockers)
                    if (ts_m - prev_ts) > 3 * 60_000 or blocked_gap or gap_steps >= 15:
                        bed_runs.append(cur_bed)
                        cur_bed = []
                cur_bed.append(r)
                gap_steps = 0
            elif cur_bed:
                gap_steps += st_m
                if gap_steps >= 15 or (ts_m - int(cur_bed[-1]["ts_ms"])) > 3 * 60_000:
                    bed_runs.append(cur_bed)
                    cur_bed = []
                    gap_steps = 0
        if cur_bed:
            bed_runs.append(cur_bed)
        return bed_runs

    def _classify_bed_label(
        self,
        avg_hr_i: int,
        med_hr: float,
        int_pos_ratio: float,
        sleep_hr_ref: float,
        screen_flags: list[bool] | None,
        dur_m: int,
    ) -> tuple[str, str, dict[str, Any]]:
        if screen_flags is not None:
            scr_min = min(dur_m, sum(1 for f in screen_flags if f))
            scr_ratio = scr_min / float(max(1, len(screen_flags)))
            if scr_ratio >= 0.35 and scr_min >= 8:
                sub_kind, title = "bed_phone", f"卧床刷手机 (均心率 {avg_hr_i} · 亮屏 {scr_min}分)"
            elif scr_ratio <= 0.15 and int_pos_ratio <= 0.20:
                sub_kind, title = "bed_quiet", f"闭目静休 (均心率 {avg_hr_i})"
            else:
                sub_kind = "bed_rest"
                title = (
                    f"卧床休息 (均心率 {avg_hr_i} · 亮屏 {scr_min}分)"
                    if scr_min > 0
                    else f"卧床休息 (均心率 {avg_hr_i})"
                )
            return (
                title,
                "band_hr+phone_screen",
                {
                    "restSubKind": sub_kind,
                    "phoneScreenMin": scr_min,
                    "wristActivePct": round(int_pos_ratio * 100.0, 1),
                },
            )
        if int_pos_ratio <= 0.10 and med_hr <= (sleep_hr_ref + 8.0):
            sub_kind, title = "bed_quiet", f"卧床静休 (均心率 {avg_hr_i})"
        else:
            sub_kind, title = "bed_rest", f"卧床休息 (均心率 {avg_hr_i})"
        return title, "band_hr+motion", {"restSubKind": sub_kind, "wristActivePct": round(int_pos_ratio * 100.0, 1)}

    def _emit_bed_slice(
        self,
        sub_rows: list[dict[str, Any]],
        *,
        screen_flags: list[bool] | None,
        bed_blockers: list[tuple[int, int]],
        sleep_and_breath_ranges: list[tuple[int, int]],
        awake_anchor_ranges: list[tuple[int, int]],
        sleep_hr_ref: float,
        bed_hr_ceil: float,
        elevated_bed_hr_ceil: float,
    ) -> None:
        if len(sub_rows) < 12:
            return
        a_ms = int(sub_rows[0]["ts_ms"])
        b_ms = min(self.e_ms, int(sub_rows[-1]["ts_ms"]) + 60_000)
        for ba, _bb in bed_blockers:
            if a_ms < ba < b_ms:
                b_ms = ba
        if screen_flags is not None:
            screen_flags = [f for r, f in zip(sub_rows, screen_flags, strict=True) if int(r.get("ts_ms") or 0) < b_ms]
        dur_m = max(1, int(round((b_ms - a_ms) / 60_000.0)))
        full_win = [x for x in self.act_rows if a_ms <= int(x.get("ts_ms") or 0) < b_ms]
        if dur_m < 12 or not full_win:
            return
        hrs = [float(x["heart_rate"]) for x in full_win if x.get("heart_rate") and int(x["heart_rate"]) > 0]
        if len(hrs) < 10:
            return
        med_hr = _median_float(hrs)
        tot_steps = sum(int(x.get("steps") or 0) for x in full_win)
        zero_ratio = sum(1 for x in full_win if int(x.get("steps") or 0) == 0) / float(len(full_win))
        intens = [int(x.get("raw_intensity") or 0) for x in full_win]
        mean_int = sum(intens) / float(len(intens))
        step_cap = min(40, max(15, dur_m // 3))
        if zero_ratio < 0.88 or tot_steps > step_cap or mean_int > 0.55:
            return
        a_loc = datetime.fromtimestamp(a_ms / 1000.0, tz=self.tz)
        near_sleep = any(
            (a_ms - 30 * 60_000) <= bb and (b_ms + 30 * 60_000) >= ba for ba, bb in sleep_and_breath_ranges
        )
        near_awake = any(
            (a_ms - 15 * 60_000) <= bb and (b_ms + 15 * 60_000) >= ba for ba, bb in awake_anchor_ranges
        )
        strong_still = dur_m >= 15 and zero_ratio >= 0.92 and tot_steps <= 10 and mean_int <= 0.35
        corroborated = strong_still and (near_sleep or ((a_loc.hour >= 20 or a_loc.hour < 7) and not near_awake))
        if med_hr > (elevated_bed_hr_ceil if corroborated else bed_hr_ceil):
            return
        int_pos_ratio = sum(1 for v in intens if v > 0) / float(len(intens))
        avg_hr_i = int(round(sum(hrs) / float(len(hrs))))
        title, src, extra = self._classify_bed_label(avg_hr_i, med_hr, int_pos_ratio, sleep_hr_ref, screen_flags, dur_m)
        self.add_seg(a_ms, b_ms, "bed_rest", title, place="家", source=src, extra=extra)

    def add_bed_rest_segments(self) -> None:
        sleep_and_breath = self._ranges_for("sleep_main", "sleep_nap", "breathing")
        awake_anchors = self._ranges_for("desk_work", "meal")
        sleep_hr_ref, bed_hr_ceil, elevated_ceil = self._compute_bed_hr_ceilings()
        screen_events = _load_mobile_events_window(
            self.config.data_dir, self.s_ms - 12 * 3600_000, self.e_ms + 4 * 3600_000
        )
        screen_intervals, has_screen = _extract_screen_intervals(screen_events, self.s_ms, self.e_ms, self.now_ms)
        bed_blockers = [(seg["startTsMs"], seg["endTsMs"]) for seg in self.segments]
        bed_blockers.extend((ts - 60_000, ts + 2 * 60_000) for ts in self.active_pc_ts_ms)
        bed_runs = self._collect_bed_runs(bed_blockers, elevated_ceil)

        for run in bed_runs:
            if len(run) < 12:
                continue
            emit_kw = {
                "bed_blockers": bed_blockers,
                "sleep_and_breath_ranges": sleep_and_breath,
                "awake_anchor_ranges": awake_anchors,
                "sleep_hr_ref": sleep_hr_ref,
                "bed_hr_ceil": bed_hr_ceil,
                "elevated_bed_hr_ceil": elevated_ceil,
            }
            if not has_screen:
                self._emit_bed_slice(run, screen_flags=None, **emit_kw)
                continue
            raw_flags = [
                any(
                    min(int(x["ts_ms"]) + 60_000, sb) - max(int(x["ts_ms"]), sa) >= 20_000
                    for sa, sb in screen_intervals
                )
                for x in run
            ]
            for lo, hi in _smooth_and_split_screen_flags(raw_flags):
                self._emit_bed_slice(run[lo:hi], screen_flags=raw_flags[lo:hi], **emit_kw)

    def _resolve_band_steps(self, total_steps: int) -> int:
        band_steps = total_steps
        try:
            with self.store.connect() as conn:
                drow = conn.execute(
                    "SELECT steps FROM daily_summaries WHERE device_id = ? AND day_date = ?",
                    (self.config.device_id, self.day_str),
                ).fetchone()
                if drow and drow["steps"] is not None:
                    band_steps = max(total_steps, int(drow["steps"]))
        except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
            logger.debug("Skipping daily_summaries step lookup for %s: %s", self.day_str, exc)
        return band_steps

    def _resolve_hydration(self) -> dict[str, Any]:
        today_str = self.now_local.strftime("%Y-%m-%d")
        water_cnt = water_ml = water_daily_cnt = water_daily_ml = 0
        water_target = 8
        sleep_cycle_meta: dict[str, Any] | None = None
        try:
            for wd in load_water_daily_summary(self.config.data_dir, tz=self.tz, days=7):
                if wd.get("dayDate") == self.day_str:
                    water_daily_cnt = int(wd.get("count") or 0)
                    water_daily_ml = int(wd.get("volumeMl") or 0)
                    break
            if self.day_str == today_str:
                cyc = resolve_sleep_cycle(self.store, self.config, today_str=today_str)
                sleep_cycle_meta = {
                    "key": cyc.get("key"),
                    "anchorLabel": cyc.get("anchorLabel"),
                    "mode": cyc.get("mode"),
                }
                ws = sync_water_state_cycle(self.config.data_dir, str(cyc.get("key") or ""), tz=self.tz)
                water_target = max(1, int(ws.get("target") or 8))
                water_cnt = int(ws.get("count") or 0)
                water_ml = water_cnt * 250
            else:
                ws = load_water_state(self.config.data_dir, "")
                if ws and int(ws.get("target") or 0) > 0:
                    water_target = int(ws["target"])
                water_cnt, water_ml = water_daily_cnt, water_daily_ml
        except (OSError, sqlite3.Error, json.JSONDecodeError, ValueError, TypeError, KeyError) as exc:
            logger.debug("Skipping hydration enrichment in timeline for %s: %s", self.day_str, exc)
        return {
            "waterCount": water_cnt,
            "waterTarget": water_target,
            "waterMl": water_ml,
            "waterDailyCount": water_daily_cnt,
            "waterDailyMl": water_daily_ml,
            "sleepCycle": sleep_cycle_meta,
        }

    def _resolve_live_vitals(self, load_host_fn: Any) -> dict[str, Any]:
        latest_hr: int | None = None
        latest_spo2: int | None = None
        latest_stress: int | None = None
        for r in reversed(self.act_rows):
            if latest_hr is None and r.get("heart_rate") and int(r["heart_rate"]) > 0:
                latest_hr = int(r["heart_rate"])
            if latest_spo2 is None and r.get("spo2") and 50 <= int(r["spo2"]) <= 100:
                latest_spo2 = int(r["spo2"])
            if latest_stress is None and r.get("stress") and 0 < int(r["stress"]) < 100:
                latest_stress = int(r["stress"])
            if latest_hr is not None and latest_spo2 is not None and latest_stress is not None:
                break
        sleep_hrv = next(
            (int(s["hrvAvg"]) for s in self.segments if s["kind"] in ("sleep_main", "sleep_nap") and s.get("hrvAvg")),
            None,
        )
        if sleep_hrv is None:
            try:
                sleep_hrv = self.store.get_day_sleep_hrv_avg(self.config.device_id, self.day_str)
            except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
                logger.debug("Skipping sleep HRV lookup in timeline for %s: %s", self.day_str, exc)
        mob_host = load_host_fn(self.config.data_dir) or {}
        return {
            "hr": latest_hr,
            "spo2": latest_spo2,
            "stress": latest_stress,
            "sleepHrv": sleep_hrv,
            "battery": mob_host.get("battery"),
            "connected": bool(mob_host.get("connected")) and bool(mob_host.get("fresh")),
        }

    def finalize(self, load_host_fn: Any) -> dict[str, Any]:
        self.segments.sort(key=lambda s: (s["startTsMs"], s["endTsMs"]))
        total_steps = sum(int(r.get("steps") or 0) for r in self.act_rows)
        band_steps = self._resolve_band_steps(total_steps)
        hydration = self._resolve_hydration()

        def _sum_min(*kinds: str) -> int:
            return sum(int(s["durationMin"]) for s in self.segments if s["kind"] in kinds)

        summary = {
            "sleepMin": _sum_min("sleep_main", "sleep_nap"),
            "deskWorkMin": _sum_min("desk_work"),
            "deskBreakCount": sum(1 for s in self.segments if s["kind"] == "desk_break"),
            "deskBreakMin": _sum_min("desk_break"),
            "deskBreakSteps": sum(int(s.get("steps") or 0) for s in self.segments if s["kind"] == "desk_break"),
            "outingMin": _sum_min("outing"),
            "drivingMin": _sum_min("driving"),
            "walkMin": _sum_min("walk"),
            "walkSteps": sum(int(s["steps"]) for s in self.segments if s["kind"] == "walk"),
            "workoutMin": _sum_min("workout"),
            "bedRestMin": _sum_min("bed_rest"),
            "bedPhoneMin": sum(int(s.get("phoneScreenMin") or 0) for s in self.segments if s["kind"] == "bed_rest"),
            "breathingMin": _sum_min("breathing"),
            "hrAlertCount": sum(1 for s in self.segments if s["kind"] == "hr_alert"),
            "mealCount": len(self.meal_clusters),
            "intakeKcal": sum(int(m["kcal"]) for m in self.meal_clusters),
            **hydration,
            "bandSteps": band_steps,
        }
        return {
            "ok": True,
            "date": self.day_str,
            "totalSteps": total_steps,
            "bandSteps": band_steps,
            "segmentCount": len(self.segments),
            "summary": summary,
            "live": self._resolve_live_vitals(load_host_fn),
            "segments": self.segments,
        }


def build_day_activity_timeline(
    store: HealthRawStore,
    config: Config,
    *,
    date_str: str = "",
) -> dict[str, Any]:
    """Fuse 7 data sources into a non-overlapping, human-readable all-day personal behavior timeline."""
    from . import mobile_bridge as mb

    tz = config.tzinfo
    now_local = datetime.now(tz)
    day_str = (date_str or "").strip() or now_local.strftime("%Y-%m-%d")
    day_start = datetime.strptime(day_str, "%Y-%m-%d").replace(tzinfo=tz)
    s_ms = int(day_start.timestamp() * 1000)
    e_ms = int((day_start + timedelta(days=1)).timestamp() * 1000)

    b = _DayTimelineBuilder(store, config, day_str=day_str, now_local=now_local, s_ms=s_ms, e_ms=e_ms)
    b.load_meals(mb.fetch_health_connect_nutrition_bundle)
    b.add_sleep_segments()
    b.add_driving_segments()
    b.add_workout_segments(mb.load_workouts_for_export)
    b.add_outing_segments()
    b.add_breathing_and_hr_alerts()
    b.add_standalone_meals()
    b.add_auto_workouts(
        mb.resolve_personal_hrr_baseline,
        mb.extract_phone_activity_intervals,
        mb.detect_auto_workouts,
    )
    b.add_walk_segments()
    b.add_desk_breaks_and_work()
    b.add_bed_rest_segments()
    return b.finalize(mb.load_mobile_host_state)
