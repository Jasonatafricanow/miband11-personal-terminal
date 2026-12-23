"""Unified NAS Readiness, Mobile SPPv2 Bridge & AI Health Agent HTTP Console (:8788).

Serves:
- Porcelain Light Readiness Web UI (loaded from `web_assets/readiness_console.html`)
- Mobile Bridge APIs (`/api/mobile/*`: Health Connect v2 export, raw-bin upload, RPK proxy,
  heartbeat/outbox polling, OTA artifacts, 7-source all-day timeline)
- DeskCoach & PC Presence APIs (`/api/desk-status`, `/api/pc-presence`)
- AI Agent & Long-Term Memory APIs (`/api/agent/status`, `/api/agent/evaluate`, `/api/agent/sync-memory`)
- Football GPX / Pitch Calibration APIs (`/api/data`, `/api/upload-gpx`, `/api/quick-match`, etc.)
"""

from __future__ import annotations

import base64
import hmac
import html as html_lib
import json
import logging
import math
import os
import sqlite3
import urllib.parse
from dataclasses import asdict
from functools import lru_cache
from pathlib import Path
from typing import Any

from .config import Config
from .desk_coach import DeskCoach, load_pc_presence, save_pc_presence
from .family_vault import build_family_member_overview, list_family_members
from .football_bridge import build_football_dashboard_data, get_football_store
from .football_store import (
    analyze_gpx_bytes,
    archive_raw_track_file,
    build_quick_match_from_band_hr,
    generate_demo_gpx_bytes,
)
from .geo_calibration import (
    batch_calibrate_clusters,
    build_tracks_overview,
    cross_match_mine_sites,
    delete_mine_site,
    import_google_timeline_bytes,
    import_mine_sites_bytes,
    resolve_vault_dir,
    snap_vault_track_osrm,
    update_cluster_label,
    upsert_mine_site,
)
from .health_auth import (
    HealthActor,
    HouseholdRegistry,
    build_member_capabilities,
    has_gateway_auth_headers,
    load_gateway_secret,
    load_household_registry,
    verify_gateway_headers,
)
from .http_utils import JsonHttpHandlerMixin, is_loopback_host, serve_http_forever
from .intervention_agent import (
    detect_physiological_anomalies,
    load_intervention_ledger,
    run_proactive_health_cycle,
)
from .mcp_server import (
    GUIDE_RESOURCE_URI,
    INTERPRETATION_QUICK_RULES,
    load_health_interpretation_guide,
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
from .mobile_bridge import (
    append_mobile_timeline_events,
    build_day_activity_timeline,
    export_health_connect_delta,
    ingest_garmin_fit_upload,
    ingest_mobile_raw_bins,
    proxy_mobile_rpk_command,
    read_mobile_artifact_json,
    record_mobile_command_result,
    record_mobile_heartbeat_and_poll_outbox,
    resolve_personal_hrr_baseline,
)
from .pro_sports import compute_athlete_performance_profile
from .raw_store import HealthRawStore
from .sleep_calibrator import apply_sleep_calibration, find_sleep_start_for_date
from .xiaomi_sports import build_workout_track_payload

logger = logging.getLogger("miband_sync.web_console")

_TEMPLATE_PATH = Path(__file__).with_name("web_assets") / "readiness_console.html"
_TRACKS_MAP_PATH = Path(__file__).with_name("web_assets") / "tracks_map.html"
_FAMILY_DASHBOARD_PATH = Path(__file__).with_name("web_assets") / "family_dashboard.html"
MAX_CONSOLE_POST_BYTES = 25 * 1024 * 1024
MAX_TIMELINE_POST_BYTES = 80 * 1024 * 1024

WEB_CONSOLE_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' https://unpkg.com; "
    "style-src 'self' 'unsafe-inline' https://unpkg.com; "
    "img-src 'self' data: blob: https:; "
    "connect-src 'self'; "
    "font-src 'self' data:; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'"
)

_BINARY_UPLOAD_PATHS = frozenset(
    {
        "/api/upload-gpx",
        "/api/mobile/sports/upload-track",
        "/api/mobile/football/upload-track",
        "/api/tracks/mines/import",
        "/api/tracks/import-google-timeline",
    }
)


@lru_cache(maxsize=1)
def load_console_html() -> str:
    """Load the externalized unified Clinical Ledger & Spine HTML template."""
    return _TEMPLATE_PATH.read_text(encoding="utf-8")


@lru_cache(maxsize=1)
def load_tracks_map_html() -> str:
    """Load the interactive GPS trajectory & mine-site exploration map HTML template."""
    return _TRACKS_MAP_PATH.read_text(encoding="utf-8")


@lru_cache(maxsize=1)
def load_family_dashboard_html() -> str:
    """Load the member-isolated read-only family health dashboard HTML template."""
    return _FAMILY_DASHBOARD_PATH.read_text(encoding="utf-8")


