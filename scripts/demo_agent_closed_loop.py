#!/usr/bin/env python3
"""1-command end-to-end closed-loop demo: Wearable Telemetry -> MCP -> MR-Mem -> Proactive Intervention.

Runs out-of-the-box with ZERO external API keys or credentials by spinning up local
in-process TrueSpan v4.1.1 (MR-Mem) + Statebar-MCP HTTP servers and invoking the real
JSON-RPC 2.0 `MiBandMcpServer` across the full lifecycle:

  1. Seed 14 days of baseline wearable data + 1 acute physiological dip day in SQLite
  2. MCP `miband.sync_health_memory` -> ingest telemetry digests into MR-Mem & Statebar
  3. MCP `miband.detect_physiological_anomalies` -> EWMA baseline delta & evidence citations
  4. MCP `miband.recall_health_memory` -> retrieve longitudinal habits from MR-Mem (isolated scope)
  5. Guardrail Check #1 (SLEEP state) -> proves sleep_guard blocks wrist vibration
  6. Guardrail Check #2 (AWAKE_SEDENTARY at desk) -> dispatches wrist `desk_alert` to mobile outbox
     AND writes the intervention receipt back into MR-Mem
  7. Guardrail Check #3 (re-run 2 min later) -> proves cooldown_guard prevents alert fatigue
  8. Re-query MR-Mem -> verifies the intervention receipt is now searchable in long-term memory

Usage:
  python scripts/demo_agent_closed_loop.py
  python scripts/demo_agent_closed_loop.py --json
"""

from __future__ import annotations

import argparse
import gc
import json
import sys
import tempfile
import threading
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parents[1]
MIBAND_SYNC_DIR = REPO_ROOT / "miband-sync"
if str(MIBAND_SYNC_DIR) not in sys.path:
    sys.path.insert(0, str(MIBAND_SYNC_DIR))

from miband_sync.config import Config
from miband_sync.mcp_server import MiBandMcpServer
from miband_sync.mobile_bridge import pop_mobile_outbox_commands
from miband_sync.raw_store import (
    ActivityMinuteRow,
    DailySummaryRow,
    HealthRawStore,
    HrvSampleRow,
    SleepSessionRow,
)

TZ = ZoneInfo("Asia/Shanghai")


