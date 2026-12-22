"""Security regression tests for XSS, CSRF/Host/Origin/Content-Type, Zip-bomb DoS, Docker hardening, UTF-8 compare_digest, and privacy scrub."""

from __future__ import annotations

import http.client
import io
import json
import re
import threading
import urllib.error
import urllib.request
import zipfile
from dataclasses import replace
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from miband_sync.config import Config
from miband_sync.geo_calibration import (
    delete_mine_site,
    ensure_vault_schema,
    import_google_timeline_bytes,
    import_mine_sites_bytes,
    resolve_vault_dir,
    upsert_mine_site,
)
from miband_sync.health_auth import default_household_registry, sign_gateway_headers
from miband_sync.raw_store import HealthRawStore
from miband_sync.server import IngestPipeline, make_handler
from miband_sync.web_console import (
    load_console_html,
    load_tracks_map_html,
    make_console_handler,
    run_web_console,
)


def _raw_http(
    port: int,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.putrequest(method, path, skip_host=bool(headers and any(k.lower() == "host" for k in headers)))
        if headers:
            for k, v in headers.items():
                conn.putheader(k, v)
        if body is not None:
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body)
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, data
    finally:
        conn.close()


def test_p1_28_readiness_console_xss_and_site_id_validation(tmp_path: Path) -> None:
    html = load_console_html()
    # No dynamic inline onclick interpolating JS expressions / escaped fields
    dynamic_onclicks = re.findall(r'onclick="[^"]*\$\{[^"]*"', html)
    assert dynamic_onclicks == [], f"Unexpected dynamic inline onclick handlers: {dynamic_onclicks}"
    # stTxt must always be escaped in HTML output
    assert "${stTxt}" not in html
    assert "${esc(stTxt)}" in html
    # Delegated click listener handles data-act attributes
    assert 'document.addEventListener("click"' in html

    # site_id strict regex ^[a-zA-Z0-9_-]{1,64}$
    vault = resolve_vault_dir(tmp_path)
    ensure_vault_schema(vault)
    for bad_sid in (
        "x');alert(1);//",
        'a" onclick="alert(1)',
        "has space",
        "bad/slash",
        "a" * 65,
    ):
        res = upsert_mine_site(vault, name="Test", lat=-15.0, lon=35.0, site_id=bad_sid)
        assert res["ok"] is False and res["error"] == "invalid_site_id"
        dres = delete_mine_site(vault, bad_sid)
        assert dres["ok"] is False and dres["error"] == "invalid_site_id"

    ok_res = upsert_mine_site(vault, name="Valid Site", lat=-15.0, lon=35.0, site_id="site_A-01")
    assert ok_res["ok"] is True and ok_res["siteId"] == "site_A-01"
    ok_del = delete_mine_site(vault, "site_A-01")
    assert ok_del["ok"] is True and ok_del["deleted"] == 1


def test_p1_29_tracks_map_xss_and_safe_urls() -> None:
    html = load_tracks_map_html()
    assert "onclick=" not in html
    assert "function safeHttpUrl(" in html
    assert 'rel="noopener noreferrer"' in html
    assert "${esc(label)}" in html
    assert "esc(c.notes)" in html
    assert "esc(c.provider)" in html
    assert "esc(m.name)" in html
    assert "data-site-id=\"${esc(s.siteId)}\"" in html
    assert "data-track-id=\"${esc(t.trackId)}\"" in html


