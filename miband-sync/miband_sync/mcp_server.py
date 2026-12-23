"""Zero-dependency Model Context Protocol (MCP, JSON-RPC 2.0 over stdio) server for Mi Band 11.

Exposes a compact 3-tool surface (`Observe -> Remember/Govern -> Act`) to prevent LLM tool-schema
attention pollution while preserving full telemetry, EWMA readiness, anomaly detection, 7-source
behavior timelines, governed MR-Mem TrueSpan v4.1.1 / Statebar-MCP memory, and guarded intervention:

1. `miband.query`     — Read-only physiological snapshot, 28d EWMA readiness, anomalies & 7-source timeline
2. `miband.memory`    — Long-term health memory recall, Daily Action Record proposal/certification/rollback & sync
3. `miband.intervene` — 6-layer safety-guarded proactive health intervention closed-loop
"""

from __future__ import annotations

import hmac
import json
import sys
from collections.abc import Callable
from dataclasses import asdict
from functools import lru_cache
from pathlib import Path
from typing import Any, TextIO

from .config import Config
from .intervention_agent import (
    build_physiological_snapshot,
    compute_ewma_readiness,
    detect_physiological_anomalies,
    load_intervention_ledger,
    recall_long_term_context,
    run_proactive_health_cycle,
)
from .memory_bridge import (
    MrMemClient,
    StatebarClient,
    sync_days_to_mrmem,
    sync_days_to_statebar,
)
from .memory_governance import (
    amend_action_proposal,
    approve_and_commit_proposal,
    edit_action_proposal,
    generate_action_record_proposal,
    get_action_proposal,
    list_action_proposals,
    reject_action_proposal,
    rollback_action_proposal,
)
from .mobile_bridge import build_day_activity_timeline
from .raw_store import HealthRawStore

MCP_PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "miband-mcp"
SERVER_VERSION = "2.5.1"
GUIDE_RESOURCE_URI = "health://guide/interpretation"
_GUIDE_PATH = Path(__file__).with_name("web_assets") / "health_interpretation_guide.md"

MCP_INSTRUCTIONS = (
    "Before interpreting physiological deep-dive metrics, readiness, 84d ACWR, Brage 3-tier HR residuals, "
    "circadian SRI, sports telemetry, isolated member archives, or performing service maintenance, read MCP "
    "resource `health://guide/interpretation` (or call `miband.query(view='guide')`). "
    "Distinguish Direct / Derived / Proxy metrics strictly; never treat Proxy scores or cold-start ACWR as "
    "clinical diagnosis or overload alerts; preserve strict adult-to-adult privacy isolation."
)

INTERPRETATION_QUICK_RULES: list[str] = [
    "Distinguish Direct (sensor), Derived (formula), and Proxy (heuristic) metrics strictly; never frame Proxy models as medical diagnosis or lab values.",
    "When 84d dual-axis ACWR label is '基线积累中' (<3 active days or <3 sessions in 28d), never flag raw ratios as injury/overload risk.",
    "Interpret Brage HR-motion residuals across 3 separate contexts (sleep / awake_sedentary / post_workout); never misreport POST_WORKOUT_RECOVERY as resting tachycardia.",
    "When sleepRegularity.statisticallyValid is false (<6 consecutive sleep pairs), present SRI as an early drift trend backed by observed bedtime/wake counts.",
    "During active illness recovery, require 2 consecutive nights of sleep HRV within -10% of baseline AND sleep HR within +3 bpm before clearing high-intensity training.",
    "For isolated longitudinal archives, always anchor against the canonical phase (isCanonical=true), exclude pregnancy/postpartum/special phases, and never misread truncated_watch_off as insomnia.",
    "Enforce strict adult-to-adult isolation; never apply calorie-deficit/carb-cycling/athletic load framing to general-mode or child profiles.",
]


@lru_cache(maxsize=1)
def load_health_interpretation_guide() -> str:
    """Load the service-bundled generic agent interpretation & maintenance manual."""
    if _GUIDE_PATH.is_file():
        return _GUIDE_PATH.read_text(encoding="utf-8")
    return ""


