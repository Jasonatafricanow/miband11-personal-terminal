"""End-to-end tests for MCP Server, MR-Mem TrueSpan v4.1.1 / Statebar bridges, and Proactive Health Agent."""

from __future__ import annotations

import io
import json
import threading
import time
import urllib.request
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from miband_sync.config import Config
from miband_sync.football_web import make_football_handler
from miband_sync.intervention_agent import (
    compute_ewma_readiness,
    detect_physiological_anomalies,
    load_intervention_ledger,
    run_proactive_health_cycle,
)
from miband_sync.mcp_server import MCP_PROTOCOL_VERSION, MiBandMcpServer
from miband_sync.memory_bridge import (
    MrMemClient,
    StatebarClient,
    sync_days_to_mrmem,
    sync_days_to_statebar,
)
from miband_sync.mobile_bridge import pop_mobile_outbox_commands
from miband_sync.raw_store import (
    ActivityMinuteRow,
    DailySummaryRow,
    HealthRawStore,
    HrvSampleRow,
    SleepSessionRow,
)

TZ = ZoneInfo("Asia/Shanghai")


class _MockMemoryServers:
    """In-process TrueSpan v4.1.1 MR-Mem + Statebar-MCP HTTP servers for deterministic testing."""

    def __init__(self, *, require_mrmem_token: str = "test-mrmem-token") -> None:
        self.require_mrmem_token = require_mrmem_token
        self.mrmem_adds: list[dict[str, Any]] = []
        self.mrmem_searches: list[dict[str, Any]] = []
        self.mrmem_request_ids: set[str] = set()
        self.mrmem_records: list[dict[str, Any]] = []
        self.statebar_observes: list[dict[str, Any]] = []
        self.statebar_states: list[dict[str, Any]] = [
            {"category": "routine", "key": "work_mode", "value": "deep_focus", "certainty": "confirmed"}
        ]
        self._mrmem_srv: ThreadingHTTPServer | None = None
        self._sb_srv: ThreadingHTTPServer | None = None

    def seed_memory(self, *, user_id: str, scope: str, text: str, timestamp: str = "2026-12-10T22:00:00+08:00") -> None:
        self.mrmem_records.append(
            {
                "global_id": f"sb-{len(self.mrmem_records) + 1}",
                "user_id": user_id,
                "scope": scope,
                "session_id": "seed-session",
                "text": text,
                "timestamp": timestamp,
                "facets": ["health_preference", "recovery"],
            }
        )

    def start(self) -> tuple[str, str]:
        outer = self

        class MrMemHandler(BaseHTTPRequestHandler):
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
                    self._send(200, {"status": "ok", "healthy": True, "engine_mode": "truespan_v41", "schema_version": "v4.1.1"})
                    return
                self._send(404, {"error": "not found"})

            def do_POST(self) -> None:
                if outer.require_mrmem_token:
                    auth = (self.headers.get("Authorization") or "").strip()
                    if auth != f"Bearer {outer.require_mrmem_token}":
                        self._send(401, {"error": "unauthorized"})
                        return
                length = int(self.headers.get("Content-Length") or "0")
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                if self.path == "/v1/memory/add":
                    outer.mrmem_adds.append(payload)
                    req_id = str(payload.get("request_id") or "")
                    dup = bool(req_id and req_id in outer.mrmem_request_ids)
                    if req_id:
                        outer.mrmem_request_ids.add(req_id)
                    if not dup:
                        merged = " ".join(str(m.get("content") or "") for m in (payload.get("messages") or []))
                        outer.mrmem_records.append(
                            {
                                "global_id": f"sb-{len(outer.mrmem_records) + 1}",
                                "user_id": str(payload.get("user_id") or ""),
                                "scope": str(payload.get("scope") or ""),
                                "session_id": str(payload.get("session_id") or ""),
                                "text": merged,
                                "timestamp": str(payload.get("occurred_at_hint") or ""),
                                "facets": list(payload.get("facets") or []),
                            }
                        )
                    self._send(
                        200,
                        {
                            "status": "committed",
                            "idempotent_hit": dup,
                            "engine_mode": "truespan_v41",
                            "user_id": payload.get("user_id"),
                            "session_id": payload.get("session_id"),
                        },
                    )
                    return
                if self.path == "/v1/memory/search":
                    outer.mrmem_searches.append(payload)
                    uid = str(payload.get("user_id") or "")
                    scope = str(payload.get("scope") or "")
                    q = str(payload.get("query") or "")
                    tokens = [t for t in q.split() if len(t) >= 2]
                    matched = []
                    for rec in outer.mrmem_records:
                        if rec["user_id"] != uid:
                            continue
                        if scope and rec["scope"] != scope:
                            continue
                        if not tokens or any(tok.lower() in rec["text"].lower() for tok in tokens):
                            matched.append(rec)
                    self._send(
                        200,
                        {
                            "engine_mode": "truespan_v41",
                            "retrieval_mode": "hybrid_mock",
                            "abstained": len(matched) == 0,
                            "summaries": matched,
                            "spans": [],
                            "standing_blocks": [],
                            "data": [{"id": m["global_id"], "text": m["text"], "timestamp": m["timestamp"]} for m in matched],
                        },
                    )
                    return
                self._send(404, {"error": "not found"})

        class StatebarHandler(BaseHTTPRequestHandler):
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
                    self._send(200, {"subject_id": "owner", "snapshot": "近期作息规律，偏爱 1 分钟呼吸引导与温水补水。"})
                    return
                if self.path.startswith("/v1/state"):
                    self._send(200, {"subject_id": "owner", "states": outer.statebar_states})
                    return
                self._send(404, {"error": "not found"})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                if self.path == "/v1/observe":
                    # Enforce exact Statebar contract: source must be a dict
                    if not isinstance(payload.get("source"), dict):
                        self._send(400, {"error": "source must be object"})
                        return
                    outer.statebar_observes.append(payload)
                    self._send(200, {"ok": True, "event_id": payload.get("event_id"), "ingested": True})
                    return
                self._send(404, {"error": "not found"})

        self._mrmem_srv = ThreadingHTTPServer(("127.0.0.1", 0), MrMemHandler)
        self._sb_srv = ThreadingHTTPServer(("127.0.0.1", 0), StatebarHandler)
        threading.Thread(target=self._mrmem_srv.serve_forever, daemon=True).start()
        threading.Thread(target=self._sb_srv.serve_forever, daemon=True).start()
        return (
            f"http://127.0.0.1:{self._mrmem_srv.server_address[1]}",
            f"http://127.0.0.1:{self._sb_srv.server_address[1]}/v1/observe",
        )

    def stop(self) -> None:
        if self._mrmem_srv:
            self._mrmem_srv.shutdown()
            self._mrmem_srv.server_close()
        if self._sb_srv:
            self._sb_srv.shutdown()
            self._sb_srv.server_close()


