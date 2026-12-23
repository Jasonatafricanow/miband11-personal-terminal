"""Long-term memory & live state bridges for MR-Mem TrueSpan v4.1.1 and Statebar-MCP.

Zero external dependencies (stdlib `urllib.request` only). Enforces:
1. Strict tenant & scope isolation (`user_id=health:owner`, `scope=health:wearable`) so
   wearable physiological telemetry never leaks into unrelated conversational memory.
2. Content-addressed idempotency (`request_id` / `event_id` + SQLite `webhook_pushes` ledger)
   so repeated sync cycles never create duplicate memory episodes.
3. Graceful degradation when downstream memory services are offline or unauthenticated.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import time
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from .aggregator import DailyHealthRecord, aggregate_day
from .config import Config
from .http_utils import http_json_request as _http_json
from .raw_store import HealthRawStore

logger = logging.getLogger("miband_sync.memory_bridge")

MRMEM_TARGET = "mrmem_v41"
STATEBAR_TARGET = "statebar_v1"


@dataclass(frozen=True)
class MemorySyncSummary:
    target: str
    considered_days: int
    skipped_unchanged: int
    skipped_empty: int
    pushed_ok: int
    pushed_failed: int
    dry_run: bool
    details: list[dict[str, Any]]


class MrMemClient:
    """HTTP client for MR-Mem TrueSpan v4.1.1 (`/health`, `/v1/memory/add`, `/v1/memory/search`)."""

    def __init__(
        self,
        *,
        base_url: str,
        token: str = "",
        user_id: str = "health:owner",
        scope: str = "health:wearable",
        compile_profile: str = "work",
        timeout: float = 15.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token.strip()
        self.user_id = user_id.strip() or "health:owner"
        self.scope = scope.strip() or "health:wearable"
        self.compile_profile = compile_profile.strip() or "work"
        self.timeout = float(timeout)

    @classmethod
    def from_config(cls, config: Config, *, timeout: float = 15.0) -> MrMemClient:
        return cls(
            base_url=config.mrmem_url,
            token=config.mrmem_token,
            user_id=config.mrmem_user_id,
            scope=config.mrmem_scope,
            compile_profile=config.mrmem_compile_profile,
            timeout=timeout,
        )

    def health(self) -> dict[str, Any]:
        status, body = _http_json("GET", f"{self.base_url}/health", token=self.token, timeout=min(5.0, self.timeout))
        return {
            "ok": 200 <= status < 300 and isinstance(body, dict) and bool(body.get("healthy", body.get("status") == "ok")),
            "status": status,
            "data": body,
        }

    def add_episode(
        self,
        *,
        session_id: str,
        messages: list[dict[str, Any]],
        request_id: str,
        facets: list[str] | None = None,
        occurred_at_hint: str | None = None,
        source_kind: str = "tool_log",
        user_id: str | None = None,
        scope: str | None = None,
        compile_profile: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "user_id": (user_id or self.user_id).strip(),
            "scope": (scope or self.scope).strip(),
            "session_id": session_id,
            "request_id": request_id,
            "compile_profile": (compile_profile or self.compile_profile).strip(),
            "source_kind": source_kind,
            "messages": messages,
        }
        if facets:
            payload["facets"] = list(facets)
        if occurred_at_hint:
            payload["occurred_at_hint"] = occurred_at_hint

        status, body = _http_json(
            "POST",
            f"{self.base_url}/v1/memory/add",
            token=self.token,
            payload=payload,
            timeout=self.timeout,
        )
        ok = 200 <= status < 300 and isinstance(body, dict) and str(body.get("status") or "") in ("committed", "ok", "")
        return {
            "ok": ok,
            "status": status,
            "requestId": request_id,
            "userId": payload["user_id"],
            "scope": payload["scope"],
            "sessionId": session_id,
            "windowId": str(body.get("window_id") or "") if isinstance(body, dict) else "",
            "response": body,
        }

    def purge_session(
        self,
        *,
        session_id: str,
        user_id: str | None = None,
        scope: str | None = None,
        strict_retract_contaminated_sb: bool = True,
    ) -> dict[str, Any]:
        """Physically cascade-delete & zero a single committed session via `POST /v1/memory/purge`."""
        sid = str(session_id or "").strip()
        if not sid:
            return {"ok": False, "status": 400, "error": "session_id is required for purge"}
        payload: dict[str, Any] = {
            "user_id": (user_id or self.user_id).strip(),
            "scope": (scope or self.scope).strip(),
            "session_id": sid,
            "strict_retract_contaminated_sb": bool(strict_retract_contaminated_sb),
        }
        status, body = _http_json(
            "POST",
            f"{self.base_url}/v1/memory/purge",
            token=self.token,
            payload=payload,
            timeout=self.timeout,
        )
        ok = 200 <= status < 300 and isinstance(body, dict) and not body.get("error")
        return {
            "ok": ok,
            "status": status,
            "userId": payload["user_id"],
            "scope": payload["scope"],
            "sessionId": sid,
            "response": body,
        }

    def search(
        self,
        query: str,
        *,
        preset: str = "v4.1_interactive",
        include_spans: bool = True,
        include_standing: bool = True,
        time_from: str | None = None,
        time_to: str | None = None,
        filter_session_id: str | None = None,
        user_id: str | None = None,
        scope: str | None = None,
        limit: int | None = 8,
    ) -> dict[str, Any]:
        eff_scope = self.scope if scope is None else scope.strip()
        payload: dict[str, Any] = {
            "user_id": (user_id or self.user_id).strip(),
            "query": query,
            "preset": preset,
            "include_spans": include_spans,
            "include_standing": include_standing,
        }
        if eff_scope:
            payload["scope"] = eff_scope
        if time_from:
            payload["time_from"] = time_from
        if time_to:
            payload["time_to"] = time_to
        if filter_session_id:
            payload["filter_session_id"] = filter_session_id

        status, body = _http_json(
            "POST",
            f"{self.base_url}/v1/memory/search",
            token=self.token,
            payload=payload,
            timeout=self.timeout,
        )
        if not (200 <= status < 300 and isinstance(body, dict)):
            return {
                "ok": False,
                "status": status,
                "userId": payload["user_id"],
                "scope": eff_scope,
                "hits": [],
                "standing": [],
                "abstained": True,
                "error": body.get("error") if isinstance(body, dict) else str(body),
                "raw": body,
            }

        hits: list[dict[str, Any]] = []
        seen_texts: set[str] = set()

        def _append_hit(hit_id: str, kind: str, text: str, timestamp: str = "", meta: dict[str, Any] | None = None) -> None:
            clean = str(text or "").strip()
            if not clean or clean in seen_texts:
                return
            seen_texts.add(clean)
            hits.append(
                {
                    "id": hit_id,
                    "kind": kind,
                    "text": clean[:600],
                    "timestamp": str(timestamp or ""),
                    "metadata": meta or {},
                }
            )

        for idx, sb in enumerate(body.get("summaries") or []):
            if isinstance(sb, dict):
                _append_hit(
                    str(sb.get("global_id") or sb.get("id") or f"sb:{idx}"),
                    "summary",
                    str(sb.get("text") or ""),
                    str(sb.get("timestamp") or sb.get("occurred_at") or ""),
                    {"sessionId": sb.get("session_id"), "facets": sb.get("facets") or []},
                )
        for idx, sp in enumerate(body.get("spans") or []):
            if isinstance(sp, dict):
                _append_hit(
                    str(sp.get("span_id") or f"span:{idx}"),
                    "span",
                    str(sp.get("full_text") or sp.get("text") or ""),
                    str(sp.get("timestamp") or ""),
                    {"sessionId": sp.get("session_id"), "role": sp.get("role")},
                )
        if not hits:
            for idx, item in enumerate(body.get("data") or []):
                if isinstance(item, dict):
                    _append_hit(
                        str(item.get("id") or f"item:{idx}"),
                        str((item.get("metadata") or {}).get("kind") or "memory"),
                        str(item.get("text") or ""),
                        str(item.get("timestamp") or ""),
                        item.get("metadata") if isinstance(item.get("metadata"), dict) else {},
                    )

        standing: list[dict[str, Any]] = []
        for idx, st in enumerate(body.get("standing_blocks") or []):
            if isinstance(st, dict) and str(st.get("text") or "").strip():
                standing.append(
                    {
                        "id": str(st.get("global_id") or f"standing:{idx}"),
                        "text": str(st.get("text") or "").strip()[:400],
                        "facets": st.get("facets") or [],
                    }
                )

        out_hits = hits if (limit is None or limit <= 0) else hits[:limit]
        return {
            "ok": True,
            "status": status,
            "userId": payload["user_id"],
            "scope": eff_scope,
            "engineMode": body.get("engine_mode") or "truespan_v41",
            "retrievalMode": body.get("retrieval_mode") or "",
            "abstained": bool(body.get("abstained", False)),
            "hitCount": len(out_hits),
            "hits": out_hits,
            "standing": standing[:5],
        }


class StatebarClient:
    """HTTP client for Statebar-MCP REST transport (`/v1/health`, `/v1/observe`, `/v1/snapshot`, `/v1/state`)."""

    def __init__(
        self,
        *,
        observe_url: str,
        token: str = "",
        subject_id: str = "owner",
        timeout: float = 8.0,
    ) -> None:
        raw = observe_url.strip().rstrip("/")
        if raw.endswith("/v1/observe"):
            self.base_url = raw[: -len("/v1/observe")]
        elif raw.endswith("/v1"):
            self.base_url = raw[: -len("/v1")]
        else:
            self.base_url = raw
        self.observe_url = f"{self.base_url}/v1/observe"
        self.token = token.strip()
        self.subject_id = subject_id.strip() or "owner"
        self.timeout = float(timeout)

    @classmethod
    def from_config(cls, config: Config, *, timeout: float = 8.0) -> StatebarClient:
        return cls(
            observe_url=config.statebar_url,
            token=config.statebar_token,
            subject_id=config.statebar_subject_id,
            timeout=timeout,
        )

    def health(self) -> dict[str, Any]:
        status, body = _http_json(
            "GET",
            f"{self.base_url}/v1/health",
            token=self.token,
            timeout=min(4.0, self.timeout),
        )
        return {
            "ok": 200 <= status < 300 and isinstance(body, dict) and body.get("status") == "ok",
            "status": status,
            "data": body,
        }

    def observe(
        self,
        *,
        event_id: str,
        text: str,
        observed_at: str,
        session_id: str = "",
        platform: str = "miband11",
        subject_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "subject_id": (subject_id or self.subject_id).strip(),
            "event_id": event_id,
            "text": text,
            "observed_at": observed_at,
            "source": {
                "type": "health",
                "platform": platform,
                "session_id": session_id or f"miband:{event_id}",
                "message_id": event_id,
            },
        }
        status, body = _http_json(
            "POST",
            self.observe_url,
            token=self.token,
            payload=payload,
            timeout=self.timeout,
        )
        return {
            "ok": 200 <= status < 300,
            "status": status,
            "eventId": event_id,
            "subjectId": payload["subject_id"],
            "response": body,
        }

    def get_snapshot(self, *, query: str = "", subject_id: str | None = None) -> dict[str, Any]:
        sid = (subject_id or self.subject_id).strip()
        qs = urllib.parse.urlencode({"subject_id": sid, "query": query})
        status, body = _http_json(
            "GET",
            f"{self.base_url}/v1/snapshot?{qs}",
            token=self.token,
            timeout=self.timeout,
        )
        return {
            "ok": 200 <= status < 300 and isinstance(body, dict),
            "status": status,
            "subjectId": sid,
            "data": body if isinstance(body, dict) else {},
        }

    def get_state(
        self,
        *,
        category: str | None = None,
        key: str | None = None,
        subject_id: str | None = None,
    ) -> dict[str, Any]:
        sid = (subject_id or self.subject_id).strip()
        params: dict[str, str] = {"subject_id": sid}
        if category:
            params["category"] = category
        if key:
            params["key"] = key
        qs = urllib.parse.urlencode(params)
        status, body = _http_json(
            "GET",
            f"{self.base_url}/v1/state?{qs}",
            token=self.token,
            timeout=self.timeout,
        )
        states = body.get("states") if isinstance(body, dict) and isinstance(body.get("states"), list) else []
        return {
            "ok": 200 <= status < 300 and isinstance(body, dict),
            "status": status,
            "subjectId": sid,
            "states": states,
            "data": body if isinstance(body, dict) else {},
        }


def build_daily_memory_episode(
    store: HealthRawStore,
    config: Config,
    day_date: str,
    *,
    now_dt: datetime | None = None,
) -> tuple[dict[str, Any], str] | None:
    """Build a structured, content-addressed physiological digest for MR-Mem & Statebar."""
    rec: DailyHealthRecord = aggregate_day(
        store,
        day_date,
        device_id=config.device_id,
        tz=config.tzinfo,
        now_dt=now_dt,
    )
    hrv_avg = store.get_day_sleep_hrv_avg(config.device_id, day_date)

    # Also compute day HRV min/max & count if available
    hrv_min: int | None = None
    hrv_max: int | None = None
    hrv_count = 0
    try:
        y, m, d = (int(p) for p in day_date.split("-"))
        start_ms = int(datetime(y, m, d, 0, 0, 0, tzinfo=config.tzinfo).timestamp() * 1000)
        end_ms = start_ms + 86_400_000
        hrv_rows = [
            int(r["hrv_ms"])
            for r in store.list_hrv_samples(config.device_id, since_ms=start_ms - 1, limit=500)
            if start_ms <= int(r.get("ts_ms") or 0) < end_ms and int(r.get("hrv_ms") or 0) > 0
        ]
        if hrv_rows:
            hrv_count = len(hrv_rows)
            hrv_min = min(hrv_rows)
            hrv_max = max(hrv_rows)
            if hrv_avg is None:
                hrv_avg = int(round(sum(hrv_rows) / len(hrv_rows)))
    except (sqlite3.Error, ValueError, TypeError) as exc:
        logger.debug("Skipping per-day HRV min/max enrichment for %s: %s", day_date, exc)

    metrics: dict[str, Any] = {}
    parts: list[str] = []
    if rec.sleep_hours is not None:
        metrics["sleepHours"] = rec.sleep_hours
        sl_s = f"睡眠 {rec.sleep_hours:.1f}h"
        if rec.deep_sleep_pct is not None:
            metrics["deepSleepPct"] = rec.deep_sleep_pct
            sl_s += f"(深睡 {rec.deep_sleep_pct:.0f}%)"
        parts.append(sl_s)
    if hrv_avg is not None:
        metrics["sleepHrvMs"] = int(hrv_avg)
        hrv_s = f"睡眠 HRV(RMSSD) 均值 {hrv_avg}ms"
        if hrv_min is not None and hrv_max is not None:
            metrics["sleepHrvMinMs"] = hrv_min
            metrics["sleepHrvMaxMs"] = hrv_max
            hrv_s += f" (区间 {hrv_min}-{hrv_max}ms, n={hrv_count})"
        parts.append(hrv_s)
    if rec.rhr_bpm is not None:
        metrics["rhrBpm"] = rec.rhr_bpm
        parts.append(f"静息心率 {rec.rhr_bpm} bpm")
    if rec.spo2_min is not None:
        metrics["spo2Min"] = rec.spo2_min
        if rec.spo2_avg is not None:
            metrics["spo2Avg"] = rec.spo2_avg
        parts.append(f"血氧最低 {rec.spo2_min}%")
    if rec.stress_avg is not None:
        metrics["stressAvg"] = rec.stress_avg
        parts.append(f"日均压力 {rec.stress_avg:.0f}")
    if rec.steps is not None:
        metrics["steps"] = rec.steps
        parts.append(f"步数 {rec.steps}")
    if rec.active_kcal is not None:
        metrics["activeKcal"] = rec.active_kcal

    if not metrics:
        return None

    canonical = json.dumps(
        {"date": day_date, "device": config.device_id, "metrics": metrics},
        sort_keys=True,
        separators=(",", ":"),
    )
    payload_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    digest_text = f"[{day_date} 穿戴生理遥测摘要] " + "；".join(parts) + "。"
    episode = {
        "date": day_date,
        "measuredAt": rec.measured_at,
        "payloadHash": payload_hash,
        "requestId": f"miband11:digest:{day_date}:{payload_hash[:12]}",
        "sessionId": f"miband11-daily-{day_date}",
        "facets": ["wearable_telemetry", "physiological_baseline", "recovery"],
        "metrics": metrics,
        "text": digest_text,
        "messages": [
            {
                "role": "user",
                "content": digest_text,
                "timestamp": rec.measured_at,
            }
        ],
    }
    return episode, payload_hash


def sync_days_to_mrmem(
    store: HealthRawStore,
    config: Config,
    *,
    dates: list[str] | None = None,
    since: str | None = None,
    force: bool = False,
    dry_run: bool = False,
    allow_uncertified_direct: bool = False,
    now_dt: datetime | None = None,
    client: MrMemClient | None = None,
) -> MemorySyncSummary:
    """Idempotently ingest daily physiological telemetry digests into MR-Mem TrueSpan v4.1.1.

    By default (`config.mrmem_require_approval=True`), raw uncertified direct writes are blocked
    so production writes must go through the Action Record Proposal -> Auth Approval -> Commit
    governance pipeline (`memory_governance.py`).
    """
    target_dates = dates if dates is not None else store.list_all_dates(device_id=config.device_id, since=since)
    if config.mrmem_require_approval and not dry_run and not allow_uncertified_direct:
        return MemorySyncSummary(
            target=MRMEM_TARGET,
            considered_days=len(target_dates),
            skipped_unchanged=0,
            skipped_empty=0,
            pushed_ok=0,
            pushed_failed=0,
            dry_run=False,
            details=[
                {
                    "blocked": True,
                    "reason": "approval_required",
                    "message": (
                        "MRMEM_REQUIRE_APPROVAL is enabled: generate a daily Action Record proposal "
                        "and explicitly approve it before committing to MR-Mem."
                    ),
                }
            ],
        )
    pending: list[tuple[dict[str, Any], str]] = []
    skipped_unchanged = 0
    skipped_empty = 0

    for day in target_dates:
        built = build_daily_memory_episode(store, config, day, now_dt=now_dt)
        if built is None:
            skipped_empty += 1
            continue
        episode, payload_hash = built
        if not force and store.has_pushed_payload(MRMEM_TARGET, day, payload_hash):
            skipped_unchanged += 1
            continue
        pending.append((episode, payload_hash))

    details: list[dict[str, Any]] = []
    if dry_run:
        for ep, ph in pending:
            details.append({"date": ep["date"], "requestId": ep["requestId"], "payloadHash": ph, "text": ep["text"], "dryRun": True})
        return MemorySyncSummary(
            target=MRMEM_TARGET,
            considered_days=len(target_dates),
            skipped_unchanged=skipped_unchanged,
            skipped_empty=skipped_empty,
            pushed_ok=0,
            pushed_failed=0,
            dry_run=True,
            details=details,
        )

    if client is None and not config.mrmem_push_enabled:
        return MemorySyncSummary(
            target=MRMEM_TARGET,
            considered_days=len(target_dates),
            skipped_unchanged=skipped_unchanged,
            skipped_empty=skipped_empty,
            pushed_ok=0,
            pushed_failed=0,
            dry_run=False,
            details=[{"skipped": "MRMEM_PUSH_ENABLED is false"}],
        )

    mm = client or MrMemClient.from_config(config)
    pushed_ok = 0
    pushed_failed = 0
    for ep, ph in pending:
        res = mm.add_episode(
            session_id=ep["sessionId"],
            messages=ep["messages"],
            request_id=ep["requestId"],
            facets=ep["facets"],
            occurred_at_hint=ep["measuredAt"],
            source_kind="tool_log",
        )
        ok = bool(res.get("ok"))
        status = int(res.get("status") or 0)
        store.record_webhook_push(
            target=MRMEM_TARGET,
            day_date=ep["date"],
            source_event_id=ep["requestId"],
            payload_hash=ph,
            http_status=status if ok else (status if status >= 400 else 500),
            response_obj=res.get("response"),
        )
        if ok:
            pushed_ok += 1
        else:
            pushed_failed += 1
        details.append({"date": ep["date"], "requestId": ep["requestId"], "ok": ok, "status": status, "response": res.get("response")})

    return MemorySyncSummary(
        target=MRMEM_TARGET,
        considered_days=len(target_dates),
        skipped_unchanged=skipped_unchanged,
        skipped_empty=skipped_empty,
        pushed_ok=pushed_ok,
        pushed_failed=pushed_failed,
        dry_run=False,
        details=details,
    )


def sync_days_to_statebar(
    store: HealthRawStore,
    config: Config,
    *,
    dates: list[str] | None = None,
    since: str | None = None,
    force: bool = False,
    dry_run: bool = False,
    now_dt: datetime | None = None,
    client: StatebarClient | None = None,
) -> MemorySyncSummary:
    """Idempotently push daily physiological observations into Statebar-MCP (`POST /v1/observe`)."""
    target_dates = dates if dates is not None else store.list_all_dates(device_id=config.device_id, since=since)
    pending: list[tuple[dict[str, Any], str]] = []
    skipped_unchanged = 0
    skipped_empty = 0

    for day in target_dates:
        built = build_daily_memory_episode(store, config, day, now_dt=now_dt)
        if built is None:
            skipped_empty += 1
            continue
        episode, payload_hash = built
        if not force and store.has_pushed_payload(STATEBAR_TARGET, day, payload_hash):
            skipped_unchanged += 1
            continue
        pending.append((episode, payload_hash))

    details: list[dict[str, Any]] = []
    if dry_run:
        for ep, ph in pending:
            details.append({"date": ep["date"], "eventId": ep["requestId"], "payloadHash": ph, "text": ep["text"], "dryRun": True})
        return MemorySyncSummary(
            target=STATEBAR_TARGET,
            considered_days=len(target_dates),
            skipped_unchanged=skipped_unchanged,
            skipped_empty=skipped_empty,
            pushed_ok=0,
            pushed_failed=0,
            dry_run=True,
            details=details,
        )

    if client is None and not config.statebar_push_enabled:
        return MemorySyncSummary(
            target=STATEBAR_TARGET,
            considered_days=len(target_dates),
            skipped_unchanged=skipped_unchanged,
            skipped_empty=skipped_empty,
            pushed_ok=0,
            pushed_failed=0,
            dry_run=False,
            details=[{"skipped": "STATEBAR_PUSH_ENABLED is false"}],
        )

    sb = client or StatebarClient.from_config(config)
    pushed_ok = 0
    pushed_failed = 0
    for ep, ph in pending:
        ev_id = f"sb:{ep['requestId']}"
        res = sb.observe(
            event_id=ev_id,
            text=ep["text"],
            observed_at=ep["measuredAt"],
            session_id=ep["sessionId"],
            platform=config.nutrition_source,
        )
        ok = bool(res.get("ok"))
        status = int(res.get("status") or 0)
        store.record_webhook_push(
            target=STATEBAR_TARGET,
            day_date=ep["date"],
            source_event_id=ev_id,
            payload_hash=ph,
            http_status=status if ok else (status if status >= 400 else 500),
            response_obj=res.get("response"),
        )
        if ok:
            pushed_ok += 1
        else:
            pushed_failed += 1
        details.append({"date": ep["date"], "eventId": ev_id, "ok": ok, "status": status, "response": res.get("response")})

    return MemorySyncSummary(
        target=STATEBAR_TARGET,
        considered_days=len(target_dates),
        skipped_unchanged=skipped_unchanged,
        skipped_empty=skipped_empty,
        pushed_ok=pushed_ok,
        pushed_failed=pushed_failed,
        dry_run=False,
        details=details,
    )


def writeback_intervention_episode(
    config: Config,
    *,
    trace_id: str,
    timestamp_iso: str,
    day_date: str,
    anomalies: list[dict[str, Any]],
    decision: dict[str, Any],
    dispatch_result: dict[str, Any],
    mrmem_client: MrMemClient | None = None,
    statebar_client: StatebarClient | None = None,
) -> dict[str, Any]:
    """Close the episodic loop by persisting an intervention & evidence trace back into MR-Mem & Statebar."""
    codes = [str(a.get("code") or "") for a in anomalies if a.get("code")]
    evidence_bits = [str(a.get("evidence") or "") for a in anomalies[:3] if a.get("evidence")]
    channel = str(dispatch_result.get("channel") or decision.get("channel") or "memory_only")
    action = str(decision.get("recommended_action") or "monitor")
    title = str(decision.get("wrist_title") or "")
    body = str(decision.get("wrist_body") or "")
    rationale = str(decision.get("rationale") or "")

    user_note = (
        f"[{day_date} 穿戴体征异常检测] 触发信号: {', '.join(codes) or 'none'}。"
        f"证据: {'；'.join(evidence_bits) or '常规巡检'}。"
    )
    assistant_note = (
        f"[主动健康干预回执 #{trace_id}] 决策动作={action}，触达通道={channel}，"
        f"腕端提示=「{title}: {body}」。依据: {rationale}"
    )

    out: dict[str, Any] = {
        "traceId": trace_id,
        "mrmem": {"skipped": True},
        "statebar": {"skipped": True},
    }

    if mrmem_client is not None or config.mrmem_push_enabled:
        mm = mrmem_client or MrMemClient.from_config(config)
        out["mrmem"] = mm.add_episode(
            session_id=f"miband11-intervention-{day_date}",
            request_id=f"miband11:intervention:{trace_id}",
            facets=["health_intervention", "physiological_anomaly", *codes[:3]],
            occurred_at_hint=timestamp_iso,
            source_kind="tool_log",
            messages=[
                {"role": "user", "content": user_note, "timestamp": timestamp_iso},
                {"role": "assistant", "content": assistant_note, "timestamp": timestamp_iso},
            ],
        )

    if statebar_client is not None or config.statebar_push_enabled:
        sb = statebar_client or StatebarClient.from_config(config)
        out["statebar"] = sb.observe(
            event_id=f"sb:intervention:{trace_id}",
            text=f"{user_note} {assistant_note}",
            observed_at=timestamp_iso,
            session_id=f"miband11-intervention-{day_date}",
            platform=config.nutrition_source,
        )

    return out


_ILLNESS_SYMPTOM_MAP: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("感冒", ("感冒", "受凉", "着凉", "伤风", "流感")),
    ("发烧", ("发烧", "发热", "低烧", "高烧", "退烧")),
    ("咳嗽", ("咳嗽", "干咳", "咳痰")),
    ("流鼻涕/鼻塞", ("流鼻涕", "流涕", "鼻塞", "打喷嚏", "鼻子不通")),
    ("咽喉痛", ("喉咙痛", "嗓子痛", "咽痛", "咽喉痛", "嗓子疼", "喉咙疼")),
    ("头昏/乏力", ("头脑昏沉", "头昏", "头晕", "头痛", "头疼", "发冷", "乏力", "酸痛")),
    ("服药", ("感冒吃药", "吃感冒药", "吃药", "退烧药", "布洛芬", "连花清瘟", "感康", "泰诺")),
)
_ILLNESS_NOISE_MARKERS: tuple[str, ...] = ("彩蛋", "剧情", "场景卡", "小说", "角色扮演")
_ILLNESS_NEGATION_MARKERS: tuple[str, ...] = ("没感冒", "不是感冒", "没有感冒", "没发烧", "没生病", "不发烧")
_ILLNESS_RECOVERY_MARKERS: tuple[str, ...] = (
    "感冒好了",
    "完全好了",
    "痊愈",
    "康复了",
    "退烧了",
    "不流鼻涕了",
    "症状消了",
    "已经恢复",
    "病好了",
)

_ILLNESS_RECALL_CACHE: dict[tuple[str, str, str, str, int], tuple[float, dict[str, Any]]] = {}
_ILLNESS_RECALL_TTL_SEC = 180.0


def _parse_iso_to_local(ts_raw: str, tz: Any) -> datetime | None:
    s = str(ts_raw or "").strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(tz)
    except (ValueError, TypeError):
        return None


def recall_recent_illness_context(
    config: Config,
    *,
    as_of_date: str | None = None,
    lookback_days: int = 10,
    client: MrMemClient | None = None,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Read-only cross-scope MR-Mem recall for recent self-reported illness/cold episodes.

    Never writes back into conversational memory. Deduplicates multi-summary timestamps and
    detects explicit recovery confirmations so the wearable physiological tracker can monitor
    illness onset -> acute dip -> baseline recovery cleanly.
    """
    tz = config.tzinfo
    target_day = (as_of_date or "").strip() or datetime.now(tz).strftime("%Y-%m-%d")
    empty: dict[str, Any] = {
        "active": False,
        "status": "unconfigured",
        "asOfDate": target_day,
        "lookbackDays": int(lookback_days),
        "onsetDate": None,
        "lastMentionDate": None,
        "daysSinceOnset": 0,
        "symptoms": [],
        "medicationMentioned": False,
        "recoveryMentionedAt": None,
        "mentionCount": 0,
        "mentions": [],
    }

    ctx_url = str(getattr(config, "mrmem_context_url", "") or "").strip()
    ctx_tok = str(getattr(config, "mrmem_context_token", "") or "").strip()
    ctx_uid = str(getattr(config, "mrmem_context_user_id", "") or "").strip()
    ctx_scope = str(getattr(config, "mrmem_context_scope", "") or "").strip()

    if client is None:
        if not ctx_uid:
            return empty
        eff_url = ctx_url or config.mrmem_url
        eff_tok = ctx_tok or config.mrmem_token
        cache_key = (eff_url, ctx_uid, ctx_scope, target_day, int(lookback_days))
        now_mono = time.monotonic()
        if use_cache and cache_key in _ILLNESS_RECALL_CACHE:
            ts_c, cached = _ILLNESS_RECALL_CACHE[cache_key]
            if (now_mono - ts_c) < _ILLNESS_RECALL_TTL_SEC:
                return dict(cached)
        mm = MrMemClient(
            base_url=eff_url,
            token=eff_tok,
            user_id=ctx_uid,
            scope=ctx_scope,
            timeout=6.0,
        )
    else:
        mm = client
        cache_key = None
        now_mono = time.monotonic()

    try:
        as_of_dt = datetime.strptime(target_day, "%Y-%m-%d").replace(tzinfo=tz)
    except ValueError:
        as_of_dt = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
        target_day = as_of_dt.strftime("%Y-%m-%d")

    win_start_dt = as_of_dt - timedelta(days=max(1, int(lookback_days)))
    win_end_dt = as_of_dt + timedelta(days=1, hours=4)
    time_from_iso = win_start_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT00:00:00Z")

    res = mm.search(
        "感冒 发烧 咳嗽 喉咙痛 鼻塞 流涕 生病 吃药 退烧 身体不舒服 康复",
        preset="v4.1_interactive",
        include_spans=True,
        include_standing=False,
        time_from=time_from_iso,
        scope=ctx_scope if client is None else None,
        limit=None,
    )
    if not res.get("ok"):
        out_err = {**empty, "status": "unavailable", "httpStatus": res.get("status"), "error": res.get("error")}
        if cache_key is not None and use_cache:
            _ILLNESS_RECALL_CACHE[cache_key] = (now_mono, out_err)
        return out_err

    raw_hits = list(res.get("hits") or [])
    symptom_events: list[dict[str, Any]] = []
    latest_recovery_dt: datetime | None = None
    seen_dedup: set[tuple[str, int, tuple[str, ...]]] = set()

    for hit in raw_hits:
        txt = str(hit.get("text") or "").strip()
        if not txt:
            continue
        if any(n in txt for n in _ILLNESS_NOISE_MARKERS):
            continue
        loc_dt = _parse_iso_to_local(str(hit.get("timestamp") or ""), tz)
        if loc_dt is None:
            continue
        if loc_dt < win_start_dt or loc_dt > win_end_dt:
            continue
        if any(rec_kw in txt for rec_kw in _ILLNESS_RECOVERY_MARKERS):
            if latest_recovery_dt is None or loc_dt > latest_recovery_dt:
                latest_recovery_dt = loc_dt
            continue
        if any(neg in txt for neg in _ILLNESS_NEGATION_MARKERS):
            continue

        found_syms: list[str] = []
        for label, kws in _ILLNESS_SYMPTOM_MAP:
            if any(kw in txt for kw in kws):
                found_syms.append(label)
        # Require at least one concrete physical symptom (not bare "吃药" alone without illness words)
        core_syms = [s for s in found_syms if s != "服药"]
        if not core_syms:
            continue

        day_s = loc_dt.strftime("%Y-%m-%d")
        dedup_key = (day_s, loc_dt.hour, tuple(found_syms))
        if dedup_key in seen_dedup:
            continue
        seen_dedup.add(dedup_key)

        symptom_events.append(
            {
                "dt": loc_dt,
                "date": day_s,
                "localTime": loc_dt.strftime("%Y-%m-%d %H:%M"),
                "symptoms": found_syms,
                "mentionsLastNight": ("昨晚起" in txt or "昨晚开始" in txt) and loc_dt.hour < 10,
                "excerpt": txt[:90],
            }
        )

    if not symptom_events:
        out_none = {**empty, "status": "none"}
        if cache_key is not None and use_cache:
            _ILLNESS_RECALL_CACHE[cache_key] = (now_mono, out_none)
        return out_none

    symptom_events.sort(key=lambda e: e["dt"])
    earliest = symptom_events[0]
    latest = symptom_events[-1]

    onset_dt = earliest["dt"]
    if earliest.get("mentionsLastNight"):
        onset_dt = onset_dt - timedelta(days=1)
    onset_date = onset_dt.strftime("%Y-%m-%d")
    last_mention_date = latest["date"]
    days_since_onset = max(1, (as_of_dt.date() - onset_dt.date()).days + 1)

    is_resolved = bool(latest_recovery_dt is not None and latest_recovery_dt > latest["dt"])
    # Auto-expire active status if no symptom mention for >7 days
    stale_days = (as_of_dt.date() - latest["dt"].date()).days
    is_active = (not is_resolved) and (stale_days <= 7)

    all_syms: list[str] = []
    for ev in symptom_events:
        for s in ev["symptoms"]:
            if s not in all_syms:
                all_syms.append(s)

    mentions_out = [
        {
            "date": ev["date"],
            "localTime": ev["localTime"],
            "symptoms": ev["symptoms"],
            "excerpt": ev["excerpt"],
        }
        for ev in reversed(symptom_events[-5:])
    ]

    out: dict[str, Any] = {
        "active": is_active,
        "status": "active" if is_active else ("resolved" if is_resolved else "expired"),
        "asOfDate": target_day,
        "lookbackDays": int(lookback_days),
        "onsetDate": onset_date,
        "lastMentionDate": last_mention_date,
        "daysSinceOnset": days_since_onset,
        "symptoms": all_syms,
        "medicationMentioned": "服药" in all_syms,
        "recoveryMentionedAt": latest_recovery_dt.strftime("%Y-%m-%d %H:%M") if latest_recovery_dt else None,
        "mentionCount": len(symptom_events),
        "mentions": mentions_out,
        "readOnlyCrossScope": True,
    }
    if cache_key is not None and use_cache:
        _ILLNESS_RECALL_CACHE[cache_key] = (now_mono, out)
    return out
