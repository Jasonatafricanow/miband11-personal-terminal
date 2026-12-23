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
    build_day_activity_timeline,
    export_health_connect_delta,
    ingest_garmin_fit_upload,
    ingest_mobile_raw_bins,
    ingest_mobile_timeline_events,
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

_ENRICH_ERRORS = (OSError, sqlite3.Error, json.JSONDecodeError, ValueError, KeyError, TypeError)
_SPO2_STATUS_ERRORS = (*_ENRICH_ERRORS, RuntimeError)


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


def _render_auth_error_html(status: int, message: str) -> bytes:
    safe_msg = html_lib.escape(message)
    return (
        "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>健康检视台 · 访问受限</title>"
        "<style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;"
        "background:#F8F7F3;color:#1D1D1C;"
        "font-family:-apple-system,BlinkMacSystemFont,'PingFang SC','Microsoft YaHei',sans-serif;padding:20px}"
        ".card{max-width:420px;background:#FFF;border:1px solid #E2DED3;border-radius:12px;padding:24px}"
        "h1{margin:0 0 8px;font-size:18px}p{margin:0;font-size:14px;color:#4A4A47;line-height:1.6}</style>"
        f"</head><body><main class='card'><h1>访问受限 ({status})</h1><p>{safe_msg}</p></main></body></html>"
    ).encode()


def _make_owner_actor(reg: HouseholdRegistry, *, source: str) -> HealthActor:
    pm = reg.get(reg.primary)
    return HealthActor(
        member_id=reg.primary,
        name=pm.name if pm else "本人",
        role=pm.role if pm else "guardian",
        mode=pm.mode if pm else "performance",
        managed_members=pm.managed_members if pm else (),
        allowed_members=tuple(m.member_id for m in reg.members),
        is_admin=True,
        source=source,
        family_vault_id=pm.family_vault_id if pm else None,
        is_service=True,
    )


def _extract_ewma_readiness(det: dict[str, Any]) -> dict[str, Any]:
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


def _enrich_dashboard_readiness(dash: dict[str, Any], store: HealthRawStore, config: Config, *, label: str) -> None:
    try:
        det = detect_physiological_anomalies(store, config, football_dash_override=dash)
        dash["ewmaReadiness"] = _extract_ewma_readiness(det)
        dash["illnessRecovery"] = det.get("illnessRecovery")
        dash["circadianRisk"] = det.get("circadianRisk")
        dash["hrMotionResiduals"] = det.get("hrMotionResiduals")
    except (sqlite3.Error, OSError, ValueError, KeyError, TypeError) as exc:
        logger.debug("Skipping illness/circadian enrichment on %s: %s", label, exc)


def _load_spo2_summary_safe(config: Config, *, label: str) -> dict[str, Any] | None:
    try:
        from .smart_spo2 import get_spo2_scheduler_readonly_summary

        return get_spo2_scheduler_readonly_summary(config)
    except _ENRICH_ERRORS as exc:
        logger.debug("Skipping spo2Scheduler on %s: %s", label, exc)
        return None


def _qs_first(qs: dict[str, list[str]], key: str, default: str = "") -> str:
    return (qs.get(key) or [default])[0].strip()


def _parse_int_opt(raw: str) -> int | None:
    return int(raw) if raw.isdigit() else None


def _is_fit_payload(filename: str, data: bytes) -> bool:
    return filename.lower().endswith(".fit") or (len(data) >= 12 and data[8:12] == b".FIT")


