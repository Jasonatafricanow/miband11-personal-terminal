"""Idempotent webhook pushers for nutrition-tracker-mcp and optional Statebar."""

from __future__ import annotations

import hashlib
import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .aggregator import DailyHealthRecord, aggregate_day
from .config import Config
from .raw_store import HealthRawStore

NUTRITION_TARGET = "nutrition_webhook"
MAX_BATCH_EVENTS = 30  # nutrition-tracker-mcp enforces 1..30 events per POST


@dataclass(frozen=True)
class PushSummary:
    target: str
    considered_days: int
    skipped_unchanged: int
    skipped_empty: int
    pushed_ok: int
    pushed_failed: int
    dry_run: bool
    details: list[dict[str, Any]]


def _post_json(url: str, token: str, payload: dict[str, Any], timeout: float = 15.0) -> tuple[int, Any]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Accept": "application/json",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            try:
                parsed = json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                parsed = {"raw": raw}
            return int(resp.status), parsed
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(raw) if raw else {"error": str(err)}
        except json.JSONDecodeError:
            parsed = {"error": raw or str(err)}
        return int(err.code), parsed
    except urllib.error.URLError as err:
        return 0, {"error": str(err.reason)}


def push_days_to_nutrition(
    store: HealthRawStore,
    config: Config,
    *,
    dates: list[str] | None = None,
    since: str | None = None,
    force: bool = False,
    dry_run: bool = False,
    now_dt: datetime | None = None,
) -> PushSummary:
    """Aggregate days from HealthRawStore and push changed days to nutrition-tracker-mcp."""
    target_dates = dates if dates is not None else store.list_all_dates(device_id=config.device_id, since=since)
    pending: list[tuple[DailyHealthRecord, dict[str, Any], str]] = []
    skipped_unchanged = 0
    skipped_empty = 0

    for day in target_dates:
        rec = aggregate_day(store, day, device_id=config.device_id, tz=config.tzinfo, now_dt=now_dt)
        built = rec.to_nutrition_event(source_prefix=config.nutrition_source)
        if built is None:
            skipped_empty += 1
            continue
        event, payload_hash = built
        # Attach native Mi Band 11 Sleep HRV (RMSSD, ms) when available so Nutrition computes readinessScore & CNS status
        hrv_avg = store.get_day_sleep_hrv_avg(config.device_id, day)
        if hrv_avg is not None and 1 <= hrv_avg <= 250:
            event = dict(event)
            event["hrvMs"] = int(hrv_avg)
            event["hrvMetric"] = "RMSSD"
            metrics_for_hash = {k: v for k, v in event.items() if k not in ("sourceEventId", "measuredAt")}
            canonical = json.dumps(
                {"date": day, "metrics": metrics_for_hash},
                sort_keys=True,
                separators=(",", ":"),
            )
            payload_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
            event["sourceEventId"] = f"{config.nutrition_source}:{day}:{payload_hash[:12]}"
        if not force and store.has_pushed_payload(NUTRITION_TARGET, day, payload_hash):
            skipped_unchanged += 1
            continue
        pending.append((rec, event, payload_hash))

    details: list[dict[str, Any]] = []
    if dry_run:
        for rec, event, payload_hash in pending:
            details.append({"date": rec.day_date, "event": event, "payloadHash": payload_hash, "dryRun": True})
        return PushSummary(
            target=NUTRITION_TARGET,
            considered_days=len(target_dates),
            skipped_unchanged=skipped_unchanged,
            skipped_empty=skipped_empty,
            pushed_ok=0,
            pushed_failed=0,
            dry_run=True,
            details=details,
        )

    if not config.nutrition_push_enabled:
        return PushSummary(
            target=NUTRITION_TARGET,
            considered_days=len(target_dates),
            skipped_unchanged=skipped_unchanged,
            skipped_empty=skipped_empty,
            pushed_ok=0,
            pushed_failed=0,
            dry_run=False,
            details=[{"skipped": "NUTRITION_PUSH_ENABLED is false"}],
        )

    pushed_ok = 0
    pushed_failed = 0

    for i in range(0, len(pending), MAX_BATCH_EVENTS):
        chunk = pending[i : i + MAX_BATCH_EVENTS]
        body = {
            "memberId": config.nutrition_member_id,
            "source": config.nutrition_source,
            "events": [ev for _, ev, _ in chunk],
        }
        status, resp = _post_json(config.nutrition_webhook_url, config.nutrition_webhook_token, body)
        per_item = resp.get("results") if isinstance(resp, dict) else None

        for idx, (rec, ev, payload_hash) in enumerate(chunk):
            item_resp = per_item[idx] if (isinstance(per_item, list) and idx < len(per_item)) else resp
            item_ok = (
                200 <= status < 300
                and (not isinstance(item_resp, dict) or item_resp.get("ok", True) is True)
            )
            store.record_webhook_push(
                target=NUTRITION_TARGET,
                day_date=rec.day_date,
                source_event_id=ev["sourceEventId"],
                payload_hash=payload_hash,
                http_status=status if item_ok else (status if status >= 400 else 500),
                response_obj=item_resp,
            )
            if item_ok:
                pushed_ok += 1
            else:
                pushed_failed += 1
            details.append(
                {
                    "date": rec.day_date,
                    "sourceEventId": ev["sourceEventId"],
                    "status": status,
                    "ok": item_ok,
                    "response": item_resp,
                }
            )

    return PushSummary(
        target=NUTRITION_TARGET,
        considered_days=len(target_dates),
        skipped_unchanged=skipped_unchanged,
        skipped_empty=skipped_empty,
        pushed_ok=pushed_ok,
        pushed_failed=pushed_failed,
        dry_run=False,
        details=details,
    )