class DemoMemoryBackend:
    """Minimal TrueSpan v4.1.1 (MR-Mem) + Statebar-MCP HTTP server for self-contained demo runs."""

    def __init__(self) -> None:
        self.memories: list[dict[str, Any]] = [
            {
                "global_id": "sb-hist-1",
                "user_id": "health:owner",
                "scope": "health:wearable",
                "session_id": "hist-2026-12-03",
                "timestamp": "2026-12-03T21:30:00+08:00",
                "facets": ["health_intervention", "recovery"],
                "text": (
                    "历史恢复复盘：连续熬夜后睡眠 HRV 跌破 45ms 时，下午做 1 分钟呼吸引导 + 补水 250ml，"
                    "并将晚间高强度间歇改为减量拉伸，次日静息心率回落 4 bpm。"
                ),
            },
            {
                "global_id": "sb-hist-2",
                "user_id": "health:owner",
                "scope": "health:wearable",
                "session_id": "hist-2026-12-08",
                "timestamp": "2026-12-08T16:10:00+08:00",
                "facets": ["preference"],
                "text": "个人偏好：高压力久坐超过 50 分钟希望手环轻震提醒呼吸与喝水，但午睡与开会期间严格静默。",
            },
        ]
        self.request_ids: set[str] = set()
        self.statebar_events: list[dict[str, Any]] = []
        self._mm: ThreadingHTTPServer | None = None
        self._sb: ThreadingHTTPServer | None = None

    def start(self) -> tuple[str, str]:
        backend = self

        class MMHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def _send(self, code: int, obj: Any) -> None:
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                if self.path == "/health":
                    self._send(200, {"status": "ok", "healthy": True, "engine_mode": "truespan_v41"})
                    return
                self._send(404, {"error": "not found"})

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or "0")).decode("utf-8"))
                if self.path == "/v1/memory/purge":
                    sid = str(body.get("session_id") or "")
                    before = len(backend.memories)
                    backend.memories = [m for m in backend.memories if m["session_id"] != sid]
                    self._send(200, {"ok": True, "purged_spans": before - len(backend.memories), "session_id": sid})
                    return
                if self.path == "/v1/memory/add":
                    rid = str(body.get("request_id") or "")
                    dup = bool(rid and rid in backend.request_ids)
                    if rid:
                        backend.request_ids.add(rid)
                    if not dup:
                        txt = " ".join(str(m.get("content") or "") for m in (body.get("messages") or []))
                        backend.memories.append(
                            {
                                "global_id": f"sb-live-{len(backend.memories) + 1}",
                                "user_id": str(body.get("user_id") or ""),
                                "scope": str(body.get("scope") or ""),
                                "session_id": str(body.get("session_id") or ""),
                                "timestamp": str(body.get("occurred_at_hint") or ""),
                                "facets": list(body.get("facets") or []),
                                "text": txt,
                            }
                        )
                    self._send(200, {"status": "committed", "idempotent_hit": dup, "engine_mode": "truespan_v41"})
                    return
                if self.path == "/v1/memory/search":
                    uid = str(body.get("user_id") or "")
                    sc = str(body.get("scope") or "")
                    toks = [t for t in str(body.get("query") or "").split() if len(t) >= 2]
                    scored: list[tuple[int, dict[str, Any]]] = []
                    for rec in backend.memories:
                        if rec["user_id"] != uid or (sc and rec["scope"] != sc):
                            continue
                        hits = sum(1 for t in toks if t.lower() in rec["text"].lower())
                        if hits > 0 or not toks:
                            scored.append((hits, rec))
                    scored.sort(key=lambda x: x[0], reverse=True)
                    top = [r for _, r in scored[:6]]
                    self._send(
                        200,
                        {
                            "engine_mode": "truespan_v41",
                            "retrieval_mode": "demo_semantic_lexical",
                            "abstained": len(top) == 0,
                            "summaries": top,
                            "spans": [],
                            "standing_blocks": [],
                            "data": [{"id": m["global_id"], "text": m["text"], "timestamp": m["timestamp"]} for m in top],
                        },
                    )
                    return
                self._send(404, {"error": "not found"})

        class SBHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def _send(self, code: int, obj: Any) -> None:
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                if self.path.startswith("/v1/health"):
                    self._send(200, {"status": "ok", "service": "statebar-mcp", "version": "0.2.0"})
                    return
                if self.path.startswith("/v1/snapshot"):
                    self._send(200, {"subject_id": "owner", "snapshot": "状态摘要：连续两晚深夜研发，午后在书房连续办公。"})
                    return
                if self.path.startswith("/v1/state"):
                    self._send(200, {"subject_id": "owner", "states": [{"category": "work", "key": "sprint", "value": "late_night_release"}]})
                    return
                self._send(404, {"error": "not found"})

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or "0")).decode("utf-8"))
                if self.path == "/v1/observe":
                    backend.statebar_events.append(body)
                    self._send(200, {"ok": True, "event_id": body.get("event_id")})
                    return
                self._send(404, {"error": "not found"})

        self._mm = ThreadingHTTPServer(("127.0.0.1", 0), MMHandler)
        self._sb = ThreadingHTTPServer(("127.0.0.1", 0), SBHandler)
        threading.Thread(target=self._mm.serve_forever, daemon=True).start()
        threading.Thread(target=self._sb.serve_forever, daemon=True).start()
        return (
            f"http://127.0.0.1:{self._mm.server_address[1]}",
            f"http://127.0.0.1:{self._sb.server_address[1]}/v1/observe",
        )

    def stop(self) -> None:
        if self._mm:
            self._mm.shutdown()
            self._mm.server_close()
        if self._sb:
            self._sb.shutdown()
            self._sb.server_close()


