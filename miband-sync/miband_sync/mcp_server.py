"""Zero-dependency Model Context Protocol (MCP, JSON-RPC 2.0 over stdio) server for Mi Band 11.

Exposes wearable physiological telemetry, 28-day EWMA readiness modeling, anomaly detection,
7-source all-day behavior timelines, MR-Mem TrueSpan v4.1.1 / Statebar-MCP memory sync & recall,
and the guarded proactive health intervention closed-loop to any MCP host (Claude, Antigravity,
Mind-Runtime / companion agents).
"""

from __future__ import annotations

import hmac
import json
import sys
from dataclasses import asdict
from typing import Any, Callable, TextIO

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
SERVER_VERSION = "2.1.0"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "miband.get_physiological_snapshot",
        "description": (
            "Return the current Mi Band 11 physiological snapshot: daily sleep, native Sleep HRV (RMSSD), "
            "resting heart rate, SpO2, stress, steps, 4-state wrist classifier, PC presence, and readiness score."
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
                "date": {"type": "string", "description": "Optional YYYY-MM-DD date override (default: latest)"},
            },
        },
    },
    {
        "name": "miband.get_ewma_readiness",
        "description": (
            "Compute 28-day EWMA physiological baselines (Sleep HRV, RHR, Sleep duration, Football ACWR), "
            "composite readiness score (0-100), score breakdown, and 14-day trend history."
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
                "date": {"type": "string", "description": "Optional YYYY-MM-DD anchor date"},
                "lookback_days": {"type": "integer", "description": "Baseline lookback days (default 28, range 7..60)"},
            },
        },
    },
    {
        "name": "miband.detect_physiological_anomalies",
        "description": (
            "Detect multi-signal physiological anomalies (HRV drop, RHR spike, sleep debt, "
            "high stress + sedentary, SpO2 dip, ACWR load mismatch) with SQLite evidence citations."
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
                "date": {"type": "string", "description": "Optional YYYY-MM-DD anchor date"},
            },
        },
    },
    {
        "name": "miband.get_day_behavior_timeline",
        "description": (
            "Return the 7-source fused all-day behavior timeline (Sleep, Meals, Workouts, Breathing, "
            "Outings, Driving, Walking, PC Desk Work) for a given local date."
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
                "date": {"type": "string", "description": "Optional YYYY-MM-DD date (default: today)"},
            },
        },
    },
    {
        "name": "miband.sync_health_memory",
        "description": (
            "Idempotently ingest changed daily wearable physiological digests into MR-Mem TrueSpan v4.1.1 "
            "(isolated health:wearable scope) and/or Statebar-MCP."
        ),
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "enum": ["mrmem", "statebar", "all"],
                    "description": "Destination memory/state service (default: all)",
                },
                "since": {"type": "string", "description": "Optional YYYY-MM-DD start date filter"},
                "dry_run": {"type": "boolean", "description": "Preview episodes without HTTP POST (default: false)"},
                "force": {"type": "boolean", "description": "Re-push even if identical payload hash was already sent"},
            },
        },
    },
    {
        "name": "miband.recall_health_memory",
        "description": (
            "Search MR-Mem TrueSpan v4.1.1 long-term health memory (isolated health:wearable scope) and "
            "Statebar-MCP live state for prior physiological patterns, personal preferences, and intervention history."
        ),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Semantic search query (auto-built from current anomalies if omitted)"},
                "date": {"type": "string", "description": "Optional YYYY-MM-DD context date"},
            },
        },
    },
    {
        "name": "miband.propose_daily_action_record",
        "description": (
            "Generate a structured Daily Action Record draft (7-source behavior segments + vitals + "
            "algorithm warnings) staged locally in SQLite for owner review. NEVER writes directly to MR-Mem."
        ),
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "Optional YYYY-MM-DD date (default: today)"},
                "force_new": {"type": "boolean", "description": "Create a new revision even if unchanged"},
            },
        },
    },
    {
        "name": "miband.manage_memory_proposal",
        "description": (
            "List, inspect, edit, owner-approve/commit, reject, physically rollback (via MR-Mem "
            "POST /v1/memory/purge), or amend a Daily Action Record proposal. Mutating certification "
            "and rollback actions require `approver_token` whenever `MRMEM_APPROVER_TOKEN` is configured."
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
                    "enum": ["list", "get", "edit", "approve", "reject", "rollback", "amend"],
                },
                "proposal_id": {"type": "string"},
                "status": {"type": "string"},
                "date": {"type": "string"},
                "actor": {"type": "string", "description": "Certifying actor (e.g. 'owner')"},
                "approver_token": {"type": "string", "description": "Required when MRMEM_APPROVER_TOKEN is configured"},
                "reason": {"type": "string"},
                "note": {"type": "string"},
                "edits": {"type": "object"},
                "commit": {"type": "boolean"},
                "auto_approve": {"type": "boolean"},
                "auto_commit": {"type": "boolean"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "miband.run_proactive_intervention",
        "description": (
            "Run the complete closed-loop proactive health intervention pipeline: "
            "Detect EWMA anomalies -> Recall MR-Mem & Statebar -> Enforce safety guardrails -> "
            "Reason (LLM/Policy) -> Dispatch wrist alert/webhook (unless dry_run) -> Writeback to MR-Mem."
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
                    "description": "Bypass cooldown/daily-budget guardrails for explicit operator tests (sleep/meeting guards still apply)",
                },
                "include_recent_ledger": {
                    "type": "boolean",
                    "description": "Attach last 5 intervention ledger entries to the response",
                },
            },
        },
    },
]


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

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        args = arguments if isinstance(arguments, dict) else {}
        if name == "miband.get_physiological_snapshot":
            return build_physiological_snapshot(
                self.store,
                self.config,
                as_of_date=str(args.get("date") or "").strip() or None,
                now_ts=self._now_ts(),
            )
        if name == "miband.get_ewma_readiness":
            lb = int(args.get("lookback_days") or 28)
            lb = max(7, min(60, lb))
            return compute_ewma_readiness(
                self.store,
                self.config,
                as_of_date=str(args.get("date") or "").strip() or None,
                lookback_days=lb,
            )
        if name == "miband.detect_physiological_anomalies":
            return detect_physiological_anomalies(
                self.store,
                self.config,
                as_of_date=str(args.get("date") or "").strip() or None,
                now_ts=self._now_ts(),
            )
        if name == "miband.get_day_behavior_timeline":
            return build_day_activity_timeline(
                self.store,
                self.config,
                date_str=str(args.get("date") or "").strip(),
            )
        if name == "miband.sync_health_memory":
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
        if name == "miband.recall_health_memory":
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
        if name == "miband.propose_daily_action_record":
            return generate_action_record_proposal(
                self.store,
                self.config,
                day_date=str(args.get("date") or "").strip() or None,
                actor="mcp_algorithm",
                force_new=bool(args.get("force_new", False)),
            )
        if name == "miband.manage_memory_proposal":
            action = str(args.get("action") or "").strip().lower()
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
            expected_tok = str(self.config.mrmem_approver_token or "").strip()
            if expected_tok:
                got_tok = str(args.get("approver_token") or "").strip()
                if not got_tok or not hmac.compare_digest(got_tok, expected_tok):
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
            return {"ok": False, "error": f"unsupported governance action: {action}"}
        if name == "miband.run_proactive_intervention":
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
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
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