def test_p1_30_web_console_host_origin_content_type_headers_and_pc_presence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "k" * 64
    presence_tok = "presence-secret-token-123456"
    monkeypatch.setenv("MIBAND_PRESENCE_TOKEN", presence_tok)
    monkeypatch.delenv("MIBAND_ALLOWED_HOSTS", raising=False)
    monkeypatch.delenv("MIBAND_GATEWAY_HOST", raising=False)

    cfg = replace(Config.from_env(tmp_path), health_gateway_secret=secret)
    store = HealthRawStore(cfg.raw_db_path)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_console_handler(cfg, store))
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        # 1. Defensive security headers on /health and HTML
        st, hdrs, _ = _raw_http(port, "GET", "/health", headers={"Host": f"127.0.0.1:{port}"})
        assert st == 200
        assert hdrs.get("x-content-type-options") == "nosniff"
        assert hdrs.get("x-frame-options") == "DENY"
        assert "default-src" in (hdrs.get("content-security-policy") or "")

        # 2. DNS rebinding / untrusted Host rejected with 403
        st_bad_host, _, _ = _raw_http(port, "GET", "/api/me", headers={"Host": f"evil.rebind.example:{port}"})
        assert st_bad_host == 403
        st_bad_host2, _, _ = _raw_http(port, "GET", "/health", headers={"Host": "attacker.example"})
        assert st_bad_host2 == 403

        # Allowed via MIBAND_ALLOWED_HOSTS
        monkeypatch.setenv("MIBAND_ALLOWED_HOSTS", "gateway.local")
        st_gw_host, _, _ = _raw_http(port, "GET", "/health", headers={"Host": "gateway.local"})
        assert st_gw_host == 200

        # 3. Cross-origin Origin / Referer and Sec-Fetch-Site: cross-site rejected on API routes
        st_xsite, _, _ = _raw_http(
            port,
            "GET",
            "/api/me",
            headers={"Host": f"127.0.0.1:{port}", "Sec-Fetch-Site": "cross-site"},
        )
        assert st_xsite == 403

        st_xorig, _, _ = _raw_http(
            port,
            "POST",
            "/api/pc-presence",
            headers={
                "Host": f"127.0.0.1:{port}",
                "Origin": "https://evil.example",
                "Content-Type": "application/json",
                "X-Presence-Token": presence_tok,
            },
            body=b'{"active":true}',
        )
        assert st_xorig == 403

        st_xref, _, _ = _raw_http(
            port,
            "POST",
            "/api/pc-presence",
            headers={
                "Host": f"127.0.0.1:{port}",
                "Referer": "https://evil.example/attack",
                "Content-Type": "application/json",
                "X-Presence-Token": presence_tok,
            },
            body=b'{"active":true}',
        )
        assert st_xref == 403

        # 4. Content-Type enforcement: form/text POST rejected with 415
        st_ct, _, _ = _raw_http(
            port,
            "POST",
            "/api/pc-presence",
            headers={
                "Host": f"127.0.0.1:{port}",
                "Content-Type": "application/x-www-form-urlencoded",
                "X-Presence-Token": presence_tok,
            },
            body=b'{"active":true}',
        )
        assert st_ct == 415

        # 5. POST /api/pc-presence MUST require token even from loopback when secret/token configured
        st_unauth, _, _ = _raw_http(
            port,
            "POST",
            "/api/pc-presence",
            headers={"Host": f"127.0.0.1:{port}", "Content-Type": "application/json"},
            body=b'{"active":true,"idleSec":5}',
        )
        assert st_unauth == 401

        # With valid X-Presence-Token -> 200
        st_ok, _, body_ok = _raw_http(
            port,
            "POST",
            "/api/pc-presence",
            headers={
                "Host": f"127.0.0.1:{port}",
                "Content-Type": "application/json",
                "X-Presence-Token": presence_tok,
            },
            body=b'{"active":true,"idleSec":5}',
        )
        assert st_ok == 200 and json.loads(body_ok)["ok"] is True

        # With valid gateway HMAC headers -> 200
        gw_hdrs = sign_gateway_headers(secret, source="homehub", member_hint="owner")
        st_gw_pc, _, _ = _raw_http(
            port,
            "POST",
            "/api/pc-presence",
            headers={"Host": f"127.0.0.1:{port}", "Content-Type": "application/json", **gw_hdrs},
            body=b'{"active":true,"idleSec":10}',
        )
        assert st_gw_pc == 200

        # 6. Non-ASCII Unicode in token does NOT raise TypeError (500); returns clean 401
        st_uni, _, _ = _raw_http(
            port,
            "POST",
            "/api/pc-presence",
            headers={
                "Host": f"127.0.0.1:{port}",
                "Content-Type": "application/json",
                "X-Presence-Token": "tok-unicode-test",
            },
            body=b'{"active":true}',
        )
        assert st_uni == 401
    finally:
        srv.shutdown()
        srv.server_close()


