"""Tests for inbox watcher, HTTP server endpoints, AuthKey parser, and crypto derivation."""

from __future__ import annotations

import json
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from miband_sync.config import Config
from miband_sync.miwear_ble import derive_session_keys, parse_auth_key, redact_auth_key
from miband_sync.raw_store import HealthRawStore
from miband_sync.server import IngestPipeline, make_handler
from tests.test_raw_store_and_importer import _create_gb_sample_db


def test_authkey_parsing_and_kdf() -> None:
    sample_txt = "Mi Band 11 backup\nAuthKey: 0x0123456789abcdef0123456789abcdef\n"
    key = parse_auth_key(sample_txt)
    assert len(key) == 16
    assert redact_auth_key(key) == "0x0123****cdef"

    sk = derive_session_keys(key, b"\x01" * 16, b"\x02" * 16)
    assert len(sk.decryption_key) == 16
    assert len(sk.encryption_key) == 16
    assert len(sk.decryption_nonce) == 4
    assert len(sk.encryption_nonce) == 4
    assert sk.decryption_key != sk.encryption_key


def test_inbox_watcher_and_http_ingest(tmp_path: Path) -> None:
    cfg = Config(
        data_dir=tmp_path,
        raw_db_path=tmp_path / "health_raw.db",
        inbox_dir=tmp_path / "inbox",
        archive_dir=tmp_path / "archive",
        timezone="Asia/Shanghai",
        device_id="miband11-eeff",
        listen_host="127.0.0.1",
        listen_port=0,
        ingest_token="secret-ingest-tok",
        max_upload_bytes=16 * 1024 * 1024,
        watch_interval_sec=30,
        nutrition_webhook_url="http://127.0.0.1:9/disabled",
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
    )
    store = HealthRawStore(cfg.raw_db_path)
    pipeline = IngestPipeline(cfg, store)

    # 1. Test inbox watcher picks up a dropped Gadgetbridge.db once and skips unchanged re-scans
    dropped = cfg.inbox_dir / "Gadgetbridge.db"
    _create_gb_sample_db(dropped)
    r1 = pipeline.scan_inbox_once()
    assert len(r1) == 1 and r1[0]["ok"] is True
    assert r1[0]["import"]["counts"]["sleep_sessions"] == 1
    r2 = pipeline.scan_inbox_once()
    assert r2 == []

    # 2. Test HTTP server auth, /health, /v1/daily, and /v1/ingest/db
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, store, pipeline))
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as resp:
            assert resp.status == 200
            assert json.loads(resp.read())["ok"] is True

        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/daily",
            headers={"Authorization": "Bearer secret-ingest-tok"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read())
            assert data["ok"] is True
            assert data["count"] == 1
            assert data["days"][0]["sleepHours"] == 7.5
            assert data["days"][0]["rhrBpm"] == 55

        # Upload via POST /v1/ingest/db
        db_bytes = dropped.read_bytes()
        up_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/ingest/db",
            data=db_bytes,
            headers={
                "Authorization": "Bearer secret-ingest-tok",
                "Content-Type": "application/octet-stream",
                "X-Filename": "Gadgetbridge.db",
            },
            method="POST",
        )
        with urllib.request.urlopen(up_req, timeout=5) as resp:
            up_data = json.loads(resp.read())
            assert up_data["ok"] is True
            assert up_data["import"]["counts"]["daily_summaries"] == 1
    finally:
        srv.shutdown()


def test_http_server_fails_closed_when_bound_non_loopback_without_token(tmp_path: Path) -> None:
    import urllib.error

    cfg = Config(
        data_dir=tmp_path,
        raw_db_path=tmp_path / "health_raw.db",
        inbox_dir=tmp_path / "inbox",
        archive_dir=tmp_path / "archive",
        timezone="Asia/Shanghai",
        device_id="miband11-eeff",
        listen_host="0.0.0.0",
        listen_port=0,
        ingest_token="",
        max_upload_bytes=1024 * 1024,
        watch_interval_sec=60,
        nutrition_webhook_url="http://127.0.0.1:9999/api/health-webhook",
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
    )
    store = HealthRawStore(cfg.raw_db_path)
    pipeline = IngestPipeline(cfg, store)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, store, pipeline))
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        # /health remains accessible
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as resp:
            assert resp.status == 200
        # Authenticated endpoint MUST fail closed with 401 when listen_host != loopback and token == ""
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/status", timeout=5)
            raise AssertionError("Expected HTTP 401")
        except urllib.error.HTTPError as err:
            assert err.code == 401
    finally:
        srv.shutdown()