RESOURCES: list[dict[str, Any]] = [
    {
        "uri": GUIDE_RESOURCE_URI,
        "name": "Health Telemetry Interpretation & Service Maintenance Guide",
        "description": (
            "Service-native hidden rubric explaining 3-tier epistemic rules (Direct/Derived/Proxy), "
            "7 scientific cold-start & anti-misread gates (ACWR, Brage 3-tier, SRI, illness return-to-play, "
            "sports/pitch thresholds, canonical archives), multi-user isolation, and backend maintenance."
        ),
        "mimeType": "text/markdown",
    }
]

TOOLS: list[dict[str, Any]] = [
    {
        "name": "miband.query",
        "description": (
            "Read-only Mi Band 11 telemetry & behavior query. Choose `view`: "
            "'overview' (default: snapshot + 28d EWMA readiness + anomalies in 1 call), "
            "'snapshot' (vitals/sleep/HRV/4-state/PC), 'readiness' (28d EWMA baselines & score), "
            "'anomalies' (6 multi-signal alerts with SQLite evidence), "
            "'timeline' (7-source fused all-day behavior segments), or "
            "'guide' (service-native hidden interpretation & maintenance rubric)."
        ),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "view": {
                    "type": "string",
                    "enum": ["overview", "snapshot", "readiness", "anomalies", "timeline", "guide"],
                    "description": "Data view to return (default: overview; use 'guide' for interpretation & maintenance rules)",
                },
                "date": {"type": "string", "description": "Optional YYYY-MM-DD local date override"},
                "lookback_days": {
                    "type": "integer",
                    "description": "EWMA baseline window in days (default 28, range 7..60)",
                },
            },
        },
    },
    {
        "name": "miband.memory",
        "description": (
            "Long-term health memory (MR-Mem TrueSpan v4.1.1 & Statebar-MCP) and Daily Action Record "
            "admission/rollback governance. Actions: 'recall' (search memory/state), 'propose' (stage local "
            "action-record draft, never writes raw to MR-Mem), 'list'/'get' (inspect proposals), "
            "'edit'/'approve'/'reject'/'rollback'/'amend' (owner-certified governance; requires `approver_token` "
            "when MRMEM_APPROVER_TOKEN is configured), or 'sync' (sync digests to Statebar/MR-Mem)."
        ),
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["recall", "propose", "list", "get", "edit", "approve", "reject", "rollback", "amend", "sync"],
                    "description": "Memory or governance operation to execute",
                },
                "date": {"type": "string", "description": "Optional YYYY-MM-DD date"},
                "query": {"type": "string", "description": "Semantic search query (for action='recall')"},
                "proposal_id": {"type": "string", "description": "Target proposal ID (for get/edit/approve/reject/rollback/amend)"},
                "status": {"type": "string", "description": "Optional status filter (for action='list')"},
                "actor": {"type": "string", "description": "Certifying actor (e.g. 'owner')"},
                "approver_token": {"type": "string", "description": "Required for mutating governance actions when configured"},
                "reason": {"type": "string"},
                "note": {"type": "string"},
                "edits": {"type": "object", "description": "Edited fields/segments (for edit/amend)"},
                "target": {"type": "string", "enum": ["mrmem", "statebar", "all"], "description": "Target for action='sync'"},
                "since": {"type": "string", "description": "Optional YYYY-MM-DD start date (for action='sync')"},
                "dry_run": {"type": "boolean"},
                "force": {"type": "boolean"},
                "force_new": {"type": "boolean"},
                "commit": {"type": "boolean"},
                "auto_approve": {"type": "boolean"},
                "auto_commit": {"type": "boolean"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "miband.intervene",
        "description": (
            "Run the 6-layer safety-guarded proactive health intervention closed-loop: "
            "Detect EWMA anomalies -> Recall MR-Mem & Statebar -> Enforce sleep/meeting/away/cooldown/budget "
            "guardrails -> Synthesize advice -> Dispatch wrist alert (only when dry_run=false) -> Writeback receipt."
        ),
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "Optional YYYY-MM-DD anchor date"},
                "dry_run": {
                    "type": "boolean",
                    "description": "Simulate without queueing live wrist vibration (default: true for safety)",
                },
                "write_memory": {
                    "type": "boolean",
                    "description": "Write intervention receipt back to MR-Mem/Statebar even in dry_run (default: false)",
                },
                "force": {
                    "type": "boolean",
                    "description": "Bypass cooldown/daily-budget for explicit tests (sleep/meeting guards still apply)",
                },
                "include_recent_ledger": {
                    "type": "boolean",
                    "description": "Attach last 5 intervention ledger entries to the response",
                },
            },
        },
    },
]