def _make_config(
    tmp_path: Path,
    *,
    mrmem_url: str = "http://127.0.0.1:8882",
    mrmem_token: str = "test-mrmem-token",
    statebar_url: str = "http://127.0.0.1:8765/v1/observe",
) -> Config:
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
        nutrition_webhook_url="http://127.0.0.1:3456/api/health-webhook",
        nutrition_webhook_token="",
        nutrition_member_id="owner",
        nutrition_source="miband11",
        nutrition_push_enabled=False,
        statebar_url=statebar_url,
        statebar_token="",
        statebar_subject_id="owner",
        statebar_push_enabled=True,
        ble_adapter="hci0",
        ble_mac="",
        ble_mac_suffix="EE:FF",
        ble_authkey_file=None,
        ble_authkey_hex="",
        mrmem_url=mrmem_url,
        mrmem_token=mrmem_token,
        mrmem_user_id="health:owner",
        mrmem_scope="health:wearable",
        mrmem_compile_profile="work",
        mrmem_push_enabled=True,
        mrmem_require_approval=False,
        agent_cooldown_min=120,
        agent_max_daily_wrist_alerts=3,
    )


def _seed_wearable_history(store: HealthRawStore, device_id: str = "miband11-demo") -> str:
    """Seed 10 healthy baseline days + 1 physiological dip day (2026-12-16)."""
    base_day = datetime(2026, 12, 6, 0, 0, 0, tzinfo=TZ)
    for i in range(10):
        dt = base_day + timedelta(days=i)
        day_str = dt.strftime("%Y-%m-%d")
        sl_start = int((dt + timedelta(hours=0, minutes=15)).timestamp() * 1000)
        sl_end = int((dt + timedelta(hours=7, minutes=45)).timestamp() * 1000)
        store.upsert_sleep_sessions(
            [
                SleepSessionRow(
                    device_id=device_id,
                    start_ts_ms=sl_start,
                    wakeup_ts_ms=sl_end,
                    into_bed_ts_ms=sl_start,
                    wake_date=day_str,
                    is_awake=0,
                    total_min=450,
                    deep_min=105,
                    light_min=245,
                    rem_min=90,
                    awake_min=10,
                    hrv_avg=62,
                    hrv_min=42,
                    hrv_max=88,
                    source="nas_ble",
                )
            ]
        )
        store.upsert_hrv_samples(
            [
                HrvSampleRow(
                    device_id=device_id,
                    ts_ms=sl_start + k * 600_000,
                    local_date=day_str,
                    hrv_ms=60 + (k % 5),
                    source="nas_ble",
                )
                for k in range(1, 12)
            ]
        )
        store.upsert_daily_summaries(
            [
                DailySummaryRow(
                    device_id=device_id,
                    day_date=day_str,
                    ts_ms=int((dt + timedelta(hours=21)).timestamp() * 1000),
                    steps=7800,
                    hr_resting=54,
                    hr_avg=68,
                    hr_min=50,
                    hr_max=124,
                    spo2_avg=98,
                    spo2_min=96,
                    spo2_max=99,
                    stress_avg=38,
                    stress_min=20,
                    stress_max=60,
                    calories=2100,
                    active_calories=380,
                    standing=11,
                    recovery_hours=0,
                    vitality_current=60,
                    source="nas_ble",
                )
            ]
        )

    # Target day: 2026-12-16 with acute sleep debt + HRV drop (-32%) + RHR spike (+7 bpm) + high stress
    dip_dt = datetime(2026, 12, 16, 0, 0, 0, tzinfo=TZ)
    dip_day = "2026-12-16"
    sl_start = int((dip_dt + timedelta(hours=2, minutes=30)).timestamp() * 1000)
    sl_end = int((dip_dt + timedelta(hours=7, minutes=10)).timestamp() * 1000)
    store.upsert_sleep_sessions(
        [
            SleepSessionRow(
                device_id=device_id,
                start_ts_ms=sl_start,
                wakeup_ts_ms=sl_end,
                into_bed_ts_ms=sl_start,
                wake_date=dip_day,
                is_awake=0,
                total_min=280,
                deep_min=30,
                light_min=195,
                rem_min=40,
                awake_min=15,
                hrv_avg=42,
                hrv_min=28,
                hrv_max=56,
                source="nas_ble",
            )
        ]
    )
    store.upsert_hrv_samples(
        [
            HrvSampleRow(
                device_id=device_id,
                ts_ms=sl_start + k * 600_000,
                local_date=dip_day,
                hrv_ms=40 + (k % 5),
                source="nas_ble",
            )
            for k in range(1, 10)
        ]
    )
    store.upsert_daily_summaries(
        [
            DailySummaryRow(
                device_id=device_id,
                day_date=dip_day,
                ts_ms=int((dip_dt + timedelta(hours=15)).timestamp() * 1000),
                steps=2100,
                hr_resting=61,
                hr_avg=76,
                hr_min=59,
                hr_max=118,
                spo2_avg=96,
                spo2_min=95,
                spo2_max=98,
                stress_avg=74,
                stress_min=45,
                stress_max=86,
                calories=1700,
                active_calories=180,
                standing=5,
                recovery_hours=24,
                vitality_current=30,
                source="nas_ble",
            )
        ]
    )
    # 65 minutes of awake sedentary high-stress minutes around 14:00..15:05
    act_rows = []
    for m in range(65):
        ts_ms = int((dip_dt + timedelta(hours=14, minutes=m)).timestamp() * 1000)
        act_rows.append(
            ActivityMinuteRow(
                device_id=device_id,
                ts_ms=ts_ms,
                local_date=dip_day,
                steps=0,
                heart_rate=78,
                spo2=96,
                stress=82,
                distance_cm=0,
                active_calories=1,
                energy=None,
                raw_intensity=1,
                raw_kind=1,
                source="nas_ble",
                is_worn=1,
            )
        )
    store.upsert_activity_minutes(act_rows)
    return dip_day


