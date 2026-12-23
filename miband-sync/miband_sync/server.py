"""Lightweight stdlib HTTP server + SMB/Sync inbox watcher for miband-sync."""

from __future__ import annotations

import json
import logging
import shutil
import sqlite3
import threading
import time
import urllib.parse
import zipfile
from dataclasses import asdict
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .aggregator import aggregate_day
from .band_bridge import build_band_summary, forward_band_dose_action
from .config import Config
from .gb_importer import import_gadgetbridge_file, sha256_file
from .http_utils import JsonHttpHandlerMixin, is_loopback_host
from .raw_store import HealthRawStore
from .webhook_pusher import push_days_to_nutrition

logger = logging.getLogger(__name__)


class IngestPipeline:
    """Thread-safe coordinator for DB ingestion, archiving, and webhook push."""

    def __init__(self, config: Config, store: HealthRawStore):
        self.config = config
        self.store = store
        self._lock = threading.Lock()
        self._seen_inbox_hashes: dict[str, str] = {}
        self.config.inbox_dir.mkdir(parents=True, exist_ok=True)
        self.config.archive_dir.mkdir(parents=True, exist_ok=True)

    def ingest_file(
        self,
        path: Path,
        *,
        push: bool = True,
        archive: bool = True,
        source_label: str = "gadgetbridge_db",
    ) -> dict[str, Any]:
        with self._lock:
            report = import_gadgetbridge_file(
                path,
                self.store,
                device_id=self.config.device_id,
                tz=self.config.tzinfo,
                mac_suffix=self.config.ble_mac_suffix,
                max_extract_bytes=self.config.max_upload_bytes * 2,
                source_label=source_label,
            )
            archived_to: str | None = None
            if archive:
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                ext = path.suffix.lower() if path.suffix.lower() in {".db", ".zip"} else ".db"
                dest = self.config.archive_dir / f"gb_{stamp}_{report.file_sha256[:10]}{ext}"
                if not dest.exists():
                    shutil.copy2(path, dest)
                archived_to = str(dest)

            push_summary = None
            if push and report.affected_dates:
                ps = push_days_to_nutrition(
                    self.store,
                    self.config,
                    dates=report.affected_dates,
                )
                push_summary = asdict(ps)

            return {
                "ok": True,
                "import": asdict(report),
                "archivedTo": archived_to,
                "nutritionPush": push_summary,
            }

    def scan_inbox_once(self) -> list[dict[str, Any]]:
        """Process any new or updated .db/.zip files dropped into inbox_dir (e.g., via SMB / Feiniu Sync)."""
        results: list[dict[str, Any]] = []
        if not self.config.inbox_dir.is_dir():
            return results

        candidates = sorted(
            [
                p
                for p in self.config.inbox_dir.iterdir()
                if p.is_file()
                and p.suffix.lower() in {".db", ".zip"}
                and not p.name.startswith(".")
                and not p.name.endswith(".tmp")
            ],
            key=lambda p: p.stat().st_mtime,
        )
        for p in candidates:
            try:
                digest = sha256_file(p)
            except OSError:
                continue
            key = str(p.resolve())
            if self._seen_inbox_hashes.get(key) == digest:
                continue
            try:
                res = self.ingest_file(p, push=True, archive=True, source_label="gadgetbridge_inbox")
                self._seen_inbox_hashes[key] = digest
                results.append(res)
                logger.info("Ingested inbox file %s: %s", p.name, res["import"]["counts"])
            except (
                OSError,
                sqlite3.Error,
                zipfile.BadZipFile,
                json.JSONDecodeError,
                ValueError,
                KeyError,
                TypeError,
            ) as exc:
                logger.warning("Failed to ingest inbox file %s: %s", p.name, exc)
                self.store.record_ingest_run(
                    source="gadgetbridge_inbox",
                    origin_ref=p.name,
                    file_sha256=digest,
                    counts={},
                    status="error",
                    error_message=str(exc),
                )
                results.append({"ok": False, "file": p.name, "error": str(exc)})
        return results