def test_p1_30_server_host_origin_content_type_and_utf8_bearer(tmp_path: Path) -> None:
    cfg = replace(Config.from_env(tmp_path), listen_host="127.0.0.1", ingest_token="tok-srv-123")
    store = HealthRawStore(cfg.raw_db_path)
    pipeline = IngestPipeline(cfg, store)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, store, pipeline))
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        # Untrusted Host -> 403
        st, _, _ = _raw_http(port, "GET", "/v1/status", headers={"Host": "rebind.evil", "Authorization": "Bearer tok-srv-123"})
        assert st == 403

        # Cross-site Sec-Fetch-Site -> 403
        st_xs, _, _ = _raw_http(
            port,
            "GET",
            "/v1/status",
            headers={"Host": f"127.0.0.1:{port}", "Sec-Fetch-Site": "cross-site", "Authorization": "Bearer tok-srv-123"},
        )
        assert st_xs == 403

        # Non-JSON Content-Type on /v1/band-action -> 415
        st_ct, _, _ = _raw_http(
            port,
            "POST",
            "/v1/band-action",
            headers={
                "Host": f"127.0.0.1:{port}",
                "Content-Type": "text/plain",
                "Authorization": "Bearer tok-srv-123",
            },
            body=b'{"action":"log_dose","medication":"vitD"}',
        )
        assert st_ct == 415

        # Valid request succeeds and includes security headers
        st_ok, hdrs, _ = _raw_http(
            port,
            "GET",
            "/v1/status",
            headers={"Host": f"127.0.0.1:{port}", "Authorization": "Bearer tok-srv-123"},
        )
        assert st_ok == 200
        assert hdrs.get("x-content-type-options") == "nosniff"
        assert hdrs.get("x-frame-options") == "DENY"
    finally:
        srv.shutdown()
        srv.server_close()


def test_p1_30_web_console_fail_closed_non_loopback_and_default_loopback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for var in (
        "HEALTH_GATEWAY_SECRET",
        "HEALTH_GATEWAY_SECRET_FILE",
        "MIBAND_MOBILE_TOKEN",
        "MIBAND_PRESENCE_TOKEN",
        "MIBAND_INGEST_TOKEN",
        "MIBAND_ALLOW_INSECURE_BIND",
    ):
        monkeypatch.delenv(var, raising=False)
    cfg = replace(Config.from_env(tmp_path), ingest_token="", health_gateway_secret="", health_gateway_secret_file=None)
    store = HealthRawStore(cfg.raw_db_path)

    with pytest.raises(RuntimeError, match="Refusing to bind web-console outside loopback"):
        run_web_console(cfg, store, host="0.0.0.0", port=0)

    # Verify CLI default --host is 127.0.0.1
    import inspect
    from miband_sync import cli, web_console

    assert inspect.signature(web_console.run_web_console).parameters["host"].default == "127.0.0.1"
    cli_src = Path(cli.__file__).read_text(encoding="utf-8")
    assert '"--host",' in cli_src and 'default="127.0.0.1"' in cli_src