def test_mrmem_and_statebar_idempotent_sync_and_tenant_isolation(tmp_path: Path) -> None:
    mocks = _MockMemoryServers()
    mm_url, sb_url = mocks.start()
    try:
        cfg = _make_config(tmp_path, mrmem_url=mm_url, statebar_url=sb_url)
        store = HealthRawStore(cfg.raw_db_path)
        dip_day = _seed_wearable_history(store, cfg.device_id)

        # First sync pushes all 11 days
        mm_res1 = sync_days_to_mrmem(store, cfg)
        assert mm_res1.pushed_ok == 11
        assert mm_res1.pushed_failed == 0
        assert all(req["user_id"] == "health:owner" and req["scope"] == "health:wearable" for req in mocks.mrmem_adds)
        assert all(req["source_kind"] == "tool_log" for req in mocks.mrmem_adds)

        # Second sync skips all unchanged days via SQLite idempotency ledger
        mm_res2 = sync_days_to_mrmem(store, cfg)
        assert mm_res2.pushed_ok == 0
        assert mm_res2.skipped_unchanged == 11

        # Statebar sync uses exact object `source` schema and is also idempotent
        sb_res1 = sync_days_to_statebar(store, cfg)
        assert sb_res1.pushed_ok == 11
        assert all(isinstance(ev["source"], dict) and ev["source"]["type"] == "health" for ev in mocks.statebar_observes)
        sb_res2 = sync_days_to_statebar(store, cfg)
        assert sb_res2.pushed_ok == 0
        assert sb_res2.skipped_unchanged == 11

        # Tenant isolation check: searching as another user sees zero health records
        other_client = MrMemClient(base_url=mm_url, token="test-mrmem-token", user_id="other:tenant", scope="health:wearable")
        other_search = other_client.search("HRV")
        assert other_search["ok"] is True
        assert other_search["hitCount"] == 0

        owner_client = MrMemClient.from_config(cfg)
        owner_search = owner_client.search(f"{dip_day} HRV")
        assert owner_search["ok"] is True
        assert owner_search["hitCount"] >= 1
    finally:
        mocks.stop()