# Backward-compatible dispatch aliases (NOT advertised in `tools/list` so LLM context stays minimal)
_LEGACY_TOOL_ALIASES: dict[str, tuple[str, dict[str, Any]]] = {
    "miband.get_physiological_snapshot": ("miband.query", {"view": "snapshot"}),
    "miband.get_ewma_readiness": ("miband.query", {"view": "readiness"}),
    "miband.detect_physiological_anomalies": ("miband.query", {"view": "anomalies"}),
    "miband.get_day_behavior_timeline": ("miband.query", {"view": "timeline"}),
    "miband.sync_health_memory": ("miband.memory", {"action": "sync"}),
    "miband.recall_health_memory": ("miband.memory", {"action": "recall"}),
    "miband.propose_daily_action_record": ("miband.memory", {"action": "propose"}),
    "miband.manage_memory_proposal": ("miband.memory", {}),
    "miband.run_proactive_intervention": ("miband.intervene", {}),
}


class MiBandMcpServer:
    """Line-delimited JSON-RPC 2.0 MCP server wrapping Mi Band 11 telemetry & agent workflows."""

    def __init__(
        self,
        store: HealthRawStore,
        config: Config,
        *,
        mrmem_client: MrMemClient | None = None,
        statebar_client: StatebarClient | None = None,
        llm_fn: Callable[[str, str], dict[str, Any]] | None = None,
        now_ts_fn: Callable[[], float] | None = None,
    ) -> None:
        self.store = store
        self.config = config
        self.mrmem_client = mrmem_client
        self.statebar_client = statebar_client
        self.llm_fn = llm_fn
        self.now_ts_fn = now_ts_fn

    def _now_ts(self) -> float | None:
        return self.now_ts_fn() if self.now_ts_fn is not None else None

    def _handle_query(self, args: dict[str, Any]) -> dict[str, Any]:
        view = str(args.get("view") or "overview").strip().lower()
        date_arg = str(args.get("date") or "").strip() or None
        lb = max(7, min(60, int(args.get("lookback_days") or 28)))
        if view == "guide":
            return {
                "ok": True,
                "view": "guide",
                "uri": GUIDE_RESOURCE_URI,
                "version": "v1",
                "quickRules": list(INTERPRETATION_QUICK_RULES),
                "markdown": load_health_interpretation_guide(),
            }
        if view == "snapshot":
            return build_physiological_snapshot(self.store, self.config, as_of_date=date_arg, now_ts=self._now_ts())
        if view == "readiness":
            out = compute_ewma_readiness(self.store, self.config, as_of_date=date_arg, lookback_days=lb)
            out["guideResource"] = GUIDE_RESOURCE_URI
            return out
        if view == "anomalies":
            out = detect_physiological_anomalies(self.store, self.config, as_of_date=date_arg, now_ts=self._now_ts())
            out["guideResource"] = GUIDE_RESOURCE_URI
            return out
        if view == "timeline":
            return build_day_activity_timeline(self.store, self.config, date_str=date_arg or "")
        if view == "overview":
            snap = build_physiological_snapshot(self.store, self.config, as_of_date=date_arg, now_ts=self._now_ts())
            readiness = compute_ewma_readiness(self.store, self.config, as_of_date=date_arg, lookback_days=lb)
            anomalies = detect_physiological_anomalies(
                self.store, self.config, as_of_date=date_arg, now_ts=self._now_ts()
            )
            return {
                "ok": True,
                "view": "overview",
                "guideResource": GUIDE_RESOURCE_URI,
                "date": anomalies.get("date") or snap.get("date"),
                "readinessScore": anomalies.get("readinessScore"),
                "ewmaBaseline": anomalies.get("ewmaBaseline"),
                "hrvAutonomic": readiness.get("hrvAutonomic"),
                "sleepRegularity": readiness.get("sleepRegularity"),
                "anomalies": anomalies.get("anomalies", []),
                "snapshot": snap,
                "readiness": readiness,
            }
        return {"ok": False, "error": f"unsupported query view: {view}"}

    def _handle_memory(self, args: dict[str, Any]) -> dict[str, Any]:
        action = str(args.get("action") or "").strip().lower()
        if action == "recall":
            det = detect_physiological_anomalies(
                self.store,
                self.config,
                as_of_date=str(args.get("date") or "").strip() or None,
                now_ts=self._now_ts(),
            )
            return {
                "ok": True,
                **recall_long_term_context(
                    det["anomalies"],
                    det,
                    self.config,
                    query_override=str(args.get("query") or "").strip() or None,
                    mrmem_client=self.mrmem_client,
                    statebar_client=self.statebar_client,
                ),
            }
        if action == "sync":
            target = str(args.get("target") or "all").strip().lower()
            since = str(args.get("since") or "").strip() or None
            dry_run = bool(args.get("dry_run", False))
            force = bool(args.get("force", False))
            out: dict[str, Any] = {"ok": True, "target": target, "dryRun": dry_run}
            if target in ("mrmem", "all"):
                out["mrmem"] = asdict(
                    sync_days_to_mrmem(
                        self.store,
                        self.config,
                        since=since,
                        force=force,
                        dry_run=dry_run,
                        allow_uncertified_direct=bool(args.get("allow_uncertified_direct", False)),
                        client=self.mrmem_client,
                    )
                )
            if target in ("statebar", "all"):
                out["statebar"] = asdict(
                    sync_days_to_statebar(
                        self.store,
                        self.config,
                        since=since,
                        force=force,
                        dry_run=dry_run,
                        client=self.statebar_client,
                    )
                )
            return out
        if action == "propose":
            return generate_action_record_proposal(
                self.store,
                self.config,
                day_date=str(args.get("date") or "").strip() or None,
                actor="mcp_algorithm",
                force_new=bool(args.get("force_new", False)),
            )
        if action == "list":
            return list_action_proposals(
                self.store,
                status=str(args.get("status") or "").strip() or None,
                day_date=str(args.get("date") or "").strip() or None,
                limit=int(args.get("limit") or 30),
            )
        pid = str(args.get("proposal_id") or "").strip()
        if action == "get":
            return get_action_proposal(self.store, pid)

        # Mutating governance actions enforce approver_token when configured
        if action in ("edit", "approve", "reject", "rollback", "amend"):
            expected_tok = str(self.config.mrmem_approver_token or "").strip()
            if expected_tok:
                got_tok = str(args.get("approver_token") or "").strip()
                if not got_tok or not hmac.compare_digest(got_tok.encode("utf-8"), expected_tok.encode("utf-8")):
                    return {"ok": False, "error": "approver_token_required"}
            actor = str(args.get("actor") or "owner").strip() or "owner"
            if action == "edit":
                return edit_action_proposal(
                    self.store,
                    pid,
                    edits=args.get("edits") if isinstance(args.get("edits"), dict) else {},
                    actor=actor,
                    reason=str(args.get("reason") or ""),
                )
            if action == "approve":
                return approve_and_commit_proposal(
                    self.store,
                    self.config,
                    pid,
                    actor=actor,
                    note=str(args.get("note") or ""),
                    commit_to_mrmem=bool(args.get("commit", True)),
                    mrmem_client=self.mrmem_client,
                    statebar_client=self.statebar_client,
                )
            if action == "reject":
                return reject_action_proposal(
                    self.store,
                    pid,
                    actor=actor,
                    reason=str(args.get("reason") or ""),
                )
            if action == "rollback":
                return rollback_action_proposal(
                    self.store,
                    self.config,
                    pid,
                    actor=actor,
                    reason=str(args.get("reason") or ""),
                    mrmem_client=self.mrmem_client,
                )
            if action == "amend":
                return amend_action_proposal(
                    self.store,
                    self.config,
                    pid,
                    edits=args.get("edits") if isinstance(args.get("edits"), dict) else {},
                    actor=actor,
                    reason=str(args.get("reason") or ""),
                    auto_approve=bool(args.get("auto_approve", False)),
                    auto_commit=bool(args.get("auto_commit", False)),
                    mrmem_client=self.mrmem_client,
                    statebar_client=self.statebar_client,
                )
        return {"ok": False, "error": f"unsupported memory action: {action}"}

    def _handle_intervene(self, args: dict[str, Any]) -> dict[str, Any]:
        res = run_proactive_health_cycle(
            self.store,
            self.config,
            as_of_date=str(args.get("date") or "").strip() or None,
            now_ts=self._now_ts(),
            dry_run=bool(args.get("dry_run", True)),
            write_memory=bool(args.get("write_memory", False)),
            force=bool(args.get("force", False)),
            mrmem_client=self.mrmem_client,
            statebar_client=self.statebar_client,
            llm_fn=self.llm_fn,
            band_state_override=args.get("_band_state_override") if isinstance(args.get("_band_state_override"), dict) else None,
            pc_presence_override=args.get("_pc_presence_override") if isinstance(args.get("_pc_presence_override"), dict) else None,
            stress_override=args.get("_stress_override") if isinstance(args.get("_stress_override"), dict) else None,
            seated_min_override=int(args["_seated_min_override"]) if args.get("_seated_min_override") is not None else None,
            away_override=bool(args["_away_override"]) if args.get("_away_override") is not None else None,
        )
        if args.get("include_recent_ledger"):
            res["recentLedger"] = load_intervention_ledger(self.config.data_dir, limit=5)
        return res

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        args = dict(arguments) if isinstance(arguments, dict) else {}
        if name in _LEGACY_TOOL_ALIASES:
            canonical_name, defaults = _LEGACY_TOOL_ALIASES[name]
            merged = {**defaults, **args}
            name, args = canonical_name, merged
        if name == "miband.query":
            return self._handle_query(args)
        if name == "miband.memory":
            return self._handle_memory(args)
        if name == "miband.intervene":
            return self._handle_intervene(args)
        raise KeyError(f"Unknown MCP tool: {name}")

    def handle_request(self, req: dict[str, Any]) -> dict[str, Any] | None:
        if not isinstance(req, dict):
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request"},
            }
        req_id = req.get("id")
        method = str(req.get("method") or "")
        params = req.get("params") if isinstance(req.get("params"), dict) else {}

        # JSON-RPC notifications have no id and must not receive a response
        if method.startswith("notifications/") and req_id is None:
            return None

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                    },
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                    "instructions": MCP_INSTRUCTIONS,
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        if method == "resources/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": RESOURCES}}
        if method == "resources/read":
            uri = str(params.get("uri") or "").strip()
            if uri != GUIDE_RESOURCE_URI:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": f"Unknown resource URI: {uri}"},
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "contents": [
                        {
                            "uri": GUIDE_RESOURCE_URI,
                            "mimeType": "text/markdown",
                            "text": load_health_interpretation_guide(),
                        }
                    ]
                },
            }
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
        if method == "tools/call":
            tool_name = str(params.get("name") or "").strip()
            tool_args = params.get("arguments")
            if not tool_name:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": "Missing tool name"},
                }
            try:
                result = self.call_tool(tool_name, tool_args if isinstance(tool_args, dict) else {})
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(result, ensure_ascii=False, indent=2),
                            }
                        ],
                        "structuredContent": result,
                        "isError": False,
                    },
                }
            except KeyError as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": str(exc)},
                }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)}],
                        "isError": True,
                    },
                }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def serve_stdio(self, stdin: TextIO | None = None, stdout: TextIO | None = None) -> None:
        in_stream = stdin or sys.stdin
        out_stream = stdout or sys.stdout
        for raw_line in in_stream:
            line = raw_line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError as exc:
                resp: dict[str, Any] | None = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
            else:
                resp = self.handle_request(req)
            if resp is not None:
                out_stream.write(json.dumps(resp, ensure_ascii=False) + "\n")
                out_stream.flush()