def _seed_demo_db(store: HealthRawStore, device_id: str) -> str:
    start_day = datetime(2026, 12, 2, 0, 0, 0, tzinfo=TZ)
    for i in range(14):
        dt = start_day + timedelta(days=i)
        day_str = dt.strftime("%Y-%m-%d")
        sl_s = int((dt + timedelta(hours=0, minutes=10)).timestamp() * 1000)
        sl_e = int((dt + timedelta(hours=7, minutes=35)).timestamp() * 1000)
        store.upsert_sleep_sessions(
            [
                SleepSessionRow(
                    device_id=device_id,
                    start_ts_ms=sl_s,
                    wakeup_ts_ms=sl_e,
                    into_bed_ts_ms=sl_s,
                    wake_date=day_str,
                    is_awake=0,
                    total_min=445,
                    deep_min=102,
                    light_min=243,
                    rem_min=90,
                    awake_min=10,
                    hrv_avg=61,
                    hrv_min=40,
                    hrv_max=86,
                    source="demo_ble",
                )
            ]
        )
        store.upsert_hrv_samples(
            [
                HrvSampleRow(device_id=device_id, ts_ms=sl_s + k * 600_000, local_date=day_str, hrv_ms=59 + (k % 5), source="demo_ble")
                for k in range(1, 10)
            ]
        )
        store.upsert_daily_summaries(
            [
                DailySummaryRow(
                    device_id=device_id,
                    day_date=day_str,
                    ts_ms=int((dt + timedelta(hours=21)).timestamp() * 1000),
                    steps=8200,
                    hr_resting=54,
                    hr_avg=67,
                    hr_min=50,
                    hr_max=126,
                    spo2_avg=98,
                    spo2_min=96,
                    spo2_max=99,
                    stress_avg=39,
                    stress_min=22,
                    stress_max=58,
                    calories=2150,
                    active_calories=410,
                    standing=11,
                    recovery_hours=0,
                    vitality_current=64,
                    source="demo_ble",
                )
            ]
        )

    dip_day = "2026-12-16"
    dip_dt = datetime(2026, 12, 16, 0, 0, 0, tzinfo=TZ)
    sl_s = int((dip_dt + timedelta(hours=2, minutes=40)).timestamp() * 1000)
    sl_e = int((dip_dt + timedelta(hours=7, minutes=25)).timestamp() * 1000)
    store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id=device_id,
                start_ts_ms=sl_s,
                wakeup_ts_ms=sl_e,
                into_bed_ts_ms=sl_s,
                wake_date=dip_day,
                is_awake=0,
                total_min=285,
                deep_min=32,
                light_min=195,
                rem_min=42,
                awake_min=16,
                hrv_avg=42,
                hrv_min=27,
                hrv_max=55,
                source="demo_ble",
            )
        ]
    )
    store.upsert_hrv_samples(
        [
            HrvSampleRow(device_id=device_id, ts_ms=sl_s + k * 600_000, local_date=dip_day, hrv_ms=40 + (k % 4), source="demo_ble")
            for k in range(1, 10)
        ]
    )
    store.upsert_daily_summaries(
        [
            DailySummaryRow(
                device_id=device_id,
                day_date=dip_day,
                ts_ms=int((dip_dt + timedelta(hours=15)).timestamp() * 1000),
                steps=2180,
                hr_resting=61,
                hr_avg=77,
                hr_min=58,
                hr_max=119,
                spo2_avg=96,
                spo2_min=95,
                spo2_max=98,
                stress_avg=75,
                stress_min=44,
                stress_max=85,
                calories=1720,
                active_calories=190,
                standing=5,
                recovery_hours=24,
                vitality_current=28,
                source="demo_ble",
            )
        ]
    )
    store.upsert_activity_minutes(
        [
            ActivityMinuteRow(
                device_id=device_id,
                ts_ms=int((dip_dt + timedelta(hours=14, minutes=m)).timestamp() * 1000),
                local_date=dip_day,
                steps=0,
                heart_rate=79,
                spo2=96,
                stress=81,
                distance_cm=0,
                active_calories=1,
                energy=None,
                raw_intensity=1,
                raw_kind=1,
                source="demo_ble",
                is_worn=1,
            )
            for m in range(65)
        ]
    )
    return dip_day