def _build_family_member_alert(
    member: Any,
    reg: HouseholdRegistry,
    store: HealthRawStore,
    config: Config,
    day_str: str | None,
) -> dict[str, Any] | None:
    if member.member_id == reg.primary:
        try:
            det = detect_physiological_anomalies(store, config, as_of_date=day_str)
            illness = det.get("illnessRecovery") or {}
            circ = det.get("circadianRisk") or {}
            brage = det.get("hrMotionResiduals") or {}
            sleep_eps = [
                ep
                for ep in (brage.get("elevatedEpisodes") or [])
                if ep.get("context") == "sleep" or ep.get("label") == "SLEEP_HR_ELEV"
            ]
            return {
                "memberId": member.member_id,
                "name": member.name,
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
        except _ENRICH_ERRORS as exc:
            return {"memberId": member.member_id, "name": member.name, "error": str(exc)}
    if not member.family_vault_id:
        return None
    ov = build_family_member_overview(config.data_dir, member_id=member.family_vault_id, days=14)
    if not ov.get("ok"):
        return None
    canon = next((p for p in (ov.get("phaseSummaries") or []) if p.get("isCanonical")), None)
    canon_rhr = (canon or {}).get("vitals", {}).get("avgRhr")
    if canon_rhr is None:
        canon_rhr = (ov.get("canonicalVitals") or {}).get("avgRhr")
    rec30 = ov.get("recent30d") or {}
    latest_rhr = rec30.get("avgRhr")
    alerts: list[str] = []
    if canon_rhr is not None and latest_rhr is not None and float(latest_rhr) - float(canon_rhr) >= 8.0:
        alerts.append(f"近30日静息心率均值 {latest_rhr} bpm 较基线 {canon_rhr} 偏高")
    return {
        "memberId": member.member_id,
        "name": member.name,
        "source": "apple_health_archive",
        "exportDate": (ov.get("member") or {}).get("exportDate"),
        "latestDate": rec30.get("asOfDate"),
        "latestRhr": latest_rhr,
        "canonicalRhr": canon_rhr,
        "anomalies": alerts,
    }


def _parse_spo2_mode_body(body: Any) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(body, dict):
        return None, "JSON object required"
    raw_hours = body.get("hours")
    if isinstance(raw_hours, bool):
        return None, "invalid hours"
    try:
        dur_h = float(raw_hours if raw_hours is not None else 48.0)
    except (TypeError, ValueError):
        return None, "invalid hours"
    if not math.isfinite(dur_h) or dur_h <= 0.0:
        return None, "hours must be a finite positive number"
    raw_clear = body.get("clearAuto", True)
    clear_a = (
        raw_clear.strip().lower() not in ("0", "false", "no", "off")
        if isinstance(raw_clear, str)
        else bool(raw_clear)
    )
    return {
        "mode": str(body.get("mode") or "").strip(),
        "duration_hours": dur_h,
        "note": str(body.get("note") or ""),
        "clear_auto": clear_a,
    }, None


class _ConsoleHandlerBase(JsonHttpHandlerMixin):
    server_version = "miband-web-console/2.2"
    csp_policy = WEB_CONSOLE_CSP

    config: Config
    store: HealthRawStore
    gateway_secret: str | None
    reg_cache: dict[str, Any]

    def log_message(self, fmt: str, *args: Any) -> None:
        logger.info("web-console %s " + fmt, self.address_string(), *args)

    def _get_registry(self) -> HouseholdRegistry:
        hh_path = self.config.household_config_path
        if hh_path is None:
            env_p = (os.getenv("MIBAND_HOUSEHOLD_CONFIG") or os.getenv("HOUSEHOLD_CONFIG") or "").strip()
            hh_path = Path(env_p) if env_p else None
        mtime_ns: int | None = None
        if hh_path is not None and hh_path.is_file():
            try:
                mtime_ns = hh_path.stat().st_mtime_ns
            except OSError:
                mtime_ns = None
        if self.reg_cache["reg"] is None or self.reg_cache["mtime_ns"] != mtime_ns:
            self.reg_cache["reg"] = load_household_registry(hh_path, primary_fallback=self.config.nutrition_member_id)
            self.reg_cache["mtime_ns"] = mtime_ns
        return self.reg_cache["reg"]

    def _configured_service_tokens(self) -> list[str]:
        return [
            tok.strip()
            for tok in (
                os.environ.get("MIBAND_MOBILE_TOKEN", ""),
                os.environ.get("MIBAND_PRESENCE_TOKEN", ""),
                self.config.ingest_token,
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

    def _send_auth_error(self, status: int, code: str, msg: str, *, html_error: bool) -> None:
        if html_error:
            self._send_bytes(status, _render_auth_error_html(status, msg), "text/html; charset=utf-8")
        else:
            self._send_json(status, {"ok": False, "code": code, "error": msg})

    def _resolve_actor(self, *, html_error: bool = False) -> tuple[HealthActor | None, HouseholdRegistry | None]:
        reg = self._get_registry()
        if has_gateway_auth_headers(self.headers):
            actor, err = verify_gateway_headers(self.headers, secret=self.gateway_secret, registry=reg)
            if err is not None:
                status, code, msg = err
                self._send_auth_error(status, code, msg, html_error=html_error)
                return None, None
            return actor, reg
        if self._has_service_token():
            return _make_owner_actor(reg, source="service"), reg
        if self.gateway_secret is not None:
            self._send_auth_error(401, "UNAUTHORIZED", "请通过飞牛或中枢网关认证后访问", html_error=html_error)
            return None, None
        if self._is_loopback_client():
            return _make_owner_actor(reg, source="legacy"), reg
        err_msg = "未授权访问" if html_error else "unauthorized"
        self._send_auth_error(401, "UNAUTHORIZED", err_msg, html_error=html_error)
        return None, None

    def _require_owner_actor(self, *, html_error: bool = False) -> HealthActor | None:
        actor, reg = self._resolve_actor(html_error=html_error)
        if actor is None or reg is None:
            return None
        if not actor.is_service and actor.member_id != reg.primary:
            self._send_auth_error(403, "FORBIDDEN_MEMBER", "仅本人可访问该个人数据模块", html_error=html_error)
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
        """Allow trusted loopback (local reverse gateway :8780) or valid API/Presence/Bearer token."""
        return self._is_loopback_client() or self._has_service_token()

    def _require_mobile_auth(self) -> bool:
        if not self._check_mobile_auth():
            self._send_json(401, {"ok": False, "error": "unauthorized"})
            return False
        return True

    def _require_owner_and_mobile(self) -> bool:
        return self._require_owner_actor() is not None and self._require_mobile_auth()

    def _check_memory_approver_auth(self) -> tuple[bool, str]:
        """Strict owner-certification auth for editing, approving, rolling back, or amending MR-Mem records."""
        expected = (
            self.config.mrmem_approver_token or os.environ.get("MIBAND_MEMORY_APPROVER_TOKEN") or ""
        ).strip()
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

    def _send_ok_or(self, res: dict[str, Any], *, fail_status: int = 400) -> None:
        self._send_json(200 if res.get("ok") else fail_status, res)

    def _build_owner_physio_bundle(self, *, date_str: str = "") -> dict[str, Any]:
        dash = build_football_dashboard_data(self.store, self.config)
        _enrich_dashboard_readiness(dash, self.store, self.config, label="owner physio")
        bstate = self.store.classify_band_activity_state(self.config.device_id)
        spo2_snap = _load_spo2_summary_safe(self.config, label="owner physio")
        timeline_day: dict[str, Any] | None = None
        try:
            timeline_day = build_day_activity_timeline(self.store, self.config, date_str=date_str)
        except _ENRICH_ERRORS as exc:
            logger.debug("Skipping timelineDay on owner physio: %s", exc)
        return {
            "ok": True,
            "kind": "live_wearable",
            "data": dash,
            "deskStatus": {"bandState": bstate, "spo2Scheduler": spo2_snap},
            "timelineDay": timeline_day,
        }

    def _ingest_gpx_match(
        self,
        fb: Any,
        raw_bytes: bytes,
        *,
        filename: str,
        title: str,
        use_hr_baseline: bool = True,
        log_tag: str = "GPX",
    ) -> dict[str, Any]:
        analyze_kwargs: dict[str, Any] = {"filename": filename, "title": title, "tz": self.config.tzinfo}
        if use_hr_baseline:
            rhr_p, hrmax_p = resolve_personal_hrr_baseline(
                self.store, self.config.device_id, default_hr_max=getattr(self.config, "user_hr_max", 190)
            )
            analyze_kwargs.update(
                hr_rest=rhr_p, hr_max=hrmax_p, raw_store=self.store, device_id=self.config.device_id
            )
        rec = analyze_gpx_bytes(raw_bytes, **analyze_kwargs)
        try:
            rel_sp = archive_raw_track_file(
                self.config.data_dir, raw_bytes, start_ts_ms=int(rec["start_ts_ms"]), ext=".gpx"
            )
            rec_geo = dict(rec.get("geo") or {})
            rec_geo["source_path"] = rel_sp
            rec["geo"] = rec_geo
        except OSError as exc:
            logger.debug("%s archive skipped for %s: %s", log_tag, filename, exc)
        return fb.upsert_match(
            rec,
            raw_bytes=raw_bytes,
            filename=filename,
            raw_store=self.store,
            device_id=self.config.device_id,
        )

    def _resolve_member_view(
        self, qs: dict[str, list[str]], *, forbidden_msg: str
    ) -> tuple[HealthActor, HouseholdRegistry, Any] | None:
        actor, reg = self._resolve_actor()
        if actor is None or reg is None:
            return None
        req_as = _qs_first(qs, "as", actor.member_id) or actor.member_id
        if not actor.can_access(req_as):
            self._send_json(403, {"ok": False, "code": "FORBIDDEN_MEMBER", "error": forbidden_msg})
            return None
        target_member = reg.get(req_as)
        if target_member is None:
            self._send_json(404, {"ok": False, "code": "MEMBER_NOT_FOUND", "error": "未找到该家庭成员"})
            return None
        return actor, reg, target_member

    # ---- GET route groups ----

    def _get_page_route(self, path: str, qs: dict[str, list[str]]) -> bool:
        if path in ("/", "/football", "/console", "/index.html"):
            if self.gateway_secret is not None or has_gateway_auth_headers(self.headers):
                actor, _reg = self._resolve_actor(html_error=True)
                if actor is None:
                    return True
            self._send_bytes(200, load_console_html().encode("utf-8"), "text/html; charset=utf-8")
            return True
        if path in ("/family", "/family-health"):
            self._send_redirect("/")
            return True
        if path in ("/tracks", "/map", "/tracks-map"):
            if self._require_owner_actor(html_error=True) is None:
                return True
            if _qs_first(qs, "legacy") == "1":
                self._send_bytes(200, load_tracks_map_html().encode("utf-8"), "text/html; charset=utf-8")
            else:
                self._send_redirect("/#sports-tracks")
            return True
        return False

    def _get_api_me(self, qs: dict[str, list[str]]) -> None:
        resolved = self._resolve_member_view(qs, forbidden_msg="无权切换至该成员视角")
        if resolved is None:
            return
        actor, reg, target_member = resolved
        allowed_views: list[dict[str, Any]] = []
        for mid in (actor.member_id, *actor.managed_members):
            mm = reg.get(mid)
            if mm is None or (mm.member_id != actor.member_id and mm.role != "child"):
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
                    target_member, data_dir=self.config.data_dir, primary_id=reg.primary
                ),
                "routes": {"nutritionBase": "/nutrition", "physioBase": ""},
            },
        )

    def _get_member_physio(self, qs: dict[str, list[str]]) -> None:
        resolved = self._resolve_member_view(qs, forbidden_msg="无权访问该成员的生理数据")
        if resolved is None:
            return
        _actor, reg, target_member = resolved
        days_raw = _qs_first(qs, "days", "45")
        days = max(7, min(365, int(days_raw))) if days_raw.isdigit() else 45
        if target_member.member_id == reg.primary:
            bundle = self._build_owner_physio_bundle(date_str=_qs_first(qs, "date"))
            bundle["memberId"] = target_member.member_id
            bundle["name"] = target_member.name
            self._send_json(200, bundle)
            return
        if target_member.family_vault_id:
            ov = build_family_member_overview(
                self.config.data_dir, member_id=target_member.family_vault_id, days=days
            )
            sanitized = {k: v for k, v in ov.items() if k not in ("members", "isolatedDir")}
            self._send_ok_or(
                {
                    "ok": bool(ov.get("ok")),
                    "memberId": target_member.member_id,
                    "name": target_member.name,
                    "kind": "apple_health_archive",
                    "archive": sanitized,
                },
                fail_status=404,
            )
            return
        kind = "child_profile" if target_member.role == "child" else "minimal_profile"
        note = (
            "儿童档案生理信息由饮食摄入、补剂、体温与用药/症状记录统一承接。"
            if target_member.role == "child"
            else "当前尚未绑定实时可穿戴设备数据源。"
        )
        self._send_json(
            200,
            {
                "ok": True,
                "memberId": target_member.member_id,
                "name": target_member.name,
                "kind": kind,
                "note": note,
            },
        )

    def _get_agent_and_family_route(self, path: str, qs: dict[str, list[str]]) -> bool:
        if path == "/api/agent/interpretation-guide":
            actor, _reg = self._require_service_actor()
            if actor is None or not self._require_mobile_auth():
                return True
            md = load_health_interpretation_guide()
            if _qs_first(qs, "format").lower() in ("md", "markdown", "text"):
                self._send_bytes(200, md.encode("utf-8"), "text/markdown; charset=utf-8")
            else:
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
            return True
        if path == "/api/agent/family-anomalies":
            actor, reg = self._require_service_actor()
            if actor is None or reg is None or not self._require_mobile_auth():
                return True
            day_str = _qs_first(qs, "date") or None
            member_alerts = [
                al
                for m in reg.members
                if (al := _build_family_member_alert(m, reg, self.store, self.config, day_str)) is not None
            ]
            self._send_json(
                200,
                {
                    "ok": True,
                    "interpretationGuideSkill": "health-data-interpretation",
                    "interpretationGuideUrl": "/api/agent/interpretation-guide",
                    "members": member_alerts,
                },
            )
            return True
        if path == "/api/family/members":
            actor, _reg = self._resolve_actor()
            if actor is None or not self._require_mobile_auth():
                return True
            all_members = list_family_members(self.config.data_dir)
            if not actor.is_service:
                all_members = [
                    {k: v for k, v in m.items() if k != "isolatedDir"}
                    for m in all_members
                    if actor.family_vault_id and m.get("memberId") == actor.family_vault_id
                ]
            self._send_json(200, {"ok": True, "members": all_members})
            return True
        if path == "/api/family/overview":
            self._get_family_overview(qs)
            return True
        return False

    def _get_family_overview(self, qs: dict[str, list[str]]) -> None:
        actor, _reg = self._resolve_actor()
        if actor is None or not self._require_mobile_auth():
            return
        member_id = _qs_first(qs, "member")
        if not actor.is_service:
            if not actor.family_vault_id or (member_id and member_id != actor.family_vault_id):
                self._send_json(403, {"ok": False, "code": "FORBIDDEN_MEMBER", "error": "无权访问其他成员档案"})
                return
            member_id = actor.family_vault_id
        days = _parse_int_opt(_qs_first(qs, "days", "45")) or 45
        res = build_family_member_overview(self.config.data_dir, member_id=member_id, days=days)
        if not actor.is_service:
            res = {k: v for k, v in res.items() if k not in ("members", "isolatedDir")}
        self._send_ok_or(res, fail_status=404)

    def _get_owner_api_route(self, path: str, qs: dict[str, list[str]]) -> bool:
        if path == "/api/tracks/overview":
            if self._require_owner_and_mobile():
                vault_dir = resolve_vault_dir(self.config.archive_dir)
                self._send_json(
                    200,
                    build_tracks_overview(
                        vault_dir,
                        region=_qs_first(qs, "region"),
                        year=_parse_int_opt(_qs_first(qs, "year")),
                        category=_qs_first(qs, "category"),
                    ),
                )
            return True
        if path == "/api/data":
            if self._require_owner_actor() is not None:
                dash = build_football_dashboard_data(self.store, self.config)
                _enrich_dashboard_readiness(dash, self.store, self.config, label="/api/data")
                self._send_json(200, dash)
            return True
        if path == "/api/desk-status":
            if self._require_owner_actor() is not None:
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "bandState": self.store.classify_band_activity_state(self.config.device_id),
                        "pcPresence": load_pc_presence(self.config.data_dir),
                        "coachState": DeskCoach(self.config.data_dir).snapshot(),
                        "spo2Scheduler": _load_spo2_summary_safe(self.config, label="/api/desk-status"),
                    },
                )
            return True
        if path == "/api/agent/status":
            if self._require_owner_and_mobile():
                det = detect_physiological_anomalies(self.store, self.config, as_of_date=_qs_first(qs, "date") or None)
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "detection": det,
                        "mrmem": MrMemClient.from_config(self.config, timeout=3.0).health(),
                        "statebar": StatebarClient.from_config(self.config, timeout=3.0).health(),
                        "recentInterventions": load_intervention_ledger(self.config.data_dir, limit=10),
                    },
                )
            return True
        return self._get_memory_proposals_route(path, qs)

    def _get_memory_proposals_route(self, path: str, qs: dict[str, list[str]]) -> bool:
        if path == "/api/memory/proposals":
            if self._require_owner_and_mobile():
                lim = int(_qs_first(qs, "limit", "30") or "30")
                self._send_json(
                    200,
                    list_action_proposals(
                        self.store,
                        status=_qs_first(qs, "status") or None,
                        day_date=_qs_first(qs, "date") or None,
                        limit=lim,
                    ),
                )
            return True
        if path.startswith("/api/memory/proposals/"):
            if self._require_owner_and_mobile():
                pid = urllib.parse.unquote(path[len("/api/memory/proposals/") :]).strip()
                self._send_ok_or(get_action_proposal(self.store, pid), fail_status=404)
            return True
        return False

    def _get_sports_and_mobile_route(self, path: str, qs: dict[str, list[str]]) -> bool:
        if path == "/api/mobile/health/export":
            if self._require_owner_and_mobile():
                self._send_json(
                    200,
                    export_health_connect_delta(
                        self.store,
                        self.config,
                        since_ms=int(_qs_first(qs, "since_ms", "0") or "0"),
                        sleep_since_ms=_parse_int_opt(_qs_first(qs, "sleep_since_ms")),
                        hrv_since_ms=_parse_int_opt(_qs_first(qs, "hrv_since_ms")),
                        limit=int(_qs_first(qs, "limit", "1440") or "1440"),
                        include_diet=_qs_first(qs, "include_diet", "1") not in ("0", "false", "False"),
                    ),
                )
            return True
        if path in ("/api/sports/pro-profile", "/api/mobile/sports/pro-profile"):
            self._get_sports_pro_profile(path, qs)
            return True
        if path in ("/api/sports/workout-track", "/api/mobile/sports/workout-track"):
            self._get_sports_workout_track(path, qs)
            return True
        if path == "/api/mobile/timeline/day":
            if self._require_owner_and_mobile():
                tl = build_day_activity_timeline(self.store, self.config, date_str=_qs_first(qs, "date"))
                self._send_json(200, tl)
            return True
        if path == "/api/mobile/spo2/status":
            self._get_spo2_status(qs)
            return True
        if path.startswith("/api/mobile/band/artifact/"):
            if self._require_owner_and_mobile():
                fname = urllib.parse.unquote(path[len("/api/mobile/band/artifact/") :])
                self._send_ok_or(read_mobile_artifact_json(self.config, fname), fail_status=404)
            return True
        return False

    def _get_sports_pro_profile(self, path: str, qs: dict[str, list[str]]) -> None:
        if self._require_owner_actor() is None:
            return
        if path.startswith("/api/mobile/") and not self._require_mobile_auth():
            return
        try:
            days_i = max(7, min(3650, int(_qs_first(qs, "days", "90") or "90")))
        except ValueError:
            days_i = 90
        self._send_json(
            200,
            compute_athlete_performance_profile(
                self.store,
                self.config.device_id,
                tz=self.config.tzinfo,
                hr_max_fallback=getattr(self.config, "user_hr_max", 190),
                history_days=days_i,
                as_of_date=_qs_first(qs, "date") or None,
            ),
        )

    def _get_sports_workout_track(self, path: str, qs: dict[str, list[str]]) -> None:
        if self._require_owner_actor() is None:
            return
        if path.startswith("/api/mobile/") and not self._require_mobile_auth():
            return
        st_raw = _qs_first(qs, "start_ts_ms") or _qs_first(qs, "startTsMs")
        mp_raw = _qs_first(qs, "max_points") or _qs_first(qs, "maxPoints") or "500"
        rhr_p, hrmax_p = resolve_personal_hrr_baseline(
            self.store, self.config.device_id, default_hr_max=getattr(self.config, "user_hr_max", 190)
        )
        self._send_json(
            200,
            build_workout_track_payload(
                self.store,
                device_id=self.config.device_id,
                tz=self.config.tzinfo,
                start_ts_ms=_parse_int_opt(st_raw),
                hr_rest=rhr_p,
                hr_max=hrmax_p,
                max_points=_parse_int_opt(mp_raw) or 500,
            ),
        )

    def _get_spo2_status(self, qs: dict[str, list[str]]) -> None:
        if not self._require_owner_and_mobile():
            return
        try:
            from .smart_spo2 import get_spo2_scheduler_status

            force_r = _qs_first(qs, "refresh", "0") in ("1", "true", "True")
            self._send_json(
                200,
                get_spo2_scheduler_status(
                    self.store, self.config, force_eval=force_r, min_force_gap_sec=30.0 if force_r else 0.0
                ),
            )
        except _SPO2_STATUS_ERRORS as exc:
            logger.warning("GET /api/mobile/spo2/status error: %s", exc)
            self._send_json(500, {"ok": False, "error": "internal_error"})

    def do_GET(self) -> None:
        if not self._check_host_header(listen_host=self.config.listen_host):
            return
        parsed_url = urllib.parse.urlsplit(self.path)
        path = parsed_url.path
        qs = urllib.parse.parse_qs(parsed_url.query)

        if path == "/health":
            self._send_json(
                200, {"ok": True, "service": "miband-web-console", "gatewayAuth": self.gateway_secret is not None}
            )
            return
        if path.startswith("/api/") and not self._check_api_origin(listen_host=self.config.listen_host):
            return
        if self._get_page_route(path, qs):
            return
        if path == "/api/me":
            self._get_api_me(qs)
            return
        if path == "/api/member/physio":
            self._get_member_physio(qs)
            return
        if self._get_agent_and_family_route(path, qs) or self._get_owner_api_route(path, qs):
            return
        if self._get_sports_and_mobile_route(path, qs):
            return
        self._send_json(404, {"ok": False, "error": "not found"})

    # ---- POST route groups ----

    def _authorize_post(self, path: str) -> bool:
        if path != "/api/pc-presence":
            return self._require_owner_actor() is not None
        if has_gateway_auth_headers(self.headers):
            return self._require_owner_actor() is not None
        if self.gateway_secret is not None or self._configured_service_tokens():
            if not self._has_service_token():
                self._send_json(401, {"ok": False, "error": "unauthorized"})
                return False
            return True
        if not self._is_loopback_client():
            self._send_json(401, {"ok": False, "error": "unauthorized"})
            return False
        return True

    def _post_binary_route(self, path: str, raw: bytes, fb: Any) -> bool:
        if path == "/api/upload-gpx":
            fname = urllib.parse.unquote(self.headers.get("X-Filename") or "match.gpx")
            title = urllib.parse.unquote(self.headers.get("X-Title") or "")
            if _is_fit_payload(fname, raw):
                res_fit = ingest_garmin_fit_upload(
                    self.store, self.config, raw, filename=fname, title=title, force_football=True
                )
                self._send_json(200, {"ok": True, "match": res_fit.get("footballMatch"), "fit": res_fit})
            else:
                saved = self._ingest_gpx_match(fb, raw, filename=fname, title=title, log_tag="GPX")
                self._send_json(200, {"ok": True, "match": saved})
            return True
        if path in ("/api/mobile/sports/upload-track", "/api/mobile/football/upload-track"):
            self._post_mobile_upload_track(raw, fb)
            return True
        if path in ("/api/tracks/mines/import", "/api/tracks/import-google-timeline"):
            self._post_tracks_import(path, raw)
            return True
        return False

    def _post_mobile_upload_track(self, raw: bytes, fb: Any) -> None:
        if not self._require_mobile_auth():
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
        if _is_fit_payload(fname, file_bytes):
            res_fit = ingest_garmin_fit_upload(
                self.store, self.config, file_bytes, filename=fname, title=title, force_football=force_fb
            )
            self._send_json(200, res_fit)
        else:
            saved = self._ingest_gpx_match(fb, file_bytes, filename=fname, title=title, log_tag="Mobile GPX")
            self._send_json(200, {"ok": True, "match": saved})

    def _post_tracks_import(self, path: str, raw: bytes) -> None:
        if not self._require_mobile_auth():
            return
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        hdr_fn = urllib.parse.unquote(self.headers.get("X-Filename") or "").strip()
        rad = max(200.0, min(25000.0, float(_qs_first(qs, "radiusM", "3500") or "3500")))
        vault_dir = resolve_vault_dir(self.config.archive_dir)
        if path == "/api/tracks/mines/import":
            fname = (qs.get("filename") or [hdr_fn or "sites.kml"])[0]
            st = _qs_first(qs, "status", "prospect") or "prospect"
            res = import_mine_sites_bytes(vault_dir, fname, raw, status=st, cross_match_radius_m=rad)
        else:
            fname = (qs.get("filename") or [hdr_fn or "Timeline.json"])[0]
            res = import_google_timeline_bytes(vault_dir, fname, raw, cross_match_radius_m=rad)
        self._send_ok_or(res)

    def _post_football_and_presence_route(self, path: str, body: Any, fb: Any) -> bool:
        if path == "/api/pc-presence":
            self._send_json(200, {"ok": True, "pcPresence": save_pc_presence(self.config.data_dir, body)})
            return True
        if path == "/api/quick-match":
            rhr_p, hrmax_p = resolve_personal_hrr_baseline(
                self.store, self.config.device_id, default_hr_max=getattr(self.config, "user_hr_max", 190)
            )
            rec = build_quick_match_from_band_hr(
                self.store,
                device_id=self.config.device_id,
                tz=self.config.tzinfo,
                date_str=str(body.get("date") or ""),
                start_hhmm=str(body.get("start") or "14:00"),
                duration_min=int(body.get("durationMin") or 90),
                title=str(body.get("title") or ""),
                rpe=int(body.get("rpe") or 7),
                hr_rest=rhr_p,
                hr_max=hrmax_p,
            )
            self._send_json(200, {"ok": True, "match": fb.upsert_match(rec)})
            return True
        if path == "/api/demo-gpx":
            demo_bytes = generate_demo_gpx_bytes(tz=self.config.tzinfo)
            saved = self._ingest_gpx_match(
                fb,
                demo_bytes,
                filename="demo_pitch.gpx",
                title="演示球赛 · 卫星校准测试",
                use_hr_baseline=False,
                log_tag="Demo GPX",
            )
            self._send_json(200, {"ok": True, "match": saved})
            return True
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
                raw_store=self.store,
                device_id=self.config.device_id,
            )
            self._send_json(200, {"ok": True, "match": updated})
            return True
        if path == "/api/delete-match":
            self._send_json(200, {"ok": fb.delete_match(int(body["id"]))})
            return True
        if path == "/api/delete-test":
            self._send_json(200, {"ok": fb.delete_sprint_test(int(body["id"]))})
            return True
        return False

    def _post_mobile_band_route(self, path: str, body: Any) -> bool:
        if path == "/api/mobile/band/raw-bin":
            files = body.get("files") if isinstance(body.get("files"), list) else [body]
            self._send_json(200, ingest_mobile_raw_bins(self.store, self.config, files))
            return True
        if path == "/api/mobile/band/rpk":
            res = proxy_mobile_rpk_command(
                self.store,
                self.config,
                package_id=str(body.get("packageId") or ""),
                payload=body.get("payload") if body.get("payload") is not None else {},
            )
            self._send_json(200, res)
            return True
        if path == "/api/mobile/band/heartbeat":
            self._send_json(200, record_mobile_heartbeat_and_poll_outbox(self.store, self.config, body))
            return True
        if path == "/api/mobile/band/cmd-result":
            self._send_json(200, record_mobile_command_result(self.config, body))
            return True
        if path == "/api/mobile/timeline/events":
            evs = body.get("events") if isinstance(body.get("events"), list) else [body]
            self._send_json(200, ingest_mobile_timeline_events(self.store, self.config, evs))
            return True
        return False

    def _post_mobile_health_and_agent_route(self, path: str, body: Any) -> bool:
        if path == "/api/mobile/spo2/mode":
            parsed, err = _parse_spo2_mode_body(body)
            if err is not None or parsed is None:
                self._send_json(400, {"ok": False, "error": err or "invalid request"})
                return True
            from .smart_spo2 import set_spo2_manual_mode

            self._send_ok_or(set_spo2_manual_mode(self.store, self.config, **parsed))
            return True
        if path == "/api/mobile/sleep/calibrate":
            raw_st = int(body.get("rawStartTsMs") or body.get("startTsMs") or 0)
            if raw_st <= 0 and body.get("date"):
                raw_st = find_sleep_start_for_date(self.store, self.config.device_id, str(body["date"]).strip())
            if raw_st <= 0:
                self._send_json(400, {"ok": False, "error": "rawStartTsMs or date is required"})
                return True
            self._send_json(
                200,
                apply_sleep_calibration(
                    self.store,
                    self.config.device_id,
                    tz=self.config.tzinfo,
                    raw_start_ts_ms=raw_st,
                    new_start_ts_ms=int(body["newStartTsMs"]) if body.get("newStartTsMs") else None,
                    new_wakeup_ts_ms=int(body["newWakeupTsMs"]) if body.get("newWakeupTsMs") else None,
                    mode=str(body.get("mode") or "auto").strip() or "auto",
                ),
            )
            return True
        if path == "/api/mobile/sleep/revert":
            cal_id = int(body.get("calibrationId") or 0)
            if cal_id <= 0:
                self._send_json(400, {"ok": False, "error": "calibrationId is required"})
                return True
            self._send_json(200, self.store.revert_sleep_calibration(self.config.device_id, cal_id))
            return True
        return self._post_agent_route(path, body)

    def _post_agent_route(self, path: str, body: Any) -> bool:
        if path == "/api/agent/evaluate":
            self._send_json(
                200,
                run_proactive_health_cycle(
                    self.store,
                    self.config,
                    as_of_date=str(body.get("date") or "").strip() or None,
                    dry_run=bool(body.get("dryRun", True)),
                    write_memory=bool(body.get("writeMemory", False)),
                    force=bool(body.get("force", False)),
                ),
            )
            return True
        if path == "/api/agent/sync-memory":
            target = str(body.get("target") or "all").strip().lower()
            since = str(body.get("since") or "").strip() or None
            dry_run = bool(body.get("dryRun", False))
            force = bool(body.get("force", False))
            out: dict[str, Any] = {"ok": True, "target": target, "dryRun": dry_run}
            if target in ("mrmem", "all"):
                out["mrmem"] = asdict(
                    sync_days_to_mrmem(self.store, self.config, since=since, force=force, dry_run=dry_run)
                )
            if target in ("statebar", "all"):
                out["statebar"] = asdict(
                    sync_days_to_statebar(self.store, self.config, since=since, force=force, dry_run=dry_run)
                )
            self._send_json(200, out)
            return True
        return False

    def _post_memory_route(self, path: str, body: Any) -> bool:
        if path == "/api/memory/proposals/generate":
            if self._require_mobile_auth():
                self._send_json(
                    200,
                    generate_action_record_proposal(
                        self.store,
                        self.config,
                        day_date=str(body.get("date") or "").strip() or None,
                        actor=str(body.get("actor") or "algorithm").strip() or "algorithm",
                        force_new=bool(body.get("forceNew", False)),
                    ),
                )
            return True
        if path not in (
            "/api/memory/proposals/edit",
            "/api/memory/proposals/approve",
            "/api/memory/proposals/reject",
            "/api/memory/proposals/rollback",
            "/api/memory/proposals/amend",
        ):
            return False
        ok_auth, auth_err = self._check_memory_approver_auth()
        if not ok_auth:
            self._send_json(401, {"ok": False, "error": auth_err})
            return True
        pid = str(body.get("proposalId") or "").strip()
        actor = str(body.get("actor") or self.headers.get("X-Approver-Actor") or "owner").strip()
        edits = body.get("edits") if isinstance(body.get("edits"), dict) else {}
        reason = str(body.get("reason") or "")
        if path == "/api/memory/proposals/edit":
            res = edit_action_proposal(self.store, pid, edits=edits, actor=actor, reason=reason)
        elif path == "/api/memory/proposals/approve":
            res = approve_and_commit_proposal(
                self.store,
                self.config,
                pid,
                actor=actor,
                note=str(body.get("note") or ""),
                commit_to_mrmem=bool(body.get("commit", True)),
            )
        elif path == "/api/memory/proposals/reject":
            res = reject_action_proposal(self.store, pid, actor=actor, reason=reason)
        elif path == "/api/memory/proposals/rollback":
            res = rollback_action_proposal(self.store, self.config, pid, actor=actor, reason=reason)
        else:
            res = amend_action_proposal(
                self.store,
                self.config,
                pid,
                edits=edits,
                actor=actor,
                reason=reason,
                auto_approve=bool(body.get("autoApprove", False)),
                auto_commit=bool(body.get("autoCommit", False)),
            )
        self._send_ok_or(res)
        return True

    def _post_tracks_route(self, path: str, body: Any) -> bool:
        if not path.startswith("/api/tracks/"):
            return False
        if not self._require_mobile_auth():
            return True
        vault_dir = resolve_vault_dir(self.config.archive_dir)
        if path == "/api/tracks/snap-osrm":
            self._send_ok_or(snap_vault_track_osrm(vault_dir, str(body.get("trackId") or "").strip()))
        elif path == "/api/tracks/clusters/calibrate":
            self._send_ok_or(
                batch_calibrate_clusters(
                    vault_dir,
                    cluster_ids=body.get("clusterIds"),
                    min_visits=int(body.get("minVisits") or 3),
                    region=str(body.get("region") or ""),
                    provider=str(body.get("provider") or "auto"),
                    max_items=max(1, min(60, int(body.get("maxItems") or 20))),
                    force=bool(body.get("force", False)),
                )
            )
        elif path == "/api/tracks/clusters/label":
            self._send_ok_or(
                update_cluster_label(
                    vault_dir,
                    cluster_id=int(body.get("clusterId") or 0),
                    custom_label=str(body.get("customLabel") or ""),
                    site_category=str(body.get("siteCategory") or ""),
                    notes=str(body.get("notes") or ""),
                    promote_to_mine_site=bool(body.get("promoteToMineSite", False)),
                    mineral_type=str(body.get("mineralType") or ""),
                )
            )
        elif path == "/api/tracks/mines/upsert":
            rad = max(200.0, min(25000.0, float(body.get("radiusM") or 3500.0)))
            self._send_ok_or(
                upsert_mine_site(
                    vault_dir,
                    name=str(body.get("name") or ""),
                    lat=float(body.get("lat")),
                    lon=float(body.get("lon")),
                    mineral_type=str(body.get("mineralType") or ""),
                    license_no=str(body.get("licenseNo") or ""),
                    grade_notes=str(body.get("gradeNotes") or ""),
                    status=str(body.get("status") or "prospect"),
                    site_id=body.get("siteId"),
                    cross_match_radius_m=rad,
                )
            )
        elif path == "/api/tracks/mines/delete":
            self._send_ok_or(delete_mine_site(vault_dir, str(body.get("siteId") or "")))
        elif path == "/api/tracks/mines/rematch":
            rad = max(200.0, min(25000.0, float(body.get("radiusM") or 3500.0)))
            self._send_json(200, cross_match_mine_sites(vault_dir, radius_m=rad))
        else:
            return False
        return True

    def _dispatch_post_json(self, path: str, body: Any, fb: Any) -> bool:
        if self._post_football_and_presence_route(path, body, fb):
            return True
        if path.startswith("/api/mobile/") or path.startswith("/api/agent/"):
            if not self._require_mobile_auth():
                return True
            return self._post_mobile_band_route(path, body) or self._post_mobile_health_and_agent_route(path, body)
        return self._post_memory_route(path, body) or self._post_tracks_route(path, body)

    def do_POST(self) -> None:
        if not self._check_host_header(listen_host=self.config.listen_host):
            return
        if not self._check_api_origin(listen_host=self.config.listen_host):
            return
        path = urllib.parse.urlsplit(self.path).path
        if not self._check_mutation_content_type(allow_binary=(path in _BINARY_UPLOAD_PATHS)):
            return
        if not self._authorize_post(path):
            return
        max_post = MAX_TIMELINE_POST_BYTES if path == "/api/tracks/import-google-timeline" else MAX_CONSOLE_POST_BYTES
        raw, body_err = self._read_raw_body(max_bytes=max_post)
        if body_err is not None:
            code, msg = body_err
            self._send_json(code if code == 413 else 400, {"ok": False, "error": msg})
            return
        assert raw is not None
        fb = get_football_store(self.config)
        try:
            if self._post_binary_route(path, raw, fb):
                return
            body = {} if (path == "/api/tracks/clusters/calibrate" and not raw) else json.loads(raw.decode("utf-8"))
            if not self._dispatch_post_json(path, body, fb):
                self._send_json(404, {"ok": False, "error": "not found"})
        except Exception as exc:
            logger.warning("web-console POST %s failed: %s", path, exc)
            self._send_json(400, {"ok": False, "error": str(exc)})

    def _reject_unsupported_method(self) -> None:
        if not self._check_host_header(listen_host=self.config.listen_host):
            return
        if not self._check_api_origin(listen_host=self.config.listen_host):
            return
        if not self._check_mutation_content_type(allow_binary=False):
            return
        self._send_json(405, {"ok": False, "error": "method not allowed"})

    def do_PUT(self) -> None:
        self._reject_unsupported_method()

    def do_DELETE(self) -> None:
        self._reject_unsupported_method()


def make_console_handler(config: Config, store: HealthRawStore):
    gateway_secret = load_gateway_secret(
        inline_secret=config.health_gateway_secret,
        secret_file=config.health_gateway_secret_file,
    )
    reg_cache: dict[str, Any] = {"mtime_ns": None, "reg": None}

    class Handler(_ConsoleHandlerBase):
        pass

    Handler.config = config
    Handler.store = store
    Handler.gateway_secret = gateway_secret
    Handler.reg_cache = reg_cache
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
