"""Unit tests for WorkBench mobile bridge (compact band summary & one-tap actions)."""

from __future__ import annotations

import json
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

from miband_sync.config import Config
from miband_sync.workbench_bridge import (
    build_workbench_summary,
    forward_workbench_action,
    forward_workbench_decision,
)


def _start_mock_workbench() -> tuple[HTTPServer, str, list[dict[str, Any]]]:
    actions: list[dict[str, Any]] = []
    state = {
        "now_slot": None,
        "next_slots": {"NEXT1": None, "NEXT2": None},
        "counts": {"doing": 2, "needs_me": 1, "stale": 0, "active_next": 3, "deferred": 0},
        "next_items": [
            {
                "id": "task-1",
                "title": "吃透核心项目代码 + 模拟面试",
                "state": "READY",
                "priority": 1,
                "slot": "",
                "due_label": "12-20 20:00",
                "next_action": "先看主链路代码",
            }
        ],
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.headers.get("Authorization") != "Bearer wb-tok":
                self.send_response(401)
                self.end_headers()
                return
            if self.path == "/api/mobile/today":
                body = json.dumps({"ok": True, **state}, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            if self.headers.get("Authorization") != "Bearer wb-tok":
                self.send_response(401)
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            actions.append(payload)
            if payload.get("action") == "set_now":
                state["now_slot"] = state["next_items"][0]
            elif payload.get("action") not in {"clear_now", "done", "defer_later", "restore_later"}:
                body = json.dumps({"ok": False, "error": "unsupported mobile action"}).encode("utf-8")
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            body = json.dumps({"ok": True, "today": {"ok": True, **state}}, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{port}", actions


def test_workbench_summary_and_action(tmp_path: Path) -> None:
    srv, base_url, actions = _start_mock_workbench()
    try:
        cfg = Config(
            data_dir=tmp_path,
            raw_db_path=tmp_path / "health_raw.db",
            inbox_dir=tmp_path / "inbox",
            archive_dir=tmp_path / "archive",
            timezone="Asia/Shanghai",
            device_id="miband11-eeff",
            listen_host="127.0.0.1",
            listen_port=0,
            ingest_token="",
            max_upload_bytes=1024 * 1024,
            watch_interval_sec=30,
            nutrition_webhook_url="http://127.0.0.1:3456/api/health-webhook",
            nutrition_webhook_token="",
            nutrition_member_id="owner",
            nutrition_source="miband11",
            nutrition_push_enabled=False,
            statebar_url="http://127.0.0.1:8765/v1/observe",
            statebar_token="",
            statebar_subject_id="owner",
            statebar_push_enabled=False,
            ble_adapter="hci0",
            ble_mac="",
            ble_mac_suffix="EE:FF",
            ble_authkey_file=None,
            ble_authkey_hex="",
            workbench_url=base_url,
            workbench_owner_token="wb-tok",
        )
        s = build_workbench_summary(cfg)
        assert s["ok"] is True
        assert s["counts"]["doing"] == 2
        assert s["counts"]["needsMe"] == 1
        assert s["nowSlot"] is None
        assert len(s["items"]) == 1

        code, after = forward_workbench_action(cfg, action="set_now", task_id="task-1")
        assert code == 200
        assert after["actionResult"] == "已设为 NOW"
        assert after["nowSlot"] is not None
        assert after["nowSlot"]["id"] == "task-1"
        assert len(actions) == 1
        assert actions[0]["action"] == "set_now"
    finally:
        srv.shutdown()
        srv.server_close()


def test_workbench_loads_needs_me_items_from_sqlite(tmp_path: Path) -> None:
    db_path = tmp_path / "workbench.sqlite"
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE approval_requests (
            id TEXT, task_id TEXT, requested_by TEXT, tool_name TEXT,
            request_summary TEXT, status TEXT, created_at TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE tasks (
            id TEXT, title TEXT, state TEXT, priority INTEGER, next_action TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE human_action_requests (
            id TEXT, task_id TEXT, request_kind TEXT, title TEXT, request_json TEXT,
            due_at TEXT, urgency TEXT, status TEXT, created_at TEXT
        )
        """
    )
    conn.execute(
        "INSERT INTO tasks VALUES ('t-2','收回 NAS 暴露端口','DOING',1,'确认 8791 取舍')"
    )
    conn.execute(
        "INSERT INTO approval_requests VALUES ('apr-1','t-1','agy','shell','批准重启网关','pending','2026-12-13T01:00:00Z')"
    )
    conn.execute(
        "INSERT INTO human_action_requests VALUES ('hum-1','t-2','decision','确认 NAS 端口收回方案','{\"ask\":\"### 请您拍板\\n1. 8791 保留(A推荐)\\n2. 3456 移除\"}',NULL,'notify','pending','2026-12-13T02:00:00Z')"
    )
    conn.execute(
        "INSERT INTO human_action_requests VALUES ('hum-2','t-3','question','已回复旧问题','{}',NULL,'notify','responded','2026-12-10T02:00:00Z')"
    )
    conn.commit()
    conn.close()

    srv, base_url, _ = _start_mock_workbench()
    try:
        cfg = Config(
            data_dir=tmp_path,
            raw_db_path=tmp_path / "health_raw.db",
            inbox_dir=tmp_path / "inbox",
            archive_dir=tmp_path / "archive",
            timezone="Asia/Shanghai",
            device_id="miband11-eeff",
            listen_host="127.0.0.1",
            listen_port=0,
            ingest_token="",
            max_upload_bytes=1024 * 1024,
            watch_interval_sec=30,
            nutrition_webhook_url="http://127.0.0.1:3456/api/health-webhook",
            nutrition_webhook_token="",
            nutrition_member_id="owner",
            nutrition_source="miband11",
            nutrition_push_enabled=False,
            statebar_url="http://127.0.0.1:8765/v1/observe",
            statebar_token="",
            statebar_subject_id="owner",
            statebar_push_enabled=False,
            ble_adapter="hci0",
            ble_mac="",
            ble_mac_suffix="EE:FF",
            ble_authkey_file=None,
            ble_authkey_hex="",
            workbench_url=base_url,
            workbench_owner_token="wb-tok",
            workbench_db_path=db_path,
        )
        s = build_workbench_summary(cfg)
        assert s["ok"] is True
        assert s["counts"]["needsMe"] == 2
        assert len(s["needsMeItems"]) == 2
        assert s["needsMeItems"][0]["kind"] == "审批"
        assert "批准重启网关" in s["needsMeItems"][0]["title"]
        assert s["needsMeItems"][1]["kind"] == "拍板"
        # Headline uses concise linked task title instead of verbose preamble
        assert s["needsMeItems"][1]["title"] == "收回 NAS 暴露端口"
        assert "推荐" in s["needsMeItems"][1]["rec"]
        assert len(s["needsMeItems"][1]["options"]) == 3

        code, after_dec = forward_workbench_decision(
            cfg,
            request_id="hum-1",
            item_type="human_action",
            decision="approve_rec",
            label="按推荐拍板",
        )
        assert code == 200
        assert after_dec["actionResult"] == "已按推荐拍板"
        assert after_dec["counts"]["needsMe"] == 1
        assert all(x["id"] != "hum-1" for x in after_dec["needsMeItems"])
    finally:
        srv.shutdown()
        srv.server_close()


def test_workbench_logs_schema_drift_instead_of_silent_pass(tmp_path: Path, caplog: Any) -> None:
    """Ensure missing tables and column drift emit explicit warnings rather than silent pass."""
    from miband_sync.workbench_bridge import _load_needs_me_items

    # 1. Partial schema: approval_requests missing expected columns -> WARNING logged + diagnostic recorded
    db_path = tmp_path / "drifted.sqlite"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE approval_requests (id TEXT, status TEXT)")
    conn.commit()
    conn.close()

    warnings: list[str] = []
    with caplog.at_level("WARNING", logger="miband_sync.workbench_bridge"):
        items = _load_needs_me_items(db_path, warnings_out=warnings)

    assert items == []
    assert any(w.startswith("schema_error:approval_requests:") for w in warnings)
    assert "missing_table:human_action_requests" in warnings
    assert any("schema mismatch querying approval_requests" in rec.message for rec in caplog.records)


def test_web_console_external_html_and_football_facade() -> None:
    """Verify HTML template is externalized and football_web remains a compatible facade."""
    from miband_sync import football_web, web_console

    html = web_console.load_console_html()
    assert "<!doctype html>" in html.lower()
    assert len(html) > 20_000
    assert football_web.HTML_PAGE == html
    assert football_web.make_football_handler is web_console.make_console_handler
    assert football_web.run_football_web is web_console.run_web_console


def test_mobile_heartbeat_warns_rate_limited_on_workbench_auth_failure(
    tmp_path: Path, monkeypatch: Any, caplog: Any
) -> None:
    from dataclasses import replace

    from miband_sync import band_bridge
    from miband_sync import mobile_bridge as mb
    from miband_sync.raw_store import HealthRawStore

    cfg = replace(
        Config.from_env(tmp_path),
        device_id="miband11-test",
        nutrition_webhook_url="",
        workbench_url="http://user:supersecret@[::1]:8790/api;token=matrixsec?token=leakme",
        workbench_owner_token="",
    )
    store = HealthRawStore(cfg.raw_db_path)
    monkeypatch.setattr(band_bridge, "_get_json", lambda url, timeout=4.0: {})
    monkeypatch.setattr(band_bridge, "_post_json", lambda url, payload, headers=None, timeout=4.0: {})
    monkeypatch.setattr(mb, "build_workbench_summary", lambda _c: {"ok": False, "error": "WorkBench HTTP 401"})
    monkeypatch.setattr(mb, "_LAST_WB_WARN_BY_URL", {})

    with caplog.at_level("WARNING", logger="miband_sync.mobile_bridge"):
        mb.record_mobile_heartbeat_and_poll_outbox(
            store, cfg, {"connected": True, "battery": 82, "host": "V2436A"}, now_ts=1_797_650_000.0
        )
        # Second call within 15 min is rate-limited
        mb.record_mobile_heartbeat_and_poll_outbox(
            store, cfg, {"connected": True, "battery": 82, "host": "V2436A"}, now_ts=1_797_650_120.0
        )
        # After 15 min cooldown, warns again
        mb.record_mobile_heartbeat_and_poll_outbox(
            store, cfg, {"connected": True, "battery": 82, "host": "V2436A"}, now_ts=1_797_651_000.0
        )

    wb_warns = [r.message for r in caplog.records if "WorkBench HTTP 401" in r.message]
    assert len(wb_warns) == 2
    assert all("token_configured=False" in m for m in wb_warns)
    assert all("[::1]:8790/api" in m for m in wb_warns)
    assert all("supersecret" not in m and "leakme" not in m and "matrixsec" not in m for m in wb_warns)


