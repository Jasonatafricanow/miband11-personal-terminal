"""Shared stdlib HTTP JSON client and ThreadingHTTPServer handler base for miband-sync.

Consolidates outbound JSON transport (used by WorkBench, Nutrition, MR-Mem, Statebar, and
Health Agent bridges) and inbound HTTP/JSON server boilerplate (shared by `web_console.py`
and `server.py`) with zero external dependencies.
"""

from __future__ import annotations

import hmac
import json
import logging
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

logger = logging.getLogger("miband_sync.http_utils")

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "::ffff:127.0.0.1"})


def is_loopback_host(host: str) -> bool:
    """Return True when `host` is a local loopback address."""
    return str(host or "").strip().lower() in _LOOPBACK_HOSTS


def http_json_request(
    method: str,
    url: str,
    *,
    payload: Any | None = None,
    token: str = "",
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> tuple[int, Any]:
    """Send an HTTP request expecting JSON and return `(status_code, parsed_body)`.

    Network/transport failures return `(0, {"ok": False, "error": ...})` rather than raising,
    while logging the failure at debug/warning level for observability.
    """
    req_headers: dict[str, str] = {"Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    if token and "Authorization" not in req_headers:
        req_headers["Authorization"] = f"Bearer {token.strip()}"

    data: bytes | None = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json; charset=utf-8")

    req = urllib.request.Request(url, data=data, headers=req_headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            if not raw:
                return int(resp.status), {}
            try:
                return int(resp.status), json.loads(raw)
            except json.JSONDecodeError:
                return int(resp.status), {"raw": raw}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed: Any = json.loads(raw) if raw else {"error": str(exc)}
        except json.JSONDecodeError:
            parsed = {"error": raw or str(exc)}
        return int(exc.code), parsed
    except urllib.error.URLError as exc:
        logger.debug("HTTP %s %s failed: %s", method.upper(), url, exc.reason)
        return 0, {"ok": False, "error": str(exc.reason)}
    except OSError as exc:
        logger.debug("HTTP %s %s OS error: %s", method.upper(), url, exc)
        return 0, {"ok": False, "error": str(exc)}


def get_json(
    url: str,
    *,
    token: str = "",
    headers: dict[str, str] | None = None,
    timeout: float = 5.0,
) -> Any | None:
    """Convenience GET helper returning parsed JSON on 2xx responses, or None on failure."""
    status, body = http_json_request("GET", url, token=token, headers=headers, timeout=timeout)
    return body if 200 <= status < 300 else None


def post_json(
    url: str,
    payload: Any,
    *,
    token: str = "",
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> tuple[int, Any]:
    """Convenience POST helper returning `(status_code, parsed_body)`."""
    return http_json_request("POST", url, payload=payload, token=token, headers=headers, timeout=timeout)


class JsonHttpHandlerMixin(BaseHTTPRequestHandler):
    """Reusable JSON response, body-limit, and constant-time Bearer auth helpers."""

    protocol_version = "HTTP/1.1"

    def _send_bytes(self, code: int, body: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, code: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(code, body, "application/json; charset=utf-8")

    def _is_loopback_client(self) -> bool:
        client_ip = (self.client_address[0] if self.client_address else "").strip()
        return is_loopback_host(client_ip)

    def _bearer_token(self) -> str:
        auth = (self.headers.get("Authorization") or "").strip()
        scheme, _, provided = auth.partition(" ")
        if scheme.lower() != "bearer":
            return ""
        return provided.strip()

    def _has_valid_bearer(self, expected_token: str) -> bool:
        if not expected_token:
            return False
        provided = self._bearer_token()
        if not provided:
            return False
        return hmac.compare_digest(provided, expected_token)

    def _read_raw_body(self, *, max_bytes: int) -> tuple[bytes | None, tuple[int, str] | None]:
        raw_len = self.headers.get("Content-Length")
        try:
            length = int(raw_len or "0")
        except ValueError:
            return None, (400, "invalid Content-Length")
        if length <= 0:
            return None, (400, "empty body")
        if length > max_bytes:
            return None, (413, "payload exceeds max upload size")
        return self.rfile.read(length), None

    def _read_json_body(self, *, max_bytes: int) -> tuple[Any | None, tuple[int, str] | None]:
        raw, err = self._read_raw_body(max_bytes=max_bytes)
        if err is not None:
            return None, err
        assert raw is not None
        try:
            return json.loads(raw.decode("utf-8")), None
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None, (400, "invalid json")


def serve_http_forever(
    host: str,
    port: int,
    handler_cls: type[BaseHTTPRequestHandler],
    *,
    banner: str = "",
) -> None:
    """Start a ThreadingHTTPServer and close cleanly on KeyboardInterrupt."""
    srv = ThreadingHTTPServer((host, port), handler_cls)
    if banner:
        logger.info("%s", banner)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