def test_ewma_readiness_and_multi_signal_anomaly_detection(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    store = HealthRawStore(cfg.raw_db_path)
    dip_day = _seed_wearable_history(store, cfg.device_id)

    rd = compute_ewma_readiness(store, cfg, as_of_date=dip_day)
    assert rd["baselineSampleDays"]["hrv"] == 10
    assert rd["ewmaBaseline"]["sleepHrvMs"] is not None
    assert 60.0 <= rd["ewmaBaseline"]["sleepHrvMs"] <= 64.0  # dip day excluded from baseline
    assert rd["ewmaBaseline"]["rhrBpm"] == 54.0
    assert rd["readinessScore"] < 50
    assert rd["readinessTier"] in ("strained", "recovery_needed")

    eval_ts = datetime(2026, 12, 16, 15, 5, 0, tzinfo=TZ).timestamp()
    det = detect_physiological_anomalies(
        store,
        cfg,
        as_of_date=dip_day,
        now_ts=eval_ts,
        band_state_override={"state": "AWAKE_SEDENTARY", "sleep_signal": False, "sedentary_minutes": 65},
        stress_override={"stress": 82, "fresh": True},
        seated_min_override=65,
    )
    codes = {a["code"] for a in det["anomalies"]}
    assert {"hrv_drop", "rhr_spike", "sleep_debt", "acute_stress_sedentary"} <= codes
    assert det["highestSeverity"] == "high"


def test_closed_loop_guardrails_override_llm_and_writeback_memory(tmp_path: Path) -> None:
    mocks = _MockMemoryServers()
    mm_url, sb_url = mocks.start()
    try:
        cfg = _make_config(tmp_path, mrmem_url=mm_url, statebar_url=sb_url)
        store = HealthRawStore(cfg.raw_db_path)
        dip_day = _seed_wearable_history(store, cfg.device_id)

        # Seed prior owner preference in MR-Mem isolated health scope
        mocks.seed_memory(
            user_id="health:owner",
            scope="health:wearable",
            text="历史恢复记录：上次睡眠 HRV 跌破 45ms 且高压力久坐时，1分钟呼吸引导加250ml补水并取消高强度减量训练效果最佳。",
        )

        eval_ts = datetime(2026, 12, 16, 15, 5, 0, tzinfo=TZ).timestamp()

        # 1. Sleep guardrail MUST override even an LLM that explicitly requests band_wrist!
        def aggressive_llm(_sys: str, _usr: str) -> dict[str, Any]:
            return {
                "should_intervene": True,
                "urgency": "high",
                "channel": "band_wrist",
                "wrist_title": "立即起身",
                "wrist_body": "HRV 偏低，请立刻做呼吸训练。",
                "rationale": "LLM requested wrist alert",
                "recommended_action": "breathing_1min",
                "launch_rpk": "com.jason.focus",
                "memory_citations": ["1分钟呼吸引导加250ml补水"],
            }

        sleep_res = run_proactive_health_cycle(
            store,
            cfg,
            as_of_date=dip_day,
            now_ts=eval_ts,
            dry_run=False,
            llm_fn=aggressive_llm,
            band_state_override={"state": "SLEEP", "sleep_signal": True},
            seated_min_override=0,
            away_override=False,
        )
        assert sleep_res["reasoner"] == "llm_json_schema"
        assert "sleep_or_off_wrist_guard" in sleep_res["guardrail"]["suppressedBy"]
        assert sleep_res["decision"]["guardrailOverridden"] is True
        assert sleep_res["decision"]["channel"] == "memory_only"
        assert sleep_res["dispatch"]["wristQueued"] is False
        assert pop_mobile_outbox_commands(cfg.data_dir) == []

        # 2. Awake sedentary at desk -> dispatches wrist alert into mobile_outbox.json AND writes back to MR-Mem!
        awake_res = run_proactive_health_cycle(
            store,
            cfg,
            as_of_date=dip_day,
            now_ts=eval_ts + 60,
            dry_run=False,
            band_state_override={"state": "AWAKE_SEDENTARY", "sleep_signal": False, "sedentary_minutes": 65},
            pc_presence_override={"active": True, "inMeeting": False},
            stress_override={"stress": 82, "fresh": True},
            seated_min_override=65,
            away_override=False,
        )
        assert awake_res["reasoner"] == "deterministic_policy"
        assert awake_res["guardrail"]["allowWrist"] is True
        assert awake_res["decision"]["channel"] == "band_wrist"
        assert len(awake_res["decision"]["memory_citations"]) >= 1
        assert awake_res["dispatch"]["wristQueued"] is True
        assert awake_res["memoryWriteback"]["mrmem"]["ok"] is True
        assert awake_res["memoryWriteback"]["statebar"]["ok"] is True

        # Verify mobile outbox actually received the desk_alert for vivo X Fold5 SPPv2 bridge
        outbox = pop_mobile_outbox_commands(cfg.data_dir, app_version="1.4.10")
        assert len(outbox) == 1
        assert outbox[0]["type"] == "desk_alert"
        assert outbox[0]["traceId"] == awake_res["traceId"]

        # 3. Immediate re-evaluation 2 minutes later MUST be blocked by cooldown_guard
        dup_res = run_proactive_health_cycle(
            store,
            cfg,
            as_of_date=dip_day,
            now_ts=eval_ts + 180,
            dry_run=False,
            band_state_override={"state": "AWAKE_SEDENTARY", "sleep_signal": False, "sedentary_minutes": 67},
            pc_presence_override={"active": True, "inMeeting": False},
            stress_override={"stress": 82, "fresh": True},
            seated_min_override=67,
            away_override=False,
        )
        assert "cooldown_guard" in dup_res["guardrail"]["suppressedBy"]
        assert dup_res["dispatch"]["wristQueued"] is False

        # 4. Verify the written intervention receipt is now searchable in MR-Mem (true closed loop!)
        mm_client = MrMemClient.from_config(cfg)
        recall_after = mm_client.search("主动健康干预回执")
        assert recall_after["ok"] is True
        assert any(awake_res["traceId"] in h["text"] for h in recall_after["hits"])
        assert len(load_intervention_ledger(cfg.data_dir)) == 3
    finally:
        mocks.stop()


def test_mcp_server_jsonrpc_and_stdio_roundtrip(tmp_path: Path) -> None:
    mocks = _MockMemoryServers()
    mm_url, sb_url = mocks.start()
    try:
        cfg = _make_config(tmp_path, mrmem_url=mm_url, statebar_url=sb_url)
        store = HealthRawStore(cfg.raw_db_path)
        dip_day = _seed_wearable_history(store, cfg.device_id)
        mocks.seed_memory(
            user_id="health:owner",
            scope="health:wearable",
            text="过往习惯：睡眠 HRV 偏低时做 1 分钟呼吸并补水 250ml。",
        )

        srv = MiBandMcpServer(
            store,
            cfg,
            now_ts_fn=lambda: datetime(2026, 12, 16, 15, 5, 0, tzinfo=TZ).timestamp(),
        )

        # Test stdio line-delimited JSON-RPC 2.0 transport
        in_lines = "\n".join(
            [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "miband.memory", "arguments": {"action": "sync", "target": "all"}},
                    }
                ),
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {
                            "name": "miband.intervene",
                            "arguments": {
                                "date": dip_day,
                                "dry_run": False,
                                "_band_state_override": {"state": "AWAKE_SEDENTARY", "sleep_signal": False},
                                "_seated_min_override": 60,
                                "_away_override": False,
                            },
                        },
                    }
                ),
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 5,
                        "method": "tools/call",
                        "params": {"name": "miband.query", "arguments": {"view": "overview", "date": dip_day}},
                    }
                ),
                json.dumps({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "miband.unknown"}}),
            ]
        )
        out_buf = io.StringIO()
        srv.serve_stdio(stdin=io.StringIO(in_lines + "\n"), stdout=out_buf)
        responses = [json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]

        # Notification produced no response -> 6 responses for 6 requests
        assert len(responses) == 6
        assert responses[0]["result"]["protocolVersion"] == MCP_PROTOCOL_VERSION
        assert "health://guide/interpretation" in responses[0]["result"].get("instructions", "")
        assert "resources" in responses[0]["result"]["capabilities"]
        tools = responses[1]["result"]["tools"]
        assert [t["name"] for t in tools] == ["miband.query", "miband.memory", "miband.intervene"]

        # Service-native hidden interpretation & maintenance guide via MCP resources & query(view="guide")
        res_list = srv.handle_request({"jsonrpc": "2.0", "id": 91, "method": "resources/list"})
        assert res_list is not None
        assert any(r["uri"] == "health://guide/interpretation" for r in res_list["result"]["resources"])
        res_read = srv.handle_request(
            {"jsonrpc": "2.0", "id": 92, "method": "resources/read", "params": {"uri": "health://guide/interpretation"}}
        )
        assert res_read is not None
        guide_text = res_read["result"]["contents"][0]["text"]
        assert "Brage" in guide_text and "ACWR" in guide_text and "Maintenance" in guide_text
        guide_tool = srv.call_tool("miband.query", {"view": "guide"})
        assert guide_tool["ok"] is True and guide_tool["uri"] == "health://guide/interpretation"
        assert len(guide_tool["quickRules"]) >= 5

        sync_res = responses[2]["result"]["structuredContent"]
        assert sync_res["mrmem"]["pushed_ok"] == 11
        assert sync_res["statebar"]["pushed_ok"] == 11

        agent_res = responses[3]["result"]["structuredContent"]
        assert agent_res["dispatch"]["wristQueued"] is True
        assert agent_res["memoryWriteback"]["mrmem"]["ok"] is True

        ov_res = responses[4]["result"]["structuredContent"]
        assert ov_res["ok"] is True
        assert ov_res["view"] == "overview"
        assert ov_res["readinessScore"] is not None
        assert len(ov_res["anomalies"]) >= 3

        # Unknown tool -> JSON-RPC -32602
        assert responses[5]["error"]["code"] == -32602
    finally:
        mocks.stop()