def make_console_handler(config: Config, store: HealthRawStore):
    gateway_secret = load_gateway_secret(
        inline_secret=config.health_gateway_secret,
        secret_file=config.health_gateway_secret_file,
    )
    reg_cache: dict[str, Any] = {"mtime_ns": None, "reg": None}

    def _get_registry() -> HouseholdRegistry:
        hh_path = config.household_config_path
        if hh_path is None:
            env_p = (os.getenv("MIBAND_HOUSEHOLD_CONFIG") or os.getenv("HOUSEHOLD_CONFIG") or "").strip()
            hh_path = Path(env_p) if env_p else None
        mtime_ns: int | None = None
        if hh_path is not None and hh_path.is_file():
            try:
                mtime_ns = hh_path.stat().st_mtime_ns
            except OSError:
                mtime_ns = None
        if reg_cache["reg"] is None or reg_cache["mtime_ns"] != mtime_ns:
            reg_cache["reg"] = load_household_registry(hh_path, primary_fallback=config.nutrition_member_id)
            reg_cache["mtime_ns"] = mtime_ns
        return reg_cache["reg"]

    def _render_auth_error_html(status: int, message: str) -> bytes:
        safe_msg = html_lib.escape(message)
        return (
            "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>健康检视台 · 访问受限</title>"
            "<style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;"
            "background:#F8F7F3;color:#1D1D1C;font-family:-apple-system,BlinkMacSystemFont,'PingFang SC','Microsoft YaHei',sans-serif;padding:20px}"
            ".card{max-width:420px;background:#FFF;border:1px solid #E2DED3;border-radius:12px;padding:24px}"
            "h1{margin:0 0 8px;font-size:18px}p{margin:0;font-size:14px;color:#4A4A47;line-height:1.6}</style>"
            f"</head><body><main class='card'><h1>访问受限 ({status})</h1><p>{safe_msg}</p></main></body></html>"
        ).encode()

    class Handler(JsonHttpHandlerMixin):
        server_version = "miband-web-console/2.2"
        csp_policy = WEB_CONSOLE_CSP

        def log_message(self, fmt: str, *args: Any) -> None:
            logger.info("web-console %s " + fmt, self.address_string(), *args)

        def _configured_service_tokens(self) -> list[str]:
            return [
                tok.strip()
                for tok in (
                    os.environ.get("MIBAND_MOBILE_TOKEN", ""),
                    os.environ.get("MIBAND_PRESENCE_TOKEN", ""),
                    config.ingest_token,
                    os.environ.get("MIBAND_INGEST_TOKEN", ""),
                )
                if tok and tok.strip()
            ]

        def _has_service_token(self) -> bool:
            expected_candidates = self._configured_service_tokens()
            if not expected_candidates:
                return False
            got = (
                self.headers.get("X-Presence-Token")
                or self.headers.get("X-API-Token")
                or self._bearer_token()
            ).strip()
            if not got:
                return False
            got_b = got.encode("utf-8")
            return any(hmac.compare_digest(got_b, exp.encode("utf-8")) for exp in expected_candidates)

        def _resolve_actor(self, *, html_error: bool = False) -> tuple[HealthActor | None, HouseholdRegistry | None]:
            reg = _get_registry()
            if has_gateway_auth_headers(self.headers):
                actor, err = verify_gateway_headers(self.headers, secret=gateway_secret, registry=reg)
                if err is not None:
                    status, code, msg = err
                    if html_error:
                        self._send_bytes(status, _render_auth_error_html(status, msg), "text/html; charset=utf-8")
                    else:
                        self._send_json(status, {"ok": False, "code": code, "error": msg})
                    return None, None
                return actor, reg

            if self._has_service_token():
                pm = reg.get(reg.primary)
                return (
                    HealthActor(
                        member_id=reg.primary,
                        name=pm.name if pm else "本人",
                        role=pm.role if pm else "guardian",
                        mode=pm.mode if pm else "performance",
                        managed_members=pm.managed_members if pm else (),
                        allowed_members=tuple(m.member_id for m in reg.members),
                        is_admin=True,
                        source="service",
                        family_vault_id=pm.family_vault_id if pm else None,
                        is_service=True,
                    ),
                    reg,
                )

            if gateway_secret is not None:
                msg = "请通过飞牛或中枢网关认证后访问"
                if html_error:
                    self._send_bytes(401, _render_auth_error_html(401, msg), "text/html; charset=utf-8")
                else:
                    self._send_json(401, {"ok": False, "code": "UNAUTHORIZED", "error": msg})
                return None, None

            if self._is_loopback_client():
                pm = reg.get(reg.primary)
                return (
                    HealthActor(
                        member_id=reg.primary,
                        name=pm.name if pm else "本人",
                        role=pm.role if pm else "guardian",
                        mode=pm.mode if pm else "performance",
                        managed_members=pm.managed_members if pm else (),
                        allowed_members=tuple(m.member_id for m in reg.members),
                        is_admin=True,
                        source="legacy",
                        family_vault_id=pm.family_vault_id if pm else None,
                        is_service=True,
                    ),
                    reg,
                )

            if html_error:
                self._send_bytes(401, _render_auth_error_html(401, "未授权访问"), "text/html; charset=utf-8")
            else:
                self._send_json(401, {"ok": False, "code": "UNAUTHORIZED", "error": "unauthorized"})
            return None, None

        def _require_owner_actor(self, *, html_error: bool = False) -> HealthActor | None:
            actor, reg = self._resolve_actor(html_error=html_error)
            if actor is None or reg is None:
                return None
            if not actor.is_service and actor.member_id != reg.primary:
                msg = "仅本人可访问该个人数据模块"
                if html_error:
                    self._send_bytes(403, _render_auth_error_html(403, msg), "text/html; charset=utf-8")
                else:
                    self._send_json(403, {"ok": False, "code": "FORBIDDEN_MEMBER", "error": msg})
                return None
            return actor

        def _require_service_actor(self) -> tuple[HealthActor | None, HouseholdRegistry | None]:
            actor, reg = self._resolve_actor()
            if actor is None or reg is None:
                return None, None
            if not actor.is_service:
                self._send_json(403, {"ok": False, "code": "AGENT_ONLY", "error": "该异常提取接口仅限后台 Agent 调用"})
                return None, None
            return actor, reg

        def _check_mobile_auth(self) -> bool:
            """Allow trusted loopback (local reverse gateway :8780) or valid API/Presence/Bearer token.

            Fail-closed for non-loopback clients whenever `MIBAND_MOBILE_TOKEN`, `MIBAND_PRESENCE_TOKEN`,
            or `MIBAND_INGEST_TOKEN` is configured.
            """
            if self._is_loopback_client():
                return True
            return self._has_service_token()

        def _check_memory_approver_auth(self) -> tuple[bool, str]:
            """Strict owner-certification auth for editing, approving, rolling back, or amending MR-Mem records.

            When `MRMEM_APPROVER_TOKEN` is set, EVERY caller (including loopback) must present it via
            `X-Approver-Token` or `Authorization: Bearer ...` so automated local jobs cannot self-approve.
            When unset, strictly loopback-only (fail-closed for non-loopback clients).
            """
            expected = (config.mrmem_approver_token or os.environ.get("MIBAND_MEMORY_APPROVER_TOKEN") or "").strip()
            if expected:
                got = (self.headers.get("X-Approver-Token") or self._bearer_token()).strip()
                if not got or not hmac.compare_digest(got.encode("utf-8"), expected.encode("utf-8")):
                    return False, "approver_token_required"
                return True, "token_verified"
            if not self._is_loopback_client():
                return False, "loopback_or_approver_token_required"
            return True, "loopback_owner"

        def _send_redirect(self, location: str, status: int = 302) -> None:
            self.send_response(status)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self._write_security_headers()
            self.end_headers()

        def _extract_ewma_readiness(self, det: dict[str, Any]) -> dict[str, Any]:
            return {
                "date": det.get("date"),
                "readinessScore": det.get("readinessScore"),
                "readinessTier": det.get("readinessTier"),
                "ewmaBaseline": det.get("ewmaBaseline"),
                "hrvAutonomic": det.get("hrvAutonomic"),
                "sleepRegularity": det.get("sleepRegularity"),
                "current": det.get("current"),
                "seatedMinutes": det.get("seatedMinutes"),
                "anomalyCount": det.get("anomalyCount"),
                "highestSeverity": det.get("highestSeverity"),
                "anomalies": det.get("anomalies") or [],
            }

        def _build_owner_physio_bundle(self, *, date_str: str = "") -> dict[str, Any]:
            dash = build_football_dashboard_data(store, config)
            try:
                det = detect_physiological_anomalies(store, config, football_dash_override=dash)
                dash["ewmaReadiness"] = self._extract_ewma_readiness(det)
                dash["illnessRecovery"] = det.get("illnessRecovery")
                dash["circadianRisk"] = det.get("circadianRisk")
                dash["hrMotionResiduals"] = det.get("hrMotionResiduals")
            except (sqlite3.Error, OSError, ValueError, KeyError, TypeError) as exc:
                logger.debug("Skipping illness/circadian enrichment on owner physio: %s", exc)
            bstate = store.classify_band_activity_state(config.device_id)
            spo2_snap: dict[str, Any] | None = None
            try:
                from .smart_spo2 import get_spo2_scheduler_readonly_summary

                spo2_snap = get_spo2_scheduler_readonly_summary(config)
            except (OSError, json.JSONDecodeError, sqlite3.Error, ValueError, KeyError, TypeError) as exc:
                logger.debug("Skipping spo2Scheduler on owner physio: %s", exc)
            timeline_day: dict[str, Any] | None = None
            try:
                timeline_day = build_day_activity_timeline(store, config, date_str=date_str)
            except (OSError, sqlite3.Error, json.JSONDecodeError, ValueError, KeyError, TypeError) as exc:
                logger.debug("Skipping timelineDay on owner physio: %s", exc)
            return {
                "ok": True,
                "kind": "live_wearable",
                "data": dash,
                "deskStatus": {
                    "bandState": bstate,
                    "spo2Scheduler": spo2_snap,
                },
                "timelineDay": timeline_day,
            }

        def do_GET(self) -> None:
            if not self._check_host_header(listen_host=config.listen_host):
                return
            parsed_url = urllib.parse.urlsplit(self.path)
            path = parsed_url.path
            qs = urllib.parse.parse_qs(parsed_url.query)

            if path == "/health":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "service": "miband-web-console",
                        "gatewayAuth": gateway_secret is not None,
                    },
                )
                return

            if path.startswith("/api/"):
                if not self._check_api_origin(listen_host=config.listen_host):
                    return

            if path in ("/", "/football", "/console", "/index.html"):
                if gateway_secret is not None or has_gateway_auth_headers(self.headers):
                    actor, _reg = self._resolve_actor(html_error=True)
                    if actor is None:
                        return
                self._send_bytes(200, load_console_html().encode("utf-8"), "text/html; charset=utf-8")
                return

            if path in ("/family", "/family-health"):
                # Standalone family showcase retired; redirect into authenticated per-user Clinical Ledger.
                self._send_redirect("/")
                return

            if path in ("/tracks", "/map", "/tracks-map"):
                if self._require_owner_actor(html_error=True) is None:
                    return
                if (qs.get("legacy") or [""])[0].strip() == "1":
                    self._send_bytes(200, load_tracks_map_html().encode("utf-8"), "text/html; charset=utf-8")
                else:
                    self._send_redirect("/#sports-tracks")
                return

            if path == "/api/me":
                actor, reg = self._resolve_actor()
                if actor is None or reg is None:
                    return
                req_as = (qs.get("as") or [actor.member_id])[0].strip() or actor.member_id
                if not actor.can_access(req_as):
                    self._send_json(403, {"ok": False, "code": "FORBIDDEN_MEMBER", "error": "无权切换至该成员视角"})
                    return
                target_member = reg.get(req_as)
                if target_member is None:
                    self._send_json(404, {"ok": False, "code": "MEMBER_NOT_FOUND", "error": "未找到该家庭成员"})
                    return
                allowed_views: list[dict[str, Any]] = []
                # Always show strictly self + managed children (never expose another adult in the switcher)
                for mid in (actor.member_id, *actor.managed_members):
                    mm = reg.get(mid)
                    if mm is None:
                        continue
                    if mm.member_id != actor.member_id and mm.role != "child":
                        continue
                    allowed_views.append(
                        {
                            "memberId": mm.member_id,
                            "name": mm.name,
                            "role": mm.role,
                            "mode": mm.mode,
                            "relation": "self" if mm.member_id == actor.member_id else "child",
                        }
                    )
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "assistantName": reg.assistant_name,
                        "actor": {
                            "memberId": actor.member_id,
                            "name": actor.name,
                            "role": actor.role,
                            "mode": actor.mode,
                            "source": actor.source,
                            "isAdmin": actor.is_admin,
                        },
                        "viewAs": target_member.member_id,
                        "viewMember": {
                            "memberId": target_member.member_id,
                            "name": target_member.name,
                            "role": target_member.role,
                            "mode": target_member.mode,
                        },
                        "allowedViews": allowed_views,
                        "capabilities": build_member_capabilities(
                            target_member,
                            data_dir=config.data_dir,
                            primary_id=reg.primary,
                        ),
                        "routes": {
                            "nutritionBase": "/nutrition",
                            "physioBase": "",
                        },
                    },
                )
                return

            if path == "/api/member/physio":
                actor, reg = self._resolve_actor()
                if actor is None or reg is None:
                    return
                req_as = (qs.get("as") or [actor.member_id])[0].strip() or actor.member_id
                if not actor.can_access(req_as):
                    self._send_json(403, {"ok": False, "code": "FORBIDDEN_MEMBER", "error": "无权访问该成员的生理数据"})
                    return
                target_member = reg.get(req_as)
                if target_member is None:
                    self._send_json(404, {"ok": False, "code": "MEMBER_NOT_FOUND", "error": "未找到该家庭成员"})
                    return
                days_raw = (qs.get("days") or ["45"])[0].strip()
                days = max(7, min(365, int(days_raw))) if days_raw.isdigit() else 45
                date_str = (qs.get("date") or [""])[0].strip()
                if target_member.member_id == reg.primary:
                    bundle = self._build_owner_physio_bundle(date_str=date_str)
                    bundle["memberId"] = target_member.member_id
                    bundle["name"] = target_member.name
                    self._send_json(200, bundle)
                    return
                if target_member.family_vault_id:
                    ov = build_family_member_overview(
                        config.data_dir,
                        member_id=target_member.family_vault_id,
                        days=days,
                    )
                    # Strip cross-member listing and server paths from personal response
                    sanitized = {k: v for k, v in ov.items() if k not in ("members", "isolatedDir")}
                    self._send_json(
                        200 if ov.get("ok") else 404,
                        {
                            "ok": bool(ov.get("ok")),
                            "memberId": target_member.member_id,
                            "name": target_member.name,
                            "kind": "apple_health_archive",
                            "archive": sanitized,
                        },
                    )
                    return
                if target_member.role == "child":
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "memberId": target_member.member_id,
                            "name": target_member.name,
                            "kind": "child_profile",
                            "note": "儿童档案生理信息由饮食摄入、补剂、体温与用药/症状记录统一承接。",
                        },
                    )
                    return
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "memberId": target_member.member_id,
                        "name": target_member.name,
                        "kind": "minimal_profile",
                        "note": "当前尚未绑定实时可穿戴设备数据源。",
                    },
                )
                return

            if path == "/api/agent/interpretation-guide":
                actor, _reg = self._require_service_actor()
                if actor is None:
                    return
                if not self._check_mobile_auth():
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return
                md = load_health_interpretation_guide()
                if (qs.get("format") or [""])[0].strip().lower() in ("md", "markdown", "text"):
                    self._send_bytes(200, md.encode("utf-8"), "text/markdown; charset=utf-8")
                    return
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "guideResource": GUIDE_RESOURCE_URI,
                        "skillName": "health-data-interpretation",
                        "version": "v1",
                        "quickRules": list(INTERPRETATION_QUICK_RULES),
                        "markdown": md,
                    },
                )
                return

            if path == "/api/agent/family-anomalies":
                actor, reg = self._require_service_actor()
                if actor is None or reg is None:
                    return
                if not self._check_mobile_auth():
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return
                day_str = (qs.get("date") or [""])[0].strip() or None
                member_alerts: list[dict[str, Any]] = []
                for m in reg.members:
                    if m.member_id == reg.primary:
                        try:
                            det = detect_physiological_anomalies(store, config, as_of_date=day_str)
                            illness = det.get("illnessRecovery") or {}
                            circ = det.get("circadianRisk") or {}
                            brage = det.get("hrMotionResiduals") or {}
                            sleep_eps = [
                                ep for ep in (brage.get("elevatedEpisodes") or [])
                                if ep.get("context") == "sleep" or ep.get("label") == "SLEEP_HR_ELEV"
                            ]
                            member_alerts.append(
                                {
                                    "memberId": m.member_id,
                                    "name": m.name,
                                    "source": "live_wearable",
                                    "date": det.get("date"),
                                    "readinessScore": det.get("readinessScore"),
                                    "readinessTier": det.get("readinessTier"),
                                    "highestSeverity": det.get("highestSeverity"),
                                    "anomalies": det.get("anomalies") or [],
                                    "illnessActive": bool(illness.get("active")),
                                    "illnessPhase": illness.get("recoveryStage") or illness.get("phase"),
                                    "illnessPhaseLabel": illness.get("recoveryStageLabel"),
                                    "circadianSeverity": circ.get("driftRiskLevel") or circ.get("status"),
                                    "sleepHrElevated": bool(sleep_eps),
                                    "sleepHrEpisodes": len(sleep_eps),
                                }
                            )
                        except (OSError, sqlite3.Error, json.JSONDecodeError, ValueError, KeyError, TypeError) as exc:
                            member_alerts.append({"memberId": m.member_id, "name": m.name, "error": str(exc)})
                    elif m.family_vault_id:
                        ov = build_family_member_overview(config.data_dir, member_id=m.family_vault_id, days=14)
                        if ov.get("ok"):
                            canon = next((p for p in (ov.get("phaseSummaries") or []) if p.get("isCanonical")), None)
                            canon_rhr = (canon or {}).get("vitals", {}).get("avgRhr")
                            if canon_rhr is None:
                                canon_rhr = (ov.get("canonicalVitals") or {}).get("avgRhr")
                            rec30 = ov.get("recent30d") or {}
                            latest_rhr = rec30.get("avgRhr")
                            latest_date = rec30.get("asOfDate")
                            alerts: list[str] = []
                            if (
                                canon_rhr is not None
                                and latest_rhr is not None
                                and float(latest_rhr) - float(canon_rhr) >= 8.0
                            ):
                                alerts.append(f"近30日静息心率均值 {latest_rhr} bpm 较基线 {canon_rhr} 偏高")
                            member_alerts.append(
                                {
                                    "memberId": m.member_id,
                                    "name": m.name,
                                    "source": "apple_health_archive",
                                    "exportDate": (ov.get("member") or {}).get("exportDate"),
                                    "latestDate": latest_date,
                                    "latestRhr": latest_rhr,
                                    "canonicalRhr": canon_rhr,
                                    "anomalies": alerts,
                                }
                            )
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "interpretationGuideSkill": "health-data-interpretation",
                        "interpretationGuideUrl": "/api/agent/interpretation-guide",
                        "members": member_alerts,
                    },
                )
                return

            if path == "/api/family/members":
                actor, _reg = self._resolve_actor()
                if actor is None:
                    return
                if not self._check_mobile_auth():
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return
                all_members = list_family_members(config.data_dir)
                if not actor.is_service:
                    all_members = [
                        {k: v for k, v in m.items() if k != "isolatedDir"}
                        for m in all_members
                        if actor.family_vault_id and m.get("memberId") == actor.family_vault_id
                    ]
                self._send_json(200, {"ok": True, "members": all_members})
                return

            if path == "/api/family/overview":
                actor, _reg = self._resolve_actor()
                if actor is None:
                    return
                if not self._check_mobile_auth():
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return
                member_id = (qs.get("member") or [""])[0].strip()
                if not actor.is_service:
                    if not actor.family_vault_id or (member_id and member_id != actor.family_vault_id):
                        self._send_json(403, {"ok": False, "code": "FORBIDDEN_MEMBER", "error": "无权访问其他成员档案"})
                        return
                    member_id = actor.family_vault_id
                days_raw = (qs.get("days") or ["45"])[0].strip()
                days = int(days_raw) if days_raw.isdigit() else 45
                res = build_family_member_overview(config.data_dir, member_id=member_id, days=days)
                if not actor.is_service:
                    res = {k: v for k, v in res.items() if k not in ("members", "isolatedDir")}
                self._send_json(200 if res.get("ok") else 404, res)
                return

            if path == "/api/tracks/overview":
                if self._require_owner_actor() is None:
                    return
                if not self._check_mobile_auth():
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return
                reg_q = (qs.get("region") or [""])[0].strip()
                yr_raw = (qs.get("year") or [""])[0].strip()
                yr = int(yr_raw) if yr_raw.isdigit() else None
                cat = (qs.get("category") or [""])[0].strip()
                vault_dir = resolve_vault_dir(config.archive_dir)
                self._send_json(200, build_tracks_overview(vault_dir, region=reg_q, year=yr, category=cat))
                return

            if path == "/api/data":
                if self._require_owner_actor() is None:
                    return
                dash = build_football_dashboard_data(store, config)
                try:
                    det = detect_physiological_anomalies(store, config, football_dash_override=dash)
                    dash["ewmaReadiness"] = self._extract_ewma_readiness(det)
                    dash["illnessRecovery"] = det.get("illnessRecovery")
                    dash["circadianRisk"] = det.get("circadianRisk")
                    dash["hrMotionResiduals"] = det.get("hrMotionResiduals")
                except (sqlite3.Error, OSError, ValueError, KeyError, TypeError) as exc:
                    logger.debug("Skipping illness/circadian enrichment on /api/data: %s", exc)
                self._send_json(200, dash)
                return

            if path == "/api/desk-status":
                if self._require_owner_actor() is None:
                    return
                bstate = store.classify_band_activity_state(config.device_id)
                pc = load_pc_presence(config.data_dir)
                coach = DeskCoach(config.data_dir)
                spo2_snap: dict[str, Any] | None = None
                try:
                    from .smart_spo2 import get_spo2_scheduler_readonly_summary

                    spo2_snap = get_spo2_scheduler_readonly_summary(config)
                except (OSError, json.JSONDecodeError, sqlite3.Error, ValueError, KeyError, TypeError) as exc:
                    logger.debug("Skipping spo2Scheduler on /api/desk-status: %s", exc)
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "bandState": bstate,
                        "pcPresence": pc,
                        "coachState": coach.snapshot(),
                        "spo2Scheduler": spo2_snap,
                    },
                )
                return

            if path == "/api/agent/status":
                if self._require_owner_actor() is None:
                    return
                if not self._check_mobile_auth():
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return
                day_str = (qs.get("date") or [""])[0].strip() or None
                det = detect_physiological_anomalies(store, config, as_of_date=day_str)
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "detection": det,
                        "mrmem": MrMemClient.from_config(config, timeout=3.0).health(),
                        "statebar": StatebarClient.from_config(config, timeout=3.0).health(),
                        "recentInterventions": load_intervention_ledger(config.data_dir, limit=10),
                    },
                )
                return

            if path == "/api/memory/proposals":
                if self._require_owner_actor() is None:
                    return
                if not self._check_mobile_auth():
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return
                status_f = (qs.get("status") or [""])[0].strip() or None
                day_f = (qs.get("date") or [""])[0].strip() or None
                lim = int((qs.get("limit") or ["30"])[0] or "30")
                self._send_json(200, list_action_proposals(store, status=status_f, day_date=day_f, limit=lim))
                return

            if path.startswith("/api/memory/proposals/"):
                if self._require_owner_actor() is None:
                    return
                if not self._check_mobile_auth():
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return
                pid = urllib.parse.unquote(path[len("/api/memory/proposals/") :]).strip()
                res = get_action_proposal(store, pid)
                self._send_json(200 if res.get("ok") else 404, res)
                return

            if path == "/api/mobile/health/export":
                if self._require_owner_actor() is None:
                    return
                if not self._check_mobile_auth():
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return
                since_ms = int((qs.get("since_ms") or ["0"])[0] or "0")
                sl_raw = (qs.get("sleep_since_ms") or [""])[0]
                sleep_since_ms = int(sl_raw) if sl_raw.strip().isdigit() else None
                hrv_raw = (qs.get("hrv_since_ms") or [""])[0]
                hrv_since_ms = int(hrv_raw) if hrv_raw.strip().isdigit() else None
                limit = int((qs.get("limit") or ["1440"])[0] or "1440")
                inc_diet = (qs.get("include_diet") or ["1"])[0] not in ("0", "false", "False")
                self._send_json(
                    200,
                    export_health_connect_delta(
                        store,
                        config,
                        since_ms=since_ms,
                        sleep_since_ms=sleep_since_ms,
                        hrv_since_ms=hrv_since_ms,
                        limit=limit,
                        include_diet=inc_diet,
                    ),
                )
                return

            if path in ("/api/sports/pro-profile", "/api/mobile/sports/pro-profile"):
                if self._require_owner_actor() is None:
                    return
                if path.startswith("/api/mobile/") and not self._check_mobile_auth():
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return
                days_raw = (qs.get("days") or ["90"])[0]
                try:
                    days_i = max(7, min(3650, int(days_raw)))
                except ValueError:
                    days_i = 90
                as_of = (qs.get("date") or [""])[0].strip() or None
                self._send_json(
                    200,
                    compute_athlete_performance_profile(
                        store,
                        config.device_id,
                        tz=config.tzinfo,
                        hr_max_fallback=getattr(config, "user_hr_max", 190),
                        history_days=days_i,
                        as_of_date=as_of,
                    ),
                )
                return

            if path in ("/api/sports/workout-track", "/api/mobile/sports/workout-track"):
                if self._require_owner_actor() is None:
                    return
                if path.startswith("/api/mobile/") and not self._check_mobile_auth():
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return
                st_raw = (qs.get("start_ts_ms") or qs.get("startTsMs") or [""])[0].strip()
                st_ms = int(st_raw) if st_raw.isdigit() else None
                mp_raw = (qs.get("max_points") or qs.get("maxPoints") or ["500"])[0].strip()
                mp_i = int(mp_raw) if mp_raw.isdigit() else 500
                rhr_p, hrmax_p = resolve_personal_hrr_baseline(
                    store, config.device_id, default_hr_max=getattr(config, "user_hr_max", 190)
                )
                self._send_json(
                    200,
                    build_workout_track_payload(
                        store,
                        device_id=config.device_id,
                        tz=config.tzinfo,
                        start_ts_ms=st_ms,
                        hr_rest=rhr_p,
                        hr_max=hrmax_p,
                        max_points=mp_i,
                    ),
                )
                return

            if path == "/api/mobile/timeline/day":
                if self._require_owner_actor() is None:
                    return
                if not self._check_mobile_auth():
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return
                day_str = (qs.get("date") or [""])[0].strip()
                self._send_json(200, build_day_activity_timeline(store, config, date_str=day_str))
                return

            if path == "/api/mobile/spo2/status":
                if self._require_owner_actor() is None:
                    return
                if not self._check_mobile_auth():
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return
                try:
                    from .smart_spo2 import get_spo2_scheduler_status

                    force_r = (qs.get("refresh") or ["0"])[0] in ("1", "true", "True")
                    self._send_json(
                        200,
                        get_spo2_scheduler_status(
                            store,
                            config,
                            force_eval=force_r,
                            min_force_gap_sec=30.0 if force_r else 0.0,
                        ),
                    )
                except (
                    OSError,
                    sqlite3.Error,
                    json.JSONDecodeError,
                    ValueError,
                    KeyError,
                    TypeError,
                    RuntimeError,
                ) as exc:
                    logger.warning("GET /api/mobile/spo2/status error: %s", exc)
                    self._send_json(500, {"ok": False, "error": "internal_error"})
                return

            if path.startswith("/api/mobile/band/artifact/"):
                if self._require_owner_actor() is None:
                    return
                if not self._check_mobile_auth():
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return
                fname = urllib.parse.unquote(path[len("/api/mobile/band/artifact/") :])
                res = read_mobile_artifact_json(config, fname)
                self._send_json(200 if res.get("ok") else 404, res)
                return

            self._send_json(404, {"ok": False, "error": "not found"})

        def do_POST(self) -> None:
            if not self._check_host_header(listen_host=config.listen_host):
                return
            if not self._check_api_origin(listen_host=config.listen_host):
                return
            path = urllib.parse.urlsplit(self.path).path
            if not self._check_mutation_content_type(allow_binary=(path in _BINARY_UPLOAD_PATHS)):
                return
            if path != "/api/pc-presence":
                if self._require_owner_actor() is None:
                    return
            elif has_gateway_auth_headers(self.headers):
                if self._require_owner_actor() is None:
                    return
            elif gateway_secret is not None or self._configured_service_tokens():
                if not self._has_service_token():
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return
            elif not self._is_loopback_client():
                self._send_json(401, {"ok": False, "error": "unauthorized"})
                return
            max_post = MAX_TIMELINE_POST_BYTES if path == "/api/tracks/import-google-timeline" else MAX_CONSOLE_POST_BYTES
            raw, body_err = self._read_raw_body(max_bytes=max_post)
            if body_err is not None:
                code, msg = body_err
                self._send_json(code if code == 413 else 400, {"ok": False, "error": msg})
                return
            assert raw is not None
            fb = get_football_store(config)

            try:
                if path == "/api/upload-gpx":
                    fname = urllib.parse.unquote(self.headers.get("X-Filename") or "match.gpx")
                    title = urllib.parse.unquote(self.headers.get("X-Title") or "")
                    is_fit = fname.lower().endswith(".fit") or (len(raw) >= 12 and raw[8:12] == b".FIT")
                    if is_fit:
                        res_fit = ingest_garmin_fit_upload(
                            store, config, raw, filename=fname, title=title, force_football=True
                        )
                        self._send_json(200, {"ok": True, "match": res_fit.get("footballMatch"), "fit": res_fit})
                    else:
                        rhr_p, hrmax_p = resolve_personal_hrr_baseline(
                            store, config.device_id, default_hr_max=getattr(config, "user_hr_max", 190)
                        )
                        rec = analyze_gpx_bytes(
                            raw,
                            filename=fname,
                            title=title,
                            tz=config.tzinfo,
                            hr_rest=rhr_p,
                            hr_max=hrmax_p,
                            raw_store=store,
                            device_id=config.device_id,
                        )
                        try:
                            rel_sp = archive_raw_track_file(
                                config.data_dir, raw, start_ts_ms=int(rec["start_ts_ms"]), ext=".gpx"
                            )
                            rec_geo = dict(rec.get("geo") or {})
                            rec_geo["source_path"] = rel_sp
                            rec["geo"] = rec_geo
                        except OSError as exc:
                            logger.debug("GPX archive skipped for %s: %s", fname, exc)
                        saved = fb.upsert_match(
                            rec,
                            raw_bytes=raw,
                            filename=fname,
                            raw_store=store,
                            device_id=config.device_id,
                        )
                        self._send_json(200, {"ok": True, "match": saved})
                    return

                if path in ("/api/mobile/sports/upload-track", "/api/mobile/football/upload-track"):
                    if not self._check_mobile_auth():
                        self._send_json(401, {"ok": False, "error": "unauthorized"})
                        return
                    ctype = (self.headers.get("Content-Type") or "").lower()
                    if "application/json" in ctype or raw[:1] == b"{":
                        jbody = json.loads(raw.decode("utf-8"))
                        fname = str(jbody.get("filename") or "track.fit").strip()
                        title = str(jbody.get("title") or "").strip()
                        force_fb = bool(jbody.get("forceFootball", False))
                        file_bytes = base64.b64decode(str(jbody.get("dataB64") or ""))
                    else:
                        fname = urllib.parse.unquote(self.headers.get("X-Filename") or "track.fit")
                        title = urllib.parse.unquote(self.headers.get("X-Title") or "")
                        force_fb = (self.headers.get("X-Force-Football") or "").strip().lower() in ("1", "true", "yes")
                        file_bytes = raw
                    if not file_bytes:
                        self._send_json(400, {"ok": False, "error": "empty track payload"})
                        return
                    is_fit = fname.lower().endswith(".fit") or (len(file_bytes) >= 12 and file_bytes[8:12] == b".FIT")
                    if is_fit:
                        res_fit = ingest_garmin_fit_upload(
                            store, config, file_bytes, filename=fname, title=title, force_football=force_fb
                        )
                        self._send_json(200, res_fit)
                    else:
                        rhr_p, hrmax_p = resolve_personal_hrr_baseline(
                            store, config.device_id, default_hr_max=getattr(config, "user_hr_max", 190)
                        )
                        rec = analyze_gpx_bytes(
                            file_bytes,
                            filename=fname,
                            title=title,
                            tz=config.tzinfo,
                            hr_rest=rhr_p,
                            hr_max=hrmax_p,
                            raw_store=store,
                            device_id=config.device_id,
                        )
                        try:
                            rel_sp = archive_raw_track_file(
                                config.data_dir, file_bytes, start_ts_ms=int(rec["start_ts_ms"]), ext=".gpx"
                            )
                            rec_geo = dict(rec.get("geo") or {})
                            rec_geo["source_path"] = rel_sp
                            rec["geo"] = rec_geo
                        except OSError as exc:
                            logger.debug("Mobile GPX archive skipped for %s: %s", fname, exc)
                        saved = fb.upsert_match(
                            rec,
                            raw_bytes=file_bytes,
                            filename=fname,
                            raw_store=store,
                            device_id=config.device_id,
                        )
                        self._send_json(200, {"ok": True, "match": saved})
                    return

                if path == "/api/tracks/mines/import":
                    if not self._check_mobile_auth():
                        self._send_json(401, {"ok": False, "error": "unauthorized"})
                        return
                    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                    hdr_fn = urllib.parse.unquote(self.headers.get("X-Filename") or "").strip()
                    fname = (qs.get("filename") or [hdr_fn or "sites.kml"])[0]
                    st = (qs.get("status") or ["prospect"])[0].strip() or "prospect"
                    rad = float((qs.get("radiusM") or ["3500"])[0] or "3500")
                    res = import_mine_sites_bytes(
                        resolve_vault_dir(config.archive_dir),
                        fname,
                        raw,
                        status=st,
                        cross_match_radius_m=max(200.0, min(25000.0, rad)),
                    )
                    self._send_json(200 if res.get("ok") else 400, res)
                    return

                if path == "/api/tracks/import-google-timeline":
                    if not self._check_mobile_auth():
                        self._send_json(401, {"ok": False, "error": "unauthorized"})
                        return
                    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                    hdr_fn = urllib.parse.unquote(self.headers.get("X-Filename") or "").strip()
                    fname = (qs.get("filename") or [hdr_fn or "Timeline.json"])[0]
                    rad = float((qs.get("radiusM") or ["3500"])[0] or "3500")
                    res = import_google_timeline_bytes(
                        resolve_vault_dir(config.archive_dir),
                        fname,
                        raw,
                        cross_match_radius_m=max(200.0, min(25000.0, rad)),
                    )
                    self._send_json(200 if res.get("ok") else 400, res)
                    return

                body = json.loads(raw.decode("utf-8"))

                if path == "/api/pc-presence":
                    saved_pc = save_pc_presence(config.data_dir, body)
                    self._send_json(200, {"ok": True, "pcPresence": saved_pc})
                    return

                if path == "/api/quick-match":
                    rhr_p, hrmax_p = resolve_personal_hrr_baseline(
                        store, config.device_id, default_hr_max=getattr(config, "user_hr_max", 190)
                    )
                    rec = build_quick_match_from_band_hr(
                        store,
                        device_id=config.device_id,
                        tz=config.tzinfo,
                        date_str=str(body.get("date") or ""),
                        start_hhmm=str(body.get("start") or "14:00"),
                        duration_min=int(body.get("durationMin") or 90),
                        title=str(body.get("title") or ""),
                        rpe=int(body.get("rpe") or 7),
                        hr_rest=rhr_p,
                        hr_max=hrmax_p,
                    )
                    saved = fb.upsert_match(rec)
                    self._send_json(200, {"ok": True, "match": saved})
                    return

                if path == "/api/demo-gpx":
                    demo_bytes = generate_demo_gpx_bytes(tz=config.tzinfo)
                    rec = analyze_gpx_bytes(
                        demo_bytes,
                        filename="demo_pitch.gpx",
                        title="演示球赛 · 卫星校准测试",
                        tz=config.tzinfo,
                    )
                    try:
                        rel_sp = archive_raw_track_file(
                            config.data_dir, demo_bytes, start_ts_ms=int(rec["start_ts_ms"]), ext=".gpx"
                        )
                        rec_geo = dict(rec.get("geo") or {})
                        rec_geo["source_path"] = rel_sp
                        rec["geo"] = rec_geo
                    except OSError as exc:
                        logger.debug("Demo GPX archive skipped: %s", exc)
                    saved = fb.upsert_match(
                        rec,
                        raw_bytes=demo_bytes,
                        filename="demo_pitch.gpx",
                        raw_store=store,
                        device_id=config.device_id,
                    )
                    self._send_json(200, {"ok": True, "match": saved})
                    return

                if path == "/api/calibrate-pitch":
                    updated = fb.calibrate_match_pitch(
                        int(body["id"]),
                        offset_east_m=float(body.get("offset_east_m") or 0.0),
                        offset_north_m=float(body.get("offset_north_m") or 0.0),
                        pitch_dx_m=float(body.get("pitch_dx_m") or 0.0),
                        pitch_dy_m=float(body.get("pitch_dy_m") or 0.0),
                        pitch_len_m=float(body.get("pitch_len_m") or 62.0),
                        pitch_wid_m=float(body.get("pitch_wid_m") or 42.0),
                        pitch_rot_deg=float(body.get("pitch_rot_deg") or 0.0),
                        tile_source=str(body.get("tile_source") or "gaode"),
                        pitch_name=str(body.get("pitch_name") or ""),
                        save_preset=bool(body.get("save_preset", True)),
                        raw_store=store,
                        device_id=config.device_id,
                    )
                    self._send_json(200, {"ok": True, "match": updated})
                    return

                if path == "/api/delete-match":
                    ok = fb.delete_match(int(body["id"]))
                    self._send_json(200, {"ok": ok})
                    return

                if path == "/api/delete-test":
                    ok = fb.delete_sprint_test(int(body["id"]))
                    self._send_json(200, {"ok": ok})
                    return

                if path.startswith("/api/mobile/") or path.startswith("/api/agent/"):
                    if not self._check_mobile_auth():
                        self._send_json(401, {"ok": False, "error": "unauthorized"})
                        return

                if path == "/api/mobile/band/raw-bin":
                    files = body.get("files") if isinstance(body.get("files"), list) else [body]
                    self._send_json(200, ingest_mobile_raw_bins(store, config, files))
                    return

                if path == "/api/mobile/band/rpk":
                    res = proxy_mobile_rpk_command(
                        store,
                        config,
                        package_id=str(body.get("packageId") or ""),
                        payload=body.get("payload") if body.get("payload") is not None else {},
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/mobile/band/heartbeat":
                    self._send_json(200, record_mobile_heartbeat_and_poll_outbox(store, config, body))
                    return

                if path == "/api/mobile/band/cmd-result":
                    self._send_json(200, record_mobile_command_result(config, body))
                    return

                if path == "/api/mobile/timeline/events":
                    evs = body.get("events") if isinstance(body.get("events"), list) else [body]
                    self._send_json(200, append_mobile_timeline_events(config, evs))
                    return

                if path == "/api/mobile/spo2/mode":
                    if not isinstance(body, dict):
                        self._send_json(400, {"ok": False, "error": "JSON object required"})
                        return
                    from .smart_spo2 import set_spo2_manual_mode

                    mode_s = str(body.get("mode") or "").strip()
                    raw_hours = body.get("hours")
                    if isinstance(raw_hours, bool):
                        self._send_json(400, {"ok": False, "error": "invalid hours"})
                        return
                    try:
                        dur_h = float(raw_hours if raw_hours is not None else 48.0)
                    except (TypeError, ValueError):
                        self._send_json(400, {"ok": False, "error": "invalid hours"})
                        return
                    if not math.isfinite(dur_h) or dur_h <= 0.0:
                        self._send_json(400, {"ok": False, "error": "hours must be a finite positive number"})
                        return
                    note_s = str(body.get("note") or "")
                    raw_clear = body.get("clearAuto", True)
                    if isinstance(raw_clear, str):
                        clear_a = raw_clear.strip().lower() not in ("0", "false", "no", "off")
                    else:
                        clear_a = bool(raw_clear)
                    res = set_spo2_manual_mode(
                        store,
                        config,
                        mode=mode_s,
                        duration_hours=dur_h,
                        note=note_s,
                        clear_auto=clear_a,
                    )
                    self._send_json(200 if res.get("ok") else 400, res)
                    return

                if path == "/api/mobile/sleep/calibrate":
                    raw_st = int(body.get("rawStartTsMs") or body.get("startTsMs") or 0)
                    if raw_st <= 0 and body.get("date"):
                        raw_st = find_sleep_start_for_date(store, config.device_id, str(body["date"]).strip())
                    if raw_st <= 0:
                        self._send_json(400, {"ok": False, "error": "rawStartTsMs or date is required"})
                        return
                    new_st = int(body["newStartTsMs"]) if body.get("newStartTsMs") else None
                    new_wk = int(body["newWakeupTsMs"]) if body.get("newWakeupTsMs") else None
                    cal_mode = str(body.get("mode") or "auto").strip() or "auto"
                    res = apply_sleep_calibration(
                        store,
                        config.device_id,
                        tz=config.tzinfo,
                        raw_start_ts_ms=raw_st,
                        new_start_ts_ms=new_st,
                        new_wakeup_ts_ms=new_wk,
                        mode=cal_mode,
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/mobile/sleep/revert":
                    cal_id = int(body.get("calibrationId") or 0)
                    if cal_id <= 0:
                        self._send_json(400, {"ok": False, "error": "calibrationId is required"})
                        return
                    self._send_json(200, store.revert_sleep_calibration(config.device_id, cal_id))
                    return

                if path == "/api/agent/evaluate":
                    res = run_proactive_health_cycle(
                        store,
                        config,
                        as_of_date=str(body.get("date") or "").strip() or None,
                        dry_run=bool(body.get("dryRun", True)),
                        write_memory=bool(body.get("writeMemory", False)),
                        force=bool(body.get("force", False)),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/agent/sync-memory":
                    target = str(body.get("target") or "all").strip().lower()
                    since = str(body.get("since") or "").strip() or None
                    dry_run = bool(body.get("dryRun", False))
                    force = bool(body.get("force", False))
                    out: dict[str, Any] = {"ok": True, "target": target, "dryRun": dry_run}
                    if target in ("mrmem", "all"):
                        out["mrmem"] = asdict(
                            sync_days_to_mrmem(store, config, since=since, force=force, dry_run=dry_run)
                        )
                    if target in ("statebar", "all"):
                        out["statebar"] = asdict(
                            sync_days_to_statebar(store, config, since=since, force=force, dry_run=dry_run)
                        )
                    self._send_json(200, out)
                    return

                if path == "/api/memory/proposals/generate":
                    if not self._check_mobile_auth():
                        self._send_json(401, {"ok": False, "error": "unauthorized"})
                        return
                    res = generate_action_record_proposal(
                        store,
                        config,
                        day_date=str(body.get("date") or "").strip() or None,
                        actor=str(body.get("actor") or "algorithm").strip() or "algorithm",
                        force_new=bool(body.get("forceNew", False)),
                    )
                    self._send_json(200, res)
                    return

                if path in (
                    "/api/memory/proposals/edit",
                    "/api/memory/proposals/approve",
                    "/api/memory/proposals/reject",
                    "/api/memory/proposals/rollback",
                    "/api/memory/proposals/amend",
                ):
                    ok_auth, auth_err = self._check_memory_approver_auth()
                    if not ok_auth:
                        self._send_json(401, {"ok": False, "error": auth_err})
                        return
                    pid = str(body.get("proposalId") or "").strip()
                    actor = str(body.get("actor") or self.headers.get("X-Approver-Actor") or "owner").strip()
                    if path == "/api/memory/proposals/edit":
                        res = edit_action_proposal(
                            store,
                            pid,
                            edits=body.get("edits") if isinstance(body.get("edits"), dict) else {},
                            actor=actor,
                            reason=str(body.get("reason") or ""),
                        )
                    elif path == "/api/memory/proposals/approve":
                        res = approve_and_commit_proposal(
                            store,
                            config,
                            pid,
                            actor=actor,
                            note=str(body.get("note") or ""),
                            commit_to_mrmem=bool(body.get("commit", True)),
                        )
                    elif path == "/api/memory/proposals/reject":
                        res = reject_action_proposal(
                            store,
                            pid,
                            actor=actor,
                            reason=str(body.get("reason") or ""),
                        )
                    elif path == "/api/memory/proposals/rollback":
                        res = rollback_action_proposal(
                            store,
                            config,
                            pid,
                            actor=actor,
                            reason=str(body.get("reason") or ""),
                        )
                    else:
                        res = amend_action_proposal(
                            store,
                            config,
                            pid,
                            edits=body.get("edits") if isinstance(body.get("edits"), dict) else {},
                            actor=actor,
                            reason=str(body.get("reason") or ""),
                            auto_approve=bool(body.get("autoApprove", False)),
                            auto_commit=bool(body.get("autoCommit", False)),
                        )
                    self._send_json(200 if res.get("ok") else 400, res)
                    return

                if path == "/api/tracks/snap-osrm":
                    if not self._check_mobile_auth():
                        self._send_json(401, {"ok": False, "error": "unauthorized"})
                        return
                    body = json.loads(raw.decode("utf-8"))
                    tid = str(body.get("trackId") or "").strip()
                    res = snap_vault_track_osrm(resolve_vault_dir(config.archive_dir), tid)
                    self._send_json(200 if res.get("ok") else 400, res)
                    return

                if path == "/api/tracks/clusters/calibrate":
                    if not self._check_mobile_auth():
                        self._send_json(401, {"ok": False, "error": "unauthorized"})
                        return
                    body = json.loads(raw.decode("utf-8")) if raw else {}
                    res = batch_calibrate_clusters(
                        resolve_vault_dir(config.archive_dir),
                        cluster_ids=body.get("clusterIds"),
                        min_visits=int(body.get("minVisits") or 3),
                        region=str(body.get("region") or ""),
                        provider=str(body.get("provider") or "auto"),
                        max_items=max(1, min(60, int(body.get("maxItems") or 20))),
                        force=bool(body.get("force", False)),
                    )
                    self._send_json(200 if res.get("ok") else 400, res)
                    return

                if path == "/api/tracks/clusters/label":
                    if not self._check_mobile_auth():
                        self._send_json(401, {"ok": False, "error": "unauthorized"})
                        return
                    body = json.loads(raw.decode("utf-8"))
                    res = update_cluster_label(
                        resolve_vault_dir(config.archive_dir),
                        cluster_id=int(body.get("clusterId") or 0),
                        custom_label=str(body.get("customLabel") or ""),
                        site_category=str(body.get("siteCategory") or ""),
                        notes=str(body.get("notes") or ""),
                        promote_to_mine_site=bool(body.get("promoteToMineSite", False)),
                        mineral_type=str(body.get("mineralType") or ""),
                    )
                    self._send_json(200 if res.get("ok") else 400, res)
                    return

                if path == "/api/tracks/mines/upsert":
                    if not self._check_mobile_auth():
                        self._send_json(401, {"ok": False, "error": "unauthorized"})
                        return
                    rad = float(body.get("radiusM") or 3500.0)
                    res = upsert_mine_site(
                        resolve_vault_dir(config.archive_dir),
                        name=str(body.get("name") or ""),
                        lat=float(body.get("lat")),
                        lon=float(body.get("lon")),
                        mineral_type=str(body.get("mineralType") or ""),
                        license_no=str(body.get("licenseNo") or ""),
                        grade_notes=str(body.get("gradeNotes") or ""),
                        status=str(body.get("status") or "prospect"),
                        site_id=body.get("siteId"),
                        cross_match_radius_m=max(200.0, min(25000.0, rad)),
                    )
                    self._send_json(200 if res.get("ok") else 400, res)
                    return

                if path == "/api/tracks/mines/delete":
                    if not self._check_mobile_auth():
                        self._send_json(401, {"ok": False, "error": "unauthorized"})
                        return
                    res = delete_mine_site(
                        resolve_vault_dir(config.archive_dir),
                        str(body.get("siteId") or ""),
                    )
                    self._send_json(200 if res.get("ok") else 400, res)
                    return

                if path == "/api/tracks/mines/rematch":
                    if not self._check_mobile_auth():
                        self._send_json(401, {"ok": False, "error": "unauthorized"})
                        return
                    rad = float(body.get("radiusM") or 3500.0)
                    res = cross_match_mine_sites(
                        resolve_vault_dir(config.archive_dir),
                        radius_m=max(200.0, min(25000.0, rad)),
                    )
                    self._send_json(200, res)
                    return

                self._send_json(404, {"ok": False, "error": "not found"})
            except Exception as exc:
                logger.warning("web-console POST %s failed: %s", path, exc)
                self._send_json(400, {"ok": False, "error": str(exc)})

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


def run_web_console(config: Config, store: HealthRawStore, *, host: str = "127.0.0.1", port: int = 8788) -> None:
    gateway_secret = load_gateway_secret(
        inline_secret=config.health_gateway_secret,
        secret_file=config.health_gateway_secret_file,
    )
    has_auth = bool(
        gateway_secret is not None
        or config.ingest_token
        or os.environ.get("MIBAND_MOBILE_TOKEN", "").strip()
        or os.environ.get("MIBAND_PRESENCE_TOKEN", "").strip()
        or os.environ.get("MIBAND_INGEST_TOKEN", "").strip()
    )
    allow_insecure = os.environ.get("MIBAND_ALLOW_INSECURE_BIND", "").strip().lower() in {"1", "true", "yes"}
    if not is_loopback_host(host) and not has_auth and not allow_insecure:
        raise RuntimeError(
            "Refusing to bind web-console outside loopback without HEALTH_GATEWAY_SECRET or API token "
            "(fail-closed; set MIBAND_ALLOW_INSECURE_BIND=1 to explicitly opt in)"
        )
    (config.data_dir / "football_inbox").mkdir(parents=True, exist_ok=True)
    serve_http_forever(
        host,
        port,
        make_console_handler(config, store),
        banner=f"Mi Band 11 Unified Readiness, Mobile Bridge & Agent Console listening on http://{host}:{port}/",
    )