def make_handler(config: Config, store: HealthRawStore, pipeline: IngestPipeline):
    class Handler(JsonHttpHandlerMixin):
        server_version = "miband-sync/2.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            logger.info("http %s " + fmt, self.address_string(), *args)

        def _authorized(self) -> bool:
            if not config.ingest_token:
                # Fail-closed when bound outside loopback
                return is_loopback_host(config.listen_host)
            return self._has_valid_bearer(config.ingest_token)

        def do_GET(self) -> None:
            if not self._check_host_header(listen_host=config.listen_host):
                return
            parsed = urllib.parse.urlsplit(self.path)
            qs = urllib.parse.parse_qs(parsed.query)

            if parsed.path == "/health":
                self._send_json(200, {"ok": True, "service": "miband-sync", "deviceId": config.device_id})
                return

            if not self._check_api_origin(listen_host=config.listen_host):
                return

            if not self._authorized():
                self._send_json(401, {"ok": False, "error": "unauthorized"})
                return

            if parsed.path == "/v1/status":
                self._send_json(200, {"ok": True, "deviceId": config.device_id, **store.stats()})
                return

            if parsed.path == "/v1/sleep":
                since = (qs.get("since") or [None])[0]
                limit = int((qs.get("limit") or ["30"])[0])
                sessions = store.query_sleep_sessions(
                    since=since, limit=max(1, min(limit, 365)), device_id=config.device_id
                )
                self._send_json(200, {"ok": True, "count": len(sessions), "sessions": sessions})
                return

            if parsed.path == "/v1/daily":
                since = (qs.get("since") or [None])[0]
                dates = store.list_all_dates(device_id=config.device_id, since=since)
                days = [
                    aggregate_day(store, d, device_id=config.device_id, tz=config.tzinfo).to_dict()
                    for d in dates
                ]
                self._send_json(200, {"ok": True, "count": len(days), "days": days})
                return

            if parsed.path == "/v1/latest":
                dates = store.list_all_dates(device_id=config.device_id)
                latest = (
                    aggregate_day(store, dates[-1], device_id=config.device_id, tz=config.tzinfo).to_dict()
                    if dates
                    else None
                )
                self._send_json(200, {"ok": True, "latest": latest, "stats": store.stats()})
                return

            if parsed.path == "/v1/band-summary":
                self._send_json(200, build_band_summary(store, config))
                return

            self._send_json(404, {"ok": False, "error": "not found"})

        def do_POST(self) -> None:
            if not self._check_host_header(listen_host=config.listen_host):
                return
            if not self._check_api_origin(listen_host=config.listen_host):
                return
            parsed = urllib.parse.urlsplit(self.path)
            if not self._authorized():
                self._send_json(401, {"ok": False, "error": "unauthorized"})
                return

            if parsed.path == "/v1/ingest/db":
                if not self._check_mutation_content_type(allow_binary=True):
                    return
                data, body_err = self._read_raw_body(max_bytes=config.max_upload_bytes)
                if body_err is not None:
                    code, msg = body_err
                    self._send_json(code, {"ok": False, "error": msg})
                    return
                assert data is not None
                fname = self.headers.get("X-Filename", "upload.db")
                ext = ".zip" if fname.lower().endswith(".zip") else ".db"
                tmp_path = config.inbox_dir / f".upload_{int(time.time() * 1000)}{ext}.tmp"
                try:
                    tmp_path.write_bytes(data)
                    res = pipeline.ingest_file(
                        tmp_path,
                        push=True,
                        archive=True,
                        source_label="gadgetbridge_http",
                    )
                    self._send_json(200, res)
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    logger.exception("HTTP ingest failed")
                    self._send_json(500, {"ok": False, "error": str(exc)})
                finally:
                    try:
                        tmp_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                return

            if parsed.path == "/v1/sync/webhook":
                if not self._check_mutation_content_type(allow_binary=False):
                    return
                ps = push_days_to_nutrition(store, config)
                self._send_json(200, {"ok": ps.pushed_failed == 0, "summary": asdict(ps)})
                return

            if parsed.path == "/v1/band-action":
                if not self._check_mutation_content_type(allow_binary=False):
                    return
                req_body, body_err = self._read_json_body(max_bytes=16384)
                if body_err is not None:
                    code, msg = body_err
                    self._send_json(code if code == 413 else 400, {"ok": False, "error": msg})
                    return
                action = req_body.get("action") if isinstance(req_body, dict) else None
                if action == "log_dose":
                    med = str(req_body.get("medication") or "").strip()
                    if not med:
                        self._send_json(400, {"ok": False, "error": "medication required"})
                        return
                    code, resp_obj = forward_band_dose_action(
                        config,
                        medication=med,
                        amount=str(req_body.get("amount") or "1份"),
                        note=str(req_body.get("note") or "小米手环快捷打卡"),
                    )
                    self._send_json(code if 200 <= code < 600 else 502, resp_obj)
                    return
                self._send_json(400, {"ok": False, "error": f"unsupported action: {action}"})
                return

            self._send_json(404, {"ok": False, "error": "not found"})

        def do_PUT(self) -> None:
            if not self._check_host_header(listen_host=config.listen_host):
                return
            if not self._check_api_origin(listen_host=config.listen_host):
                return
            if not self._check_mutation_content_type(allow_binary=False):
                return
            self._send_json(405, {"ok": False, "error": "method not allowed"})

        def do_DELETE(self) -> None:
            if not self._check_host_header(listen_host=config.listen_host):
                return
            if not self._check_api_origin(listen_host=config.listen_host):
                return
            if not self._check_mutation_content_type(allow_binary=False):
                return
            self._send_json(405, {"ok": False, "error": "method not allowed"})

    return Handler


def run_server(config: Config, store: HealthRawStore) -> None:
    if not is_loopback_host(config.listen_host) and not config.ingest_token:
        raise RuntimeError(
            "Refusing to bind outside loopback without MIBAND_INGEST_TOKEN (fail-closed)"
        )
    pipeline = IngestPipeline(config, store)
    stop_event = threading.Event()

    def watch_loop() -> None:
        while not stop_event.is_set():
            try:
                pipeline.scan_inbox_once()
            except Exception:
                logger.exception("Inbox scan error")
            stop_event.wait(max(5, config.watch_interval_sec))

    watcher = threading.Thread(target=watch_loop, name="inbox-watcher", daemon=True)
    watcher.start()

    httpd = ThreadingHTTPServer(
        (config.listen_host, config.listen_port),
        make_handler(config, store, pipeline),
    )
    logger.info(
        "miband-sync listening on http://%s:%d (inbox=%s)",
        config.listen_host,
        config.listen_port,
        config.inbox_dir,
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        httpd.server_close()
