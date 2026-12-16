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
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone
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
    def from_config(cls, config: Config, *, timeout: float = 15.0) -> "MrMemClient":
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
        limit: int = 8,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "user_id": (user_id or self.user_id).strip(),
            "scope": (scope or self.scope).strip(),
            "query": query,
            "preset": preset,
            "include_spans": include_spans,
            "include_standing": include_standing,
        }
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
                "scope": payload["scope"],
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

        return {
            "ok": True,
            "status": status,
            "userId": payload["user_id"],
            "scope": payload["scope"],
            "engineMode": body.get("engine_mode") or "truespan_v41",
            "retrievalMode": body.get("retrieval_mode") or "",
            "abstained": bool(body.get("abstained", False)),
            "hitCount": len(hits[:limit]),
            "hits": hits[:limit],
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
    def from_config(cls, config: Config, *, timeout: float = 8.0) -> "StatebarClient":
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
    except Exception as exc:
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