def run_demo() -> dict[str, Any]:
    backend = DemoMemoryBackend()
    mm_url, sb_url = backend.start()
    try:
        with tempfile.TemporaryDirectory(prefix="miband_agent_demo_", ignore_cleanup_errors=True) as td:
            data_dir = Path(td)
            cfg = Config(
                data_dir=data_dir,
                raw_db_path=data_dir / "health_raw.db",
                inbox_dir=data_dir / "inbox",
                archive_dir=data_dir / "archive",
                timezone="Asia/Shanghai",
                device_id="miband11-demo",
                listen_host="127.0.0.1",
                listen_port=8778,
                ingest_token="",
                max_upload_bytes=10_000_000,
                watch_interval_sec=30,
                nutrition_webhook_url="http://127.0.0.1:3456/api/health-webhook",
                nutrition_webhook_token="",
                nutrition_member_id="owner",
                nutrition_source="miband11",
                nutrition_push_enabled=False,
                statebar_url=sb_url,
                statebar_token="",
                statebar_subject_id="owner",
                statebar_push_enabled=True,
                ble_adapter="hci0",
                ble_mac="",
                ble_mac_suffix="EE:FF",
                ble_authkey_file=None,
                ble_authkey_hex="",
                mrmem_url=mm_url,
                mrmem_token="",
                mrmem_user_id="health:owner",
                mrmem_scope="health:wearable",
                mrmem_compile_profile="work",
                mrmem_push_enabled=True,
                mrmem_require_approval=True,
                mrmem_approver_token="demo-owner-approver-token",
                agent_cooldown_min=120,
                agent_max_daily_wrist_alerts=4,
            )
            store = HealthRawStore(cfg.raw_db_path)
            dip_day = _seed_demo_db(store, cfg.device_id)

            clock = [datetime(2026, 12, 16, 15, 5, 0, tzinfo=TZ).timestamp()]
            mcp = MiBandMcpServer(store, cfg, now_ts_fn=lambda: clock[0])

            def rpc(req_id: int, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
                resp = mcp.handle_request({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}})
                assert resp is not None and "result" in resp, f"RPC failed: {resp}"
                return resp["result"]

            init = rpc(1, "initialize")
            tools = rpc(2, "tools/list")["tools"]
            # Governance Gate #1: Direct uncertified raw sync to MR-Mem is blocked by default!
            sync_res = rpc(3, "tools/call", {"name": "miband.sync_health_memory", "arguments": {"target": "all"}})["structuredContent"]
            # Governance Gate #2: Algorithm stages a Daily Action Record (DRAFT) -> owner approves with token -> commits -> rollback/amend
            draft_res = rpc(31, "tools/call", {"name": "miband.propose_daily_action_record", "arguments": {"date": dip_day}})["structuredContent"]
            pid = draft_res["proposal"]["proposalId"]
            unauth_approve = rpc(
                32,
                "tools/call",
                {"name": "miband.manage_memory_proposal", "arguments": {"action": "approve", "proposal_id": pid, "actor": "agent"}},
            )["structuredContent"]
            certified_res = rpc(
                33,
                "tools/call",
                {
                    "name": "miband.manage_memory_proposal",
                    "arguments": {
                        "action": "approve",
                        "proposal_id": pid,
                        "actor": "owner",
                        "approver_token": "demo-owner-approver-token",
                        "note": "行动记录核对无误认定入库",
                        "commit": True,
                    },
                },
            )["structuredContent"]
            detect_res = rpc(
                4,
                "tools/call",
                {"name": "miband.detect_physiological_anomalies", "arguments": {"date": dip_day}},
            )["structuredContent"]

            # Pass 1: Guardrail verification while sleeping
            sleep_cycle = rpc(
                5,
                "tools/call",
                {
                    "name": "miband.run_proactive_intervention",
                    "arguments": {
                        "date": dip_day,
                        "dry_run": False,
                        "_band_state_override": {"state": "SLEEP", "sleep_signal": True},
                        "_seated_min_override": 0,
                        "_away_override": False,
                    },
                },
            )["structuredContent"]

            # Pass 2: Awake & sedentary -> dispatches Mi Band 11 wrist alert & writes back to MR-Mem
            clock[0] += 60
            awake_cycle = rpc(
                6,
                "tools/call",
                {
                    "name": "miband.run_proactive_intervention",
                    "arguments": {
                        "date": dip_day,
                        "dry_run": False,
                        "_band_state_override": {"state": "AWAKE_SEDENTARY", "sleep_signal": False, "sedentary_minutes": 65},
                        "_pc_presence_override": {"active": True, "inMeeting": False},
                        "_stress_override": {"stress": 81, "fresh": True},
                        "_seated_min_override": 65,
                        "_away_override": False,
                    },
                },
            )["structuredContent"]
            queued_band_cmds = pop_mobile_outbox_commands(data_dir, app_version="1.4.10")

            # Pass 3: Re-run 2 min later -> cooldown guardrail suppresses duplicate wrist buzz
            clock[0] += 120
            cooldown_cycle = rpc(
                7,
                "tools/call",
                {
                    "name": "miband.run_proactive_intervention",
                    "arguments": {
                        "date": dip_day,
                        "dry_run": False,
                        "_band_state_override": {"state": "AWAKE_SEDENTARY", "sleep_signal": False, "sedentary_minutes": 67},
                        "_pc_presence_override": {"active": True, "inMeeting": False},
                        "_stress_override": {"stress": 81, "fresh": True},
                        "_seated_min_override": 67,
                        "_away_override": False,
                    },
                },
            )["structuredContent"]

            # Pass 4: Recall MR-Mem again to prove closed-loop episodic writeback is now retrievable
            recall_after = rpc(
                8,
                "tools/call",
                {"name": "miband.recall_health_memory", "arguments": {"query": "主动健康干预回执"}},
            )["structuredContent"]

            return {
                "server": init["serverInfo"],
                "protocolVersion": init["protocolVersion"],
                "toolCount": len(tools),
                "memorySync": {
                    "directMrmemBlockedByGate": bool((sync_res["mrmem"]["details"] or [{}])[0].get("blocked")),
                    "statebarPushed": sync_res["statebar"]["pushed_ok"],
                    "proposalId": pid,
                    "unauthAgentApproveBlocked": not unauth_approve["ok"],
                    "certifiedStatus": certified_res["proposal"]["status"],
                    "certifiedSessionId": certified_res["proposal"]["mrmem"]["sessionId"],
                },
                "detection": {
                    "date": detect_res["date"],
                    "readinessScore": detect_res["readinessScore"],
                    "ewmaBaseline": detect_res["ewmaBaseline"],
                    "anomalies": detect_res["anomalies"],
                },
                "guardrailSleepPass": {
                    "suppressedBy": sleep_cycle["guardrail"]["suppressedBy"],
                    "channel": sleep_cycle["decision"]["channel"],
                    "wristQueued": sleep_cycle["dispatch"]["wristQueued"],
                },
                "proactiveAwakePass": {
                    "traceId": awake_cycle["traceId"],
                    "reasoner": awake_cycle["reasoner"],
                    "memoryHitsUsed": awake_cycle["memoryContext"]["mrmem"]["hitCount"],
                    "decision": awake_cycle["decision"],
                    "outboxCommandsDeliveredToBandBridge": queued_band_cmds,
                    "mrmemWritebackOk": awake_cycle["memoryWriteback"]["mrmem"]["ok"],
                    "statebarWritebackOk": awake_cycle["memoryWriteback"]["statebar"]["ok"],
                },
                "guardrailCooldownPass": {
                    "suppressedBy": cooldown_cycle["guardrail"]["suppressedBy"],
                    "wristQueued": cooldown_cycle["dispatch"]["wristQueued"],
                },
                "closedLoopMemoryRecall": {
                    "hitCount": recall_after["mrmem"]["hitCount"],
                    "matchedTraceInLongTermMemory": any(
                        awake_cycle["traceId"] in h["text"] for h in recall_after["mrmem"]["hits"]
                    ),
                    "latestHit": recall_after["mrmem"]["hits"][0]["text"] if recall_after["mrmem"]["hits"] else "",
                },
            }
    finally:
        gc.collect()
        backend.stop()


