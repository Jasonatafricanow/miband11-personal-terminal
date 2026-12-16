"""End-to-end tests for MR-Mem Production Admission Governance (Action Record -> Auth Approval -> Commit -> Physical Purge Rollback & Amend)."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from miband_sync.config import Config
from miband_sync.mcp_server import MiBandMcpServer
from miband_sync.memory_bridge import MrMemClient, sync_days_to_mrmem
from miband_sync.memory_governance import (
    amend_action_proposal,
    approve_and_commit_proposal,
    edit_action_proposal,
    generate_action_record_proposal,
    get_action_proposal,
    reject_action_proposal,
    rollback_action_proposal,
)
from miband_sync.raw_store import (
    ActivityMinuteRow,
    DailySummaryRow,
    HealthRawStore,
    HrvSampleRow,
    SleepSessionRow,
)
from miband_sync.web_console import make_console_handler

TZ = ZoneInfo("Asia/Shanghai")


class _PurgeableMockMrMem:
    """In-process TrueSpan v4.1.1 server supporting /add, /search, and physical session /purge."""

    def __init__(self, *, token: str = "mm-prod-tok") -> None:
        self.token = token
        self.fail_purge = False
        self.adds: list[dict[str, Any]] = []
        self.purges: list[dict[str, Any]] = []
        self.records: list[dict[str, Any]] = []
        self._srv: ThreadingHTTPServer | None = None

    def start(self) -> str:
        outer = self

        class Handler(BaseHTTPRequestHandler):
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
                if outer.token and (self.headers.get("Authorization") or "").strip() != f"Bearer {outer.token}":
                    self._send(401, {"error": "unauthorized"})
                    return
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or "0")).decode("utf-8"))
                if self.path == "/v1/memory/add":
                    outer.adds.append(body)
                    txt = " ".join(str(m.get("content") or "") for m in (body.get("messages") or []))
                    wid = f"win-{len(outer.adds)}"
                    outer.records.append(
                        {
                            "global_id": wid,
                            "user_id": body.get("user_id"),
                            "scope": body.get("scope"),
                            "session_id": body.get("session_id"),
                            "source_kind": body.get("source_kind"),
                            "text": txt,
                            "timestamp": body.get("occurred_at_hint") or "",
                        }
                    )
                    self._send(
                        200,
                        {
                            "status": "committed",
                            "window_id": wid,
                            "idempotent_hit": False,
                            "engine_mode": "truespan_v41",
                        },
                    )
                    return
                if self.path == "/v1/memory/purge":
                    outer.purges.append(body)
                    if outer.fail_purge:
                        self._send(503, {"error": "simulated purge failure"})
                        return
                    sid = str(body.get("session_id") or "")
                    uid = str(body.get("user_id") or "")
                    sc = str(body.get("scope") or "")
                    before = len(outer.records)
                    outer.records = [
                        r
                        for r in outer.records
                        if not (r["session_id"] == sid and r["user_id"] == uid and (not sc or r["scope"] == sc))
                    ]
                    removed = before - len(outer.records)
                    self._send(
                        200,
                        {
                            "ok": True,
                            "purged_spans": removed,
                            "retracted_sbs": removed,
                            "session_id": sid,
                            "strict_retract_contaminated_sb": bool(body.get("strict_retract_contaminated_sb")),
                        },
                    )
                    return
                if self.path == "/v1/memory/search":
                    q = str(body.get("query") or "")
                    uid = str(body.get("user_id") or "")
                    sc = str(body.get("scope") or "")
                    matched = [
                        r
                        for r in outer.records
                        if r["user_id"] == uid and (not sc or r["scope"] == sc) and (not q or q in r["text"])
                    ]
                    self._send(
                        200,
                        {
                            "engine_mode": "truespan_v41",
                            "abstained": len(matched) == 0,
                            "summaries": matched,
                            "spans": [],
                            "standing_blocks": [],
                            "data": [{"id": r["global_id"], "text": r["text"]} for r in matched],
                        },
                    )
                    return
                self._send(404, {"error": "not found"})

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._srv.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{self._srv.server_address[1]}"

    def stop(self) -> None:
        if self._srv:
            self._srv.shutdown()
            self._srv.server_close()


def _make_cfg(tmp_path: Path, *, mrmem_url: str, approver_token: str = "owner-secret-99") -> Config:
    return Config(
        data_dir=tmp_path,
        raw_db_path=tmp_path / "health_raw.db",
        inbox_dir=tmp_path / "inbox",
        archive_dir=tmp_path / "archive",
        timezone="Asia/Shanghai",
        device_id="miband11-demo",
        listen_host="127.0.0.1",
        listen_port=8778,
        ingest_token="",
        max_upload_bytes=10_000_000,
        watch_interval_sec=30,
        nutrition_webhook_url="http://127.0.0.1:1/api/health-webhook",
        nutrition_webhook_token="",
        nutrition_member_id="owner",
        nutrition_source="miband11",
        nutrition_push_enabled=False,
        statebar_url="http://127.0.0.1:1/v1/observe",
        statebar_token="",
        statebar_subject_id="owner",
        statebar_push_enabled=False,
        ble_adapter="hci0",
        ble_mac="",
        ble_mac_suffix="EE:FF",
        ble_authkey_file=None,
        ble_authkey_hex="",
        mrmem_url=mrmem_url,
        mrmem_token="mm-prod-tok",
        mrmem_user_id="health:owner",
        mrmem_scope="health:wearable",
        mrmem_compile_profile="work",
        mrmem_push_enabled=True,
        mrmem_require_approval=True,
        mrmem_approver_token=approver_token,
    )


def _seed_day(store: HealthRawStore, device_id: str = "miband11-demo") -> str:
    day = "2026-12-16"
    dt = datetime(2026, 12, 16, 0, 0, 0, tzinfo=TZ)
    sl_s = int((dt + timedelta(hours=1)).timestamp() * 1000)
    sl_e = int((dt + timedelta(hours=7, minutes=30)).timestamp() * 1000)
    store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id=device_id,
                start_ts_ms=sl_s,
                wakeup_ts_ms=sl_e,
                into_bed_ts_ms=sl_s,
                wake_date=day,
                is_awake=0,
                total_min=390,
                deep_min=85,
                light_min=220,
                rem_min=75,
                awake_min=10,
                hrv_avg=58,
                hrv_min=38,
                hrv_max=82,
                source="nas_ble",
            )
        ]
    )
    store.upsert_hrv_samples(
        [HrvSampleRow(device_id=device_id, ts_ms=sl_s + k * 600_000, local_date=day, hrv_ms=58, source="nas_ble") for k in range(1, 8)]
    )
    store.upsert_daily_summaries(
        [
            DailySummaryRow(
                device_id=device_id,
                day_date=day,
                ts_ms=int((dt + timedelta(hours=20)).timestamp() * 1000),
                steps=5200,
                hr_resting=56,
                hr_avg=70,
                hr_min=52,
                hr_max=120,
                spo2_avg=97,
                spo2_min=95,
                spo2_max=99,
                stress_avg=40,
                stress_min=24,
                stress_max=66,
                calories=2050,
                active_calories=320,
                standing=10,
                recovery_hours=0,
                vitality_current=55,
                source="nas_ble",
            )
        ]
    )
    # 15 min brisk walk burst around 10:00..10:15
    store.upsert_activity_minutes(
        [
            ActivityMinuteRow(
                device_id=device_id,
                ts_ms=int((dt + timedelta(hours=10, minutes=m)).timestamp() * 1000),
                local_date=day,
                steps=95,
                heart_rate=102,
                spo2=97,
                stress=35,
                distance_cm=7000,
                active_calories=5,
                energy=None,
                raw_intensity=3,
                raw_kind=1,
                source="nas_ble",
                is_worn=1,
            )
            for m in range(15)
        ]
    )
    return day


def test_direct_mrmem_write_blocked_by_default_approval_gate(tmp_path: Path) -> None:
    mm = _PurgeableMockMrMem()
    url = mm.start()
    try:
        cfg = _make_cfg(tmp_path, mrmem_url=url)
        store = HealthRawStore(cfg.raw_db_path)
        _seed_day(store, cfg.device_id)

        # Direct uncertified raw sync MUST be blocked when mrmem_require_approval=True (default)
        res = sync_days_to_mrmem(store, cfg)
        assert res.pushed_ok == 0
        assert res.details[0]["blocked"] is True
        assert res.details[0]["reason"] == "approval_required"
        assert len(mm.adds) == 0
    finally:
        mm.stop()


def test_full_governance_lifecycle_edit_approve_failclosed_rollback_and_amend(tmp_path: Path) -> None:
    mm = _PurgeableMockMrMem()
    url = mm.start()
    try:
        cfg = _make_cfg(tmp_path, mrmem_url=url)
        store = HealthRawStore(cfg.raw_db_path)
        day = _seed_day(store, cfg.device_id)

        # 1. Algorithm generates DRAFT Action Record -> NEVER touches MR-Mem
        gen = generate_action_record_proposal(store, cfg, day_date=day)
        assert gen["ok"] is True
        prop = gen["proposal"]
        pid_r1 = prop["proposalId"]
        assert prop["status"] == "DRAFT"
        assert prop["revision"] == 1
        assert len(prop["currentPayload"]["segments"]) >= 2
        assert len(mm.adds) == 0

        # 2. Owner edits a misclassified segment before approving (originalPayload preserved for diff)
        edited = edit_action_proposal(
            store,
            pid_r1,
            edits={
                "updateSegments": [{"index": 1, "kind": "outing", "label": "去球场买水（修正步行误判）", "place": "小区"}],
                "ownerNote": "上午步行实际为出门买水，非锻炼",
            },
            actor="owner",
            reason="修正算法步行标签",
        )
        assert edited["ok"] is True
        assert edited["proposal"]["status"] == "EDITED"
        assert edited["proposal"]["hasEdits"] is True
        assert "去球场买水" in edited["proposal"]["narrativeText"]
        assert "去球场买水" not in json.dumps(edited["proposal"]["originalPayload"], ensure_ascii=False)
        assert len(mm.adds) == 0

        # 3. Owner approves & commits -> writes user_authored episode to MR-Mem under revision session_id
        app_res = approve_and_commit_proposal(store, cfg, pid_r1, actor="owner", note="核对无误认定入库", commit_to_mrmem=True)
        assert app_res["ok"] is True
        p1 = app_res["proposal"]
        assert p1["status"] == "COMMITTED"
        assert p1["mrmem"]["sessionId"] == f"miband11-action-{day}-r1"
        assert len(mm.adds) == 1
        assert mm.adds[0]["source_kind"] == "user_authored"

        client = MrMemClient.from_config(cfg)
        assert client.search("去球场买水")["hitCount"] == 1

        # 4. Cannot blindly edit a COMMITTED proposal without rollback/amend
        bad_edit = edit_action_proposal(store, pid_r1, edits={"ownerNote": "illegal"}, actor="owner")
        assert bad_edit["ok"] is False

        # 5. Rollback fail-closed check: if MR-Mem purge fails (503), status becomes ROLLBACK_PENDING (never lies!)
        mm.fail_purge = True
        rb_fail = rollback_action_proposal(store, cfg, pid_r1, actor="owner", reason="发现上午时间段记错")
        assert rb_fail["ok"] is False
        assert rb_fail["retryable"] is True
        assert rb_fail["proposal"]["status"] == "ROLLBACK_PENDING"

        # 6. Once MR-Mem purge recovers, atomic amend purges r1 & commits clean r2 with zero stale r1 remnants!
        mm.fail_purge = False
        amend_res = amend_action_proposal(
            store,
            cfg,
            pid_r1,
            edits={
                "dropSegmentIndices": [1],
                "appendSegments": [{"kind": "desk_work", "start": "10:00", "end": "11:30", "durationMin": 90, "label": "书房架构评审", "place": "书房"}],
                "ownerNote": "已修正：10:00-11:30 实际在书房评审",
            },
            actor="owner",
            reason="删除误判外出并补录书房评审",
            auto_approve=True,
            auto_commit=True,
        )
        assert amend_res["ok"] is True
        assert amend_res["supersededProposalId"] == pid_r1
        p2 = amend_res["proposal"]
        assert p2["revision"] == 2
        assert p2["status"] == "COMMITTED"
        assert p2["supersedesProposalId"] == pid_r1
        assert p2["mrmem"]["sessionId"] == f"miband11-action-{day}-r2"

        # Old r1 is SUPERSEDED locally AND physically purged from MR-Mem!
        old_after = get_action_proposal(store, pid_r1)["proposal"]
        assert old_after["status"] == "SUPERSEDED"
        assert client.search("去球场买水")["hitCount"] == 0
        assert client.search("书房架构评审")["hitCount"] == 1
        assert any(p["session_id"] == f"miband11-action-{day}-r1" and p["strict_retract_contaminated_sb"] for p in mm.purges)

        # 7. Independent rollback of r2 leaves MR-Mem completely clean
        rb_ok = rollback_action_proposal(store, cfg, p2["proposalId"], actor="owner", reason="撤回测试入库")
        assert rb_ok["ok"] is True
        assert rb_ok["proposal"]["status"] == "ROLLED_BACK"
        assert client.search("书房架构评审")["hitCount"] == 0
    finally:
        mm.stop()


def test_http_and_mcp_enforce_approver_token_preventing_self_certification(tmp_path: Path) -> None:
    mm = _PurgeableMockMrMem()
    mm_url = mm.start()
    web_srv: ThreadingHTTPServer | None = None
    try:
        cfg = _make_cfg(tmp_path, mrmem_url=mm_url, approver_token="strict-owner-token")
        store = HealthRawStore(cfg.raw_db_path)
        day = _seed_day(store, cfg.device_id)

        # --- MCP gate: Agent can propose DRAFT, CANNOT self-approve without approver_token ---
        mcp = MiBandMcpServer(store, cfg)
        draft_res = mcp.call_tool("miband.propose_daily_action_record", {"date": day})
        pid = draft_res["proposal"]["proposalId"]
        assert draft_res["proposal"]["status"] == "DRAFT"

        unauth_mcp = mcp.call_tool("miband.manage_memory_proposal", {"action": "approve", "proposal_id": pid, "actor": "agent"})
        assert unauth_mcp["ok"] is False
        assert unauth_mcp["error"] == "approver_token_required"
        assert len(mm.adds) == 0

        # --- HTTP gate: Even loopback 127.0.0.1 MUST supply X-Approver-Token when configured ---
        web_srv = ThreadingHTTPServer(("127.0.0.1", 0), make_console_handler(cfg, store))
        port = web_srv.server_address[1]
        threading.Thread(target=web_srv.serve_forever, daemon=True).start()

        def _post(path: str, body: dict[str, Any], token: str = "") -> tuple[int, dict[str, Any]]:
            hdrs = {"Content-Type": "application/json"}
            if token:
                hdrs["X-Approver-Token"] = token
            req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=json.dumps(body).encode("utf-8"), headers=hdrs, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=5) as r:
                    return r.status, json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode("utf-8"))

        code_no_tok, body_no_tok = _post("/api/memory/proposals/approve", {"proposalId": pid, "actor": "rogue"})
        assert code_no_tok == 401
        assert body_no_tok["error"] == "approver_token_required"

        code_ok, body_ok = _post("/api/memory/proposals/approve", {"proposalId": pid, "actor": "owner", "commit": True}, token="strict-owner-token")
        assert code_ok == 200
        assert body_ok["proposal"]["status"] == "COMMITTED"

        # Rollback via HTTP also requires X-Approver-Token
        code_rb_no, _ = _post("/api/memory/proposals/rollback", {"proposalId": pid, "reason": "test"})
        assert code_rb_no == 401

        code_rb_ok, body_rb_ok = _post("/api/memory/proposals/rollback", {"proposalId": pid, "reason": "主人撤回核验"}, token="strict-owner-token")
        assert code_rb_ok == 200
        assert body_rb_ok["proposal"]["status"] == "ROLLED_BACK"

        # Reject path test on fresh draft
        gen2 = generate_action_record_proposal(store, cfg, day_date=day, force_new=True)
        rej = reject_action_proposal(store, gen2["proposal"]["proposalId"], actor="owner", reason="测试草稿作废")
        assert rej["ok"] is True
        assert rej["proposal"]["status"] == "REJECTED"
    finally:
        if web_srv:
            web_srv.shutdown()
            web_srv.server_close()
        mm.stop()