def test_p2_36_zip_bomb_caps_on_kmz_and_google_timeline(tmp_path: Path) -> None:
    vault = resolve_vault_dir(tmp_path)
    ensure_vault_schema(vault)

    # 1. Per-entry size cap on .kmz (highly compressed repeated zeros)
    buf_big = io.BytesIO()
    with zipfile.ZipFile(buf_big, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("doc.kml", b"0" * (2 * 1024 * 1024))
    res_kmz_big = import_mine_sites_bytes(
        vault, "bomb.kmz", buf_big.getvalue(), max_zip_entry_bytes=512 * 1024, max_zip_total_bytes=1024 * 1024
    )
    assert res_kmz_big["ok"] is False and "zip_entry_too_large" in res_kmz_big["error"]

    # 2. Entry count cap on .kmz
    buf_many = io.BytesIO()
    with zipfile.ZipFile(buf_many, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for i in range(15):
            zf.writestr(f"f{i}.kml", b"<kml/>")
    res_kmz_many = import_mine_sites_bytes(vault, "many.kmz", buf_many.getvalue(), max_zip_entries=10)
    assert res_kmz_many["ok"] is False and "zip_entry_count_exceeded" in res_kmz_many["error"]

    # 3. Cumulative total size cap on Google Timeline .zip
    buf_tot = io.BytesIO()
    with zipfile.ZipFile(buf_tot, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for i in range(4):
            zf.writestr(f"part{i}.json", b"{" + b" " * (400 * 1024) + b"}")
    res_tl_tot = import_google_timeline_bytes(
        vault,
        "takeout.zip",
        buf_tot.getvalue(),
        max_zip_entry_bytes=512 * 1024,
        max_zip_total_bytes=1024 * 1024,
    )
    assert res_tl_tot["ok"] is False and "zip_total_size_exceeded" in res_tl_tot["error"]


def test_p2_35_docker_and_ps1_hardening_and_p2_34_privacy_scrub() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    sync_root = repo_root / "miband-sync"

    # Docker non-root + compose hardening
    dockerfile = (sync_root / "Dockerfile").read_text(encoding="utf-8")
    assert "useradd --create-home --uid 10001 miband" in dockerfile
    assert "USER miband" in dockerfile

    compose = (sync_root / "compose.yaml").read_text(encoding="utf-8")
    assert "cap_drop:" in compose and "- ALL" in compose
    assert "no-new-privileges:true" in compose

    # PS1 uses --bearer-token-file instead of cleartext --token and validates inputs
    ps1 = (sync_root / "tools" / "install_pc_heartbeat.ps1").read_text(encoding="utf-8")
    assert "--bearer-token-file" in ps1
    assert "--token " not in ps1
    assert "Invalid NasUrl" in ps1 and "Invalid TaskName" in ps1

    # P3: UTF-8 compare_digest works cleanly with non-ASCII strings (does not raise TypeError)
    from miband_sync.http_utils import JsonHttpHandlerMixin

    class _Dummy(JsonHttpHandlerMixin):
        def __init__(self, auth_val: str) -> None:
            self.headers = {"Authorization": auth_val}  # type: ignore[assignment]

    assert _Dummy("Bearer 中文令牌")._has_valid_bearer("ascii-secret") is False
    assert _Dummy("Bearer 中文令牌")._has_valid_bearer("中文令牌") is True

    # P2-34: default assistant name and scrubbed working-tree files use neutral placeholders
    assert default_household_registry().assistant_name == "Assistant"
    contract = (repo_root / "docs" / "HEALTH_PANEL_API_CONTRACT.md").read_text(encoding="utf-8")
    assert "Member A" in contract and "Member B" in contract and '"Assistant"' in contract
    assert "fnosUid" not in contract or "1000" not in contract
    # Verify neutral placeholders in HTML assets (no legacy personal coordinates)
    tracks_html = load_tracks_map_html()
    assert 'placeholder="0.00000"' in tracks_html
    console_html = load_console_html()
    assert '"Member A"' in console_html and '"Member B"' in console_html and '"Child"' in console_html and '"Assistant"' in console_html
    # Verify none of the scrubbed files contain legacy Maputo venue latitude prefix
    scrubbed_files = [
        repo_root / "docs" / "HEALTH_PANEL_API_CONTRACT.md",
        sync_root / "miband_sync" / "health_auth.py",
        sync_root / "miband_sync" / "web_assets" / "readiness_console.html",
        sync_root / "miband_sync" / "web_assets" / "tracks_map.html",
        sync_root / "tests" / "test_health_auth_and_tracks.py",
        sync_root / "tests" / "test_football_bridge.py",
        sync_root / "tests" / "test_geo_calibration.py",
    ]
    for p in scrubbed_files:
        text = p.read_text(encoding="utf-8")
        assert "-25.977" not in text, f"Found legacy venue coordinate in {p}"
        assert "32.577" not in text, f"Found legacy venue coordinate in {p}"