def main() -> int:
    parser = argparse.ArgumentParser(description="Run end-to-end Wearable AI + MCP + MR-Mem closed-loop demo")
    parser.add_argument("--json", action="store_true", help="Print full machine-readable JSON transcript")
    args = parser.parse_args()

    result = run_demo()
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    print("=== Mi Band 11 x MCP x MR-Mem Proactive Health Agent Closed-Loop Demo ===")
    print(f"1. MCP Handshake   : {result['server']['name']} v{result['server']['version']} (MCP {result['protocolVersion']}, {result['toolCount']} tools)")
    ms = result["memorySync"]
    print(
        f"2. Admission Gate  : directBlocked={ms['directMrmemBlockedByGate']} | "
        f"agentSelfApproveBlocked={ms['unauthAgentApproveBlocked']} | "
        f"certified={ms['certifiedStatus']} ({ms['certifiedSessionId']}) | Statebar={ms['statebarPushed']}d"
    )
    det = result["detection"]
    print(f"3. EWMA Detection  : date={det['date']} readiness={det['readinessScore']}/100 | baseline HRV={det['ewmaBaseline']['sleepHrvMs']}ms RHR={det['ewmaBaseline']['rhrBpm']}bpm")
    for a in det["anomalies"]:
        print(f"   - [{a['severity'].upper()}] {a['code']}: {a['evidence']}")
    slp = result["guardrailSleepPass"]
    print(f"4. Sleep Guardrail : suppressedBy={slp['suppressedBy']} -> channel={slp['channel']} wristQueued={slp['wristQueued']}")
    awk = result["proactiveAwakePass"]
    dec = awk["decision"]
    print(f"5. Proactive Act   : trace={awk['traceId']} reasoner={awk['reasoner']} memHits={awk['memoryHitsUsed']} -> channel={dec['channel']}")
    print(f"   Wrist Alert     : [{dec['wrist_title']}] {dec['wrist_body']}")
    print(f"   Action / RPK    : {dec['recommended_action']} / launchRpk={dec['launch_rpk'] or 'none'}")
    print(f"   Memory Writeback: MR-Mem ok={awk['mrmemWritebackOk']} | Statebar ok={awk['statebarWritebackOk']}")
    cd = result["guardrailCooldownPass"]
    print(f"6. Cooldown Guard  : suppressedBy={cd['suppressedBy']} -> wristQueued={cd['wristQueued']}")
    cl = result["closedLoopMemoryRecall"]
    print(f"7. Closed-Loop Qry : hits={cl['hitCount']} traceRecalled={cl['matchedTraceInLongTermMemory']}")
    print(f"   Recalled Text   : {cl['latestHit'][:160]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