def test_football_web_agent_http_endpoints(tmp_path: Path) -> None:
    mocks = _MockMemoryServers()
    mm_url, sb_url = mocks.start()
    web_srv: ThreadingHTTPServer | None = None
    try:
        cfg = _make_config(tmp_path, mrmem_url=mm_url, statebar_url=sb_url)
        store = HealthRawStore(cfg.raw_db_path)
        dip_day = _seed_wearable_history(store, cfg.device_id)

        web_srv = ThreadingHTTPServer(("127.0.0.1", 0), make_football_handler(cfg, store))
        port = web_srv.server_address[1]
        threading.Thread(target=web_srv.serve_forever, daemon=True).start()

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/agent/status?date={dip_day}", timeout=5) as r:
            st = json.loads(r.read().decode("utf-8"))
        assert st["ok"] is True
        assert st["mrmem"]["ok"] is True
        assert st["statebar"]["ok"] is True
        assert st["detection"]["anomalyCount"] >= 3

        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/agent/evaluate",
            data=json.dumps({"date": dip_day, "dryRun": True, "writeMemory": True}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as r:
            ev = json.loads(r.read().decode("utf-8"))
        assert ev["ok"] is True
        assert ev["dryRun"] is True
        assert ev["memoryWriteback"]["mrmem"]["ok"] is True
    finally:
        if web_srv:
            web_srv.shutdown()
            web_srv.server_close()
        mocks.stop()


def test_meeting_away_budget_guards_and_llm_fallback(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, mrmem_url="http://127.0.0.1:1", statebar_url="http://127.0.0.1:1/v1/observe")
    store = HealthRawStore(cfg.raw_db_path)
    dip_day = _seed_wearable_history(store, cfg.device_id)
    eval_ts = datetime(2026, 12, 16, 15, 5, 0, tzinfo=TZ).timestamp()
    dead_mm = MrMemClient(base_url="http://127.0.0.1:1", timeout=0.2)
    dead_sb = StatebarClient(observe_url="http://127.0.0.1:1/v1/observe", timeout=0.2)

    # Broken LLM must gracefully degrade to deterministic_policy without raising
    def broken_llm(_s: str, _u: str) -> dict[str, Any]:
        raise RuntimeError("simulated upstream 503")

    # 1. Meeting + Away guards suppress wrist alerts cleanly even when MR-Mem/Statebar are unreachable
    meet_res = run_proactive_health_cycle(
        store,
        cfg,
        as_of_date=dip_day,
        now_ts=eval_ts,
        dry_run=False,
        mrmem_client=dead_mm,
        statebar_client=dead_sb,
        llm_fn=broken_llm,
        band_state_override={"state": "AWAKE_SEDENTARY", "sleep_signal": False},
        pc_presence_override={"active": True, "inMeeting": True},
        seated_min_override=60,
        away_override=True,
    )
    assert meet_res["reasoner"] == "deterministic_policy"
    assert "meeting_guard" in meet_res["guardrail"]["suppressedBy"]
    assert "away_or_driving_guard" in meet_res["guardrail"]["suppressedBy"]
    assert meet_res["dispatch"]["wristQueued"] is False
    assert meet_res["memoryContext"]["mrmem"]["status"] == "unavailable"

    # 2. Daily budget guard caps live wrist alerts (max_daily=3) even across cooldown windows
    for idx in range(3):
        r = run_proactive_health_cycle(
            store,
            cfg,
            as_of_date=dip_day,
            now_ts=eval_ts + (idx + 1) * 7500,
            dry_run=False,
            mrmem_client=dead_mm,
            statebar_client=dead_sb,
            band_state_override={"state": "AWAKE_SEDENTARY", "sleep_signal": False},
            pc_presence_override={"active": True, "inMeeting": False},
            seated_min_override=60,
            away_override=False,
        )
        assert r["dispatch"]["wristQueued"] is True

    fourth = run_proactive_health_cycle(
        store,
        cfg,
        as_of_date=dip_day,
        now_ts=eval_ts + 4 * 7500,
        dry_run=False,
        mrmem_client=dead_mm,
        statebar_client=dead_sb,
        band_state_override={"state": "AWAKE_SEDENTARY", "sleep_signal": False},
        pc_presence_override={"active": True, "inMeeting": False},
        seated_min_override=60,
        away_override=False,
    )
    assert "daily_budget_guard" in fourth["guardrail"]["suppressedBy"]
    assert fourth["dispatch"]["wristQueued"] is False


def test_ewma_readiness_penalizes_fragmented_sleep_circadian_risk_and_surfaces_min_hrv(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    store = HealthRawStore(cfg.raw_db_path)
    base_day = datetime(2026, 12, 13, 0, 0, 0, tzinfo=TZ)
    # Seed 5 irregular prior days with clean RHR ~58 and HRV ~55
    for idx, (bed_h, dur_m, rhr, hrv) in enumerate([
        (8, 280, 58, 59),
        (7, 270, 55, 60),
        (6, 360, 58, 53),
        (11, 330, 58, 55),
        (2, 415, 60, 46),
    ]):
        dt = base_day + timedelta(days=idx)
        day_str = dt.strftime("%Y-%m-%d")
        st = int((dt + timedelta(hours=bed_h)).timestamp() * 1000)
        wk = st + dur_m * 60_000
        store.upsert_sleep_sessions([
            SleepSessionRow(
                device_id=cfg.device_id,
                start_ts_ms=st,
                wakeup_ts_ms=wk,
                into_bed_ts_ms=st,
                wake_date=day_str,
                is_awake=1,
                total_min=dur_m,
                deep_min=55,
                light_min=max(60, dur_m - 105),
                rem_min=50,
                awake_min=10,
                hrv_avg=hrv,
                source="mobile_spp",
            )
        ])
        store.upsert_daily_summaries([
            DailySummaryRow(
                device_id=cfg.device_id,
                day_date=day_str,
                ts_ms=int((dt + timedelta(hours=22)).timestamp() * 1000),
                steps=1500,
                hr_resting=rhr,
                hr_avg=76,
                hr_min=54,
                hr_max=115,
                spo2_avg=96,
                spo2_min=95,
                spo2_max=98,
                stress_avg=32,
                stress_min=15,
                stress_max=45,
                calories=250,
                active_calories=240,
                standing=8,
                recovery_hours=None,
                vitality_current=20,
                source="mobile_spp",
            )
        ])

    # Target day: 2026-12-18 has 3 fragmented sleep chunks totaling 7.38h (195m + 121m afternoon nap + 127m evening)
    # with morning HRV 46 and evening HRV plunging to 37, and RHR 54.
    d18 = datetime(2026, 12, 18, 0, 0, 0, tzinfo=TZ)
    chunks = [
        (2, 3, 195, 46),
        (13, 36, 121, 57),
        (21, 35, 127, 37),
    ]
    store.upsert_sleep_sessions([
        SleepSessionRow(
            device_id=cfg.device_id,
            start_ts_ms=int((d18 + timedelta(hours=h, minutes=m)).timestamp() * 1000),
            wakeup_ts_ms=int((d18 + timedelta(hours=h, minutes=m + dur)).timestamp() * 1000),
            into_bed_ts_ms=int((d18 + timedelta(hours=h, minutes=m)).timestamp() * 1000),
            wake_date="2026-12-18",
            is_awake=1,
            total_min=dur,
            deep_min=40,
            light_min=max(30, dur - 75),
            rem_min=35,
            awake_min=3,
            hrv_avg=hrv,
            source="algo_calibrated",
        )
        for h, m, dur, hrv in chunks
    ])
    store.upsert_daily_summaries([
        DailySummaryRow(
            device_id=cfg.device_id,
            day_date="2026-12-18",
            ts_ms=int((d18 + timedelta(hours=23, minutes=42)).timestamp() * 1000),
            steps=590,
            hr_resting=54,
            hr_avg=75,
            hr_min=53,
            hr_max=109,
            spo2_avg=95,
            spo2_min=95,
            spo2_max=97,
            stress_avg=28,
            stress_min=6,
            stress_max=46,
            calories=246,
            active_calories=246,
            standing=6,
            recovery_hours=None,
            vitality_current=28,
            source="mobile_spp",
        )
    ])

    rd = compute_ewma_readiness(store, cfg, as_of_date="2026-12-18")
    assert rd["current"]["sleepHours"] == 7.38
    assert rd["current"]["sleepEpisodesCount"] == 3
    assert rd["current"]["sleepHrvMs"] == 46
    assert rd["current"]["minSessionHrvMs"] == 37
    # Must NOT receive optimal (>=80) or +5 sleep bonus when fragmented across 3 chunks under high circadian risk
    assert rd["readinessTier"] != "optimal"
    assert rd["readinessScore"] < 70
    factors = {b["factor"]: b["delta"] for b in rd["scoreBreakdown"]}
    assert factors.get("sleep_fragmentation", 0) < 0
    assert factors.get("circadian", 0) < 0


