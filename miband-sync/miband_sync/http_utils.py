"""Shared stdlib HTTP JSON client and ThreadingHTTPServer handler base for miband-sync.

Consolidates outbound JSON transport (used by WorkBench, Nutrition, MR-Mem, Statebar, and
Health Agent bridges) and inbound HTTP/JSON server boilerplate (shared by `web_console.py`
and `server.py`) with zero external dependencies.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

logger = logging.getLogger("miband_sync.http_utils")

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "::ffff:127.0.0.1"})
_DEFAULT_ALLOWED_HOSTNAMES = frozenset({"localhost", "127.0.0.1", "::1"})
_BAD_HOST_CHARS_RE = re.compile(r"[\x00-\x1f\x7f\s/\\@?#]")

ALLOWED_JSON_CONTENT_TYPES = frozenset({"application/json"})
ALLOWED_BINARY_UPLOAD_CONTENT_TYPES = frozenset(
    {
        "application/octet-stream",
        "application/gpx+xml",
        "application/xml",
        "text/xml",
        "application/zip",
        "application/x-zip-compressed",
        "application/vnd.google-earth.kml+xml",
        "application/vnd.google-earth.kmz",
        "application/geo+json",
        "application/json",
        "text/csv",
        "application/x-sqlite3",
        "application/vnd.sqlite3",
    }
)


def is_loopback_host(host: str) -> bool:
    """Return True when `host` is a local loopback address."""
    return str(host or "").strip().lower() in _LOOPBACK_HOSTS


def _parse_host_authority(raw: str) -> tuple[str, int | None] | None:
    """Parse a Host header value into `(lowercase_hostname, explicit_port_or_none)`."""
    val = str(raw or "").strip()
    if not val or _BAD_HOST_CHARS_RE.search(val):
        return None
    try:
        parsed = urllib.parse.urlsplit(f"http://{val}")
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.username is not None
        or parsed.password is not None
        or parsed.path != ""
        or parsed.query != ""
        or parsed.fragment != ""
        or not parsed.hostname
    ):
        return None
    return parsed.hostname.lower(), port


def parse_allowed_hosts(*, listen_host: str = "", extra_hosts: str = "") -> tuple[frozenset[str], frozenset[str]]:
    """Return `(all_allowed_hostnames, configured_gateway_hostnames)`."""
    allowed: set[str] = set(_DEFAULT_ALLOWED_HOSTNAMES)
    configured: set[str] = set()
    lh = str(listen_host or "").strip().lower()
    if lh and lh not in ("0.0.0.0", "::", "*"):
        parsed_lh = _parse_host_authority(lh)
        if parsed_lh is not None:
            allowed.add(parsed_lh[0])
            if parsed_lh[0] not in _DEFAULT_ALLOWED_HOSTNAMES:
                configured.add(parsed_lh[0])
    raw_sources = (
        os.environ.get("MIBAND_ALLOWED_HOSTS", ""),
        os.environ.get("MIBAND_GATEWAY_HOST", ""),
        extra_hosts,
    )
    for src in raw_sources:
        for token in str(src or "").split(","):
            tok = token.strip()
            if not tok:
                continue
            parsed = _parse_host_authority(tok)
            if parsed is not None:
                allowed.add(parsed[0])
                if parsed[0] not in _DEFAULT_ALLOWED_HOSTNAMES:
                    configured.add(parsed[0])
    return frozenset(allowed), frozenset(configured)


def parse_media_type(content_type: str | None) -> str:
    """Extract normalized lowercase media type before any `;` parameters."""
    raw = str(content_type or "").strip()
    if not raw:
        return ""
    return raw.split(";", 1)[0].strip().lower()


def _single_header(headers: Mapping[str, Any], name: str) -> tuple[str, bool]:
    """Return `(value, is_duplicate)` for a header name (case-insensitive)."""
    if hasattr(headers, "get_all"):
        vals = headers.get_all(name)  # type: ignore[attr-defined]
        if not vals:
            return "", False
        if len(vals) > 1:
            return "", True
        return str(vals[0]), False
    target = name.lower()
    matched = [str(v) for k, v in headers.items() if str(k).lower() == target]
    if not matched:
        return "", False
    if len(matched) > 1:
        return "", True
    return matched[0], False


def _matches_host_or_gateway(
    url_str: str,
    *,
    req_hostname: str,
    req_port: int | None,
    configured_hosts: frozenset[str],
    allowed_origins: frozenset[str],
    require_origin_only: bool,
) -> bool:
    raw = str(url_str or "").strip()
    if not raw or raw.lower() == "null":
        return False
    try:
        u = urllib.parse.urlsplit(raw)
        u_port = u.port
    except ValueError:
        return False
    if u.scheme not in ("http", "https") or not u.hostname:
        return False
    if u.username is not None or u.password is not None:
        return False
    if require_origin_only and (u.path not in ("", "/") or u.query or u.fragment):
        return False
    origin_str = f"{u.scheme}://{u.netloc}".lower()
    if origin_str in allowed_origins:
        return True
    u_host = u.hostname.lower()
    if u_host == req_hostname:
        default_port = 443 if u.scheme == "https" else 80
        eff_u_port = u_port if u_port is not None else default_port
        if req_port is not None:
            return eff_u_port == req_port
        return u_port is None or u_port == default_port
    if u_host in configured_hosts:
        return True
    return False


def is_same_origin_request(
    headers: Mapping[str, Any],
    *,
    configured_hosts: frozenset[str] = frozenset(),
) -> bool:
    """Validate Sec-Fetch-Site, Origin, and Referer against the request Host / gateway config."""
    sfs, sfs_dup = _single_header(headers, "Sec-Fetch-Site")
    if sfs_dup:
        return False
    if sfs.strip().lower() == "cross-site":
        return False

    host_raw, host_dup = _single_header(headers, "Host")
    if host_dup:
        return False
    parsed_host = _parse_host_authority(host_raw)
    if parsed_host is None:
        return False
    req_hostname, req_port = parsed_host

    allowed_origins = frozenset(
        tok.strip().rstrip("/").lower()
        for tok in os.environ.get("MIBAND_ALLOWED_ORIGINS", "").split(",")
        if tok.strip()
    )

    origin, origin_dup = _single_header(headers, "Origin")
    if origin_dup:
        return False
    if origin.strip():
        if not _matches_host_or_gateway(
            origin,
            req_hostname=req_hostname,
            req_port=req_port,
            configured_hosts=configured_hosts,
            allowed_origins=allowed_origins,
            require_origin_only=True,
        ):
            return False

    referer, ref_dup = _single_header(headers, "Referer")
    if ref_dup:
        return False
    if referer.strip():
        if not _matches_host_or_gateway(
            referer,
            req_hostname=req_hostname,
            req_port=req_port,
            configured_hosts=configured_hosts,
            allowed_origins=allowed_origins,
            require_origin_only=False,
        ):
            return False

    return True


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
    """Reusable JSON response, body-limit, security headers, and constant-time Bearer auth helpers."""

    protocol_version = "HTTP/1.1"
    csp_policy: str = "default-src 'none'; frame-ancestors 'none'"

    def _write_security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        if self.csp_policy:
            self.send_header("Content-Security-Policy", self.csp_policy)

    def _send_bytes(self, code: int, body: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self._write_security_headers()
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, code: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(code, body, "application/json; charset=utf-8")

    def _check_host_header(self, *, listen_host: str = "") -> bool:
        allowed, _ = parse_allowed_hosts(listen_host=listen_host)
        host_raw, dup = _single_header(self.headers, "Host")
        if dup:
            self._send_json(403, {"ok": False, "error": "host_denied"})
            return False
        parsed = _parse_host_authority(host_raw)
        if parsed is None or parsed[0] not in allowed:
            self._send_json(403, {"ok": False, "error": "host_denied"})
            return False
        return True

    def _check_api_origin(self, *, listen_host: str = "") -> bool:
        _, configured = parse_allowed_hosts(listen_host=listen_host)
        if not is_same_origin_request(self.headers, configured_hosts=configured):
            self._send_json(403, {"ok": False, "error": "cross_origin_denied"})
            return False
        return True

    def _check_mutation_content_type(self, *, allow_binary: bool = False) -> bool:
        mtype = parse_media_type(self.headers.get("Content-Type"))
        allowed = ALLOWED_BINARY_UPLOAD_CONTENT_TYPES if allow_binary else ALLOWED_JSON_CONTENT_TYPES
        if mtype not in allowed:
            self._send_json(415, {"ok": False, "error": "unsupported_media_type"})
            return False
        return True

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
        return hmac.compare_digest(provided.encode("utf-8"), expected_token.encode("utf-8"))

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
