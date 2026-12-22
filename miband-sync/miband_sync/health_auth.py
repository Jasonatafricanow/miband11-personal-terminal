"""Cryptographically verified gateway identity & household RBAC for miband-sync.

Wire-compatible byte-for-byte with `nutrition-tracker-mcp/gateway-auth.js`:
Canonical v1 HMAC-SHA256 payload (UTF-8, newline-separated):
  v1\n{source}\n{ts}\n{uid}\n{username}\n{is_admin}\n{member_hint}

Enforces strict adult-to-adult isolation while allowing guardians to co-manage
registered child members (`role == "child"`) and reserving cross-member anomaly
extraction exclusively for background agent service tokens.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

from .family_vault import _find_member_db

HEADER_SOURCE = "x-health-auth-source"
HEADER_UID = "x-health-auth-uid"
HEADER_USERNAME = "x-health-auth-username"
HEADER_IS_ADMIN = "x-health-auth-isadmin"
HEADER_MEMBER = "x-health-auth-member"
HEADER_TS = "x-health-auth-ts"
HEADER_SIG = "x-health-auth-sig"

_VALID_SOURCES = frozenset({"fnos", "homehub"})
_MEMBER_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")
_SIG_RE = re.compile(r"^[0-9a-f]{64}$")
_TS_RE = re.compile(r"^[0-9]{9,13}$")
_UID_RE = re.compile(r"^[1-9][0-9]*$")
DEFAULT_MAX_SKEW_SEC = 120


@dataclass(frozen=True)
class HealthMember:
    member_id: str
    name: str
    role: str = "member"  # "guardian" | "member" | "child"
    mode: str = "general"  # "performance" | "general"
    fnos_uid: int | None = None
    fnos_username: str | None = None
    managed_members: tuple[str, ...] = ()
    family_vault_id: str | None = None


@dataclass(frozen=True)
class HouseholdRegistry:
    primary: str
    assistant_name: str
    members: tuple[HealthMember, ...]

    def get(self, member_id: str) -> HealthMember | None:
        for m in self.members:
            if m.member_id == member_id:
                return m
        return None


@dataclass(frozen=True)
class HealthActor:
    member_id: str
    name: str
    role: str
    mode: str
    managed_members: tuple[str, ...]
    allowed_members: tuple[str, ...]
    is_admin: bool
    source: str  # "fnos" | "homehub" | "service" | "legacy"
    uid: int | None = None
    username: str = ""
    family_vault_id: str | None = None
    is_service: bool = False

    def can_access(self, target_member_id: str) -> bool:
        if self.is_service:
            return True
        return target_member_id in self.allowed_members


def load_gateway_secret(
    *,
    inline_secret: str = "",
    secret_file: Path | None = None,
) -> bytes | None:
    raw_inline = (inline_secret or os.getenv("HEALTH_GATEWAY_SECRET", "")).strip()
    if raw_inline:
        return raw_inline.encode("utf-8")
    f_path = secret_file
    if f_path is None:
        env_p = os.getenv("HEALTH_GATEWAY_SECRET_FILE", "").strip()
        if env_p:
            f_path = Path(env_p)
    if f_path is None:
        return None
    if not f_path.is_file():
        raise FileNotFoundError(f"HEALTH_GATEWAY_SECRET_FILE not found: {f_path}")
    text = f_path.read_text(encoding="utf-8").strip()
    if len(text) < 16:
        raise ValueError("HEALTH_GATEWAY_SECRET_FILE must contain at least 16 bytes")
    return text.encode("utf-8")


def default_household_registry(primary_id: str = "owner") -> HouseholdRegistry:
    pid = primary_id if _MEMBER_ID_RE.match(primary_id or "") else "owner"
    return HouseholdRegistry(
        primary=pid,
        assistant_name="Assistant",
        members=(
            HealthMember(
                member_id=pid,
                name="本人",
                role="guardian",
                mode="performance",
            ),
        ),
    )


def load_household_registry(
    config_path: Path | None = None,
    *,
    primary_fallback: str = "owner",
) -> HouseholdRegistry:
    path = config_path
    if path is None:
        raw = (os.getenv("MIBAND_HOUSEHOLD_CONFIG") or os.getenv("HOUSEHOLD_CONFIG") or "").strip()
        if raw:
            path = Path(raw)
    if path is None or not path.is_file():
        return default_household_registry(primary_fallback)
    data = json.loads(path.read_text(encoding="utf-8"))
    raw_members = data.get("members") if isinstance(data, dict) else None
    if not isinstance(raw_members, list) or not raw_members:
        return default_household_registry(primary_fallback)

    parsed: list[HealthMember] = []
    seen_ids: set[str] = set()
    for item in raw_members:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("id") or "").strip()
        name = str(item.get("name") or mid).strip()
        if not _MEMBER_ID_RE.match(mid) or mid in seen_ids:
            continue
        seen_ids.add(mid)
        role = str(item.get("role") or "member").strip()
        if role not in ("guardian", "member", "child"):
            role = "member"
        mode = str(item.get("mode") or "general").strip()
        if mode not in ("performance", "general"):
            mode = "general"
        uid_val = item.get("fnosUid")
        fnos_uid = int(uid_val) if isinstance(uid_val, int) and not isinstance(uid_val, bool) and uid_val >= 1 else None
        uname_raw = item.get("fnosUsername")
        fnos_username = str(uname_raw).strip() if isinstance(uname_raw, str) and uname_raw.strip() else None
        mg_raw = item.get("managedMembers")
        managed = tuple(
            dict.fromkeys(
                str(x).strip()
                for x in (mg_raw if isinstance(mg_raw, list) else [])
                if isinstance(x, str) and _MEMBER_ID_RE.match(x.strip()) and x.strip() != mid
            )
        )
        fv_raw = item.get("familyVaultId")
        fv_id = str(fv_raw).strip() if isinstance(fv_raw, str) and fv_raw.strip() else None
        parsed.append(
            HealthMember(
                member_id=mid,
                name=name or mid,
                role=role,
                mode=mode,
                fnos_uid=fnos_uid,
                fnos_username=fnos_username,
                managed_members=managed,
                family_vault_id=fv_id,
            )
        )

    if not parsed:
        return default_household_registry(primary_fallback)

    by_id = {m.member_id: m for m in parsed}
    # Structurally enforce child-only co-management: drop any non-child managed target.
    sanitized: list[HealthMember] = []
    for m in parsed:
        safe_managed = tuple(
            cid for cid in m.managed_members if cid in by_id and by_id[cid].role == "child"
        )
        sanitized.append(
            HealthMember(
                member_id=m.member_id,
                name=m.name,
                role=m.role,
                mode=m.mode,
                fnos_uid=m.fnos_uid,
                fnos_username=m.fnos_username,
                managed_members=safe_managed,
                family_vault_id=m.family_vault_id,
            )
        )

    primary = str(data.get("primary") or primary_fallback).strip()
    if primary not in by_id:
        primary = sanitized[0].member_id
    assistant_name = str(data.get("assistantName") or "Assistant").strip() or "Assistant"
    return HouseholdRegistry(
        primary=primary,
        assistant_name=assistant_name,
        members=tuple(sanitized),
    )


def build_canonical_payload(
    *,
    source: str,
    ts: str,
    uid: str = "",
    username: str = "",
    is_admin: bool = False,
    member_hint: str = "",
) -> bytes:
    return "\n".join(
        (
            "v1",
            str(source or ""),
            str(ts or ""),
            str(uid or ""),
            str(username or ""),
            "1" if is_admin else "0",
            str(member_hint or ""),
        )
    ).encode("utf-8")


def sign_gateway_headers(
    secret: bytes | str,
    *,
    source: str = "fnos",
    uid: int | str = "",
    username: str = "",
    is_admin: bool = False,
    member_hint: str = "",
    now_sec: int | None = None,
) -> dict[str, str]:
    key = secret if isinstance(secret, bytes) else secret.encode("utf-8")
    if len(key) < 16:
        raise ValueError("gateway secret must be at least 16 bytes")
    if source not in _VALID_SOURCES:
        raise ValueError(f"invalid gateway source: {source}")
    ts_str = str(int(time.time() if now_sec is None else now_sec))
    uid_str = "" if uid in ("", None) else str(uid)
    uname = str(username or "").strip()
    hint = str(member_hint or "").strip()
    payload = build_canonical_payload(
        source=source,
        ts=ts_str,
        uid=uid_str,
        username=uname,
        is_admin=bool(is_admin),
        member_hint=hint,
    )
    sig = hmac.new(key, payload, hashlib.sha256).hexdigest()
    return {
        "X-Health-Auth-Source": source,
        "X-Health-Auth-Uid": uid_str,
        "X-Health-Auth-Username": quote(uname, safe=""),
        "X-Health-Auth-IsAdmin": "1" if is_admin else "0",
        "X-Health-Auth-Member": hint,
        "X-Health-Auth-Ts": ts_str,
        "X-Health-Auth-Sig": sig,
    }


def _get_header(headers: Mapping[str, Any], name: str) -> str:
    if hasattr(headers, "get_all"):
        vals = headers.get_all(name)  # type: ignore[attr-defined]
        if vals is not None:
            return str(vals[0]) if len(vals) == 1 else ""
    target = name.lower()
    matched = [str(v) for k, v in headers.items() if str(k).lower() == target]
    return matched[0] if len(matched) == 1 else ""


def has_gateway_auth_headers(headers: Mapping[str, Any]) -> bool:
    return any(
        bool(_get_header(headers, h).strip())
        for h in (HEADER_SIG, HEADER_SOURCE, HEADER_UID, HEADER_MEMBER)
    )


def verify_gateway_headers(
    headers: Mapping[str, Any],
    *,
    secret: bytes | None,
    registry: HouseholdRegistry,
    now_sec: int | None = None,
    max_skew_sec: int = DEFAULT_MAX_SKEW_SEC,
) -> tuple[HealthActor | None, tuple[int, str, str] | None]:
    if not secret or len(secret) < 16:
        return None, (401, "GATEWAY_SECRET_UNCONFIGURED", "网关鉴权未配置")

    source = _get_header(headers, HEADER_SOURCE).strip()
    uid_str = _get_header(headers, HEADER_UID).strip()
    raw_uname = _get_header(headers, HEADER_USERNAME).strip()
    is_admin_str = _get_header(headers, HEADER_IS_ADMIN).strip()
    member_hint = _get_header(headers, HEADER_MEMBER).strip()
    ts_str = _get_header(headers, HEADER_TS).strip()
    sig = _get_header(headers, HEADER_SIG).strip().lower()

    if source not in _VALID_SOURCES:
        return None, (401, "INVALID_SOURCE", "无效的网关认证来源")
    if not _TS_RE.match(ts_str) or not _SIG_RE.match(sig):
        return None, (401, "INVALID_SIGNATURE_FORMAT", "网关身份签名格式无效")
    if uid_str and not _UID_RE.match(uid_str):
        return None, (401, "INVALID_UID", "网关用户 ID 无效")
    if is_admin_str not in ("0", "1"):
        return None, (401, "INVALID_ISADMIN", "网关管理员标记无效")

    now_i = int(time.time() if now_sec is None else now_sec)
    ts_i = int(ts_str)
    if abs(now_i - ts_i) > max_skew_sec:
        return None, (401, "EXPIRED_SIGNATURE", "网关身份签名已过期")

    try:
        username = unquote(raw_uname, errors="strict")
    except UnicodeError:
        return None, (401, "INVALID_USERNAME", "网关用户名编码无效")

    is_admin = is_admin_str == "1"
    payload = build_canonical_payload(
        source=source,
        ts=ts_str,
        uid=uid_str,
        username=username,
        is_admin=is_admin,
        member_hint=member_hint,
    )
    expected = hmac.new(secret, payload, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected.encode("utf-8"), sig.encode("utf-8")):
        return None, (401, "BAD_SIGNATURE", "网关身份签名校验失败")

    uid_num = int(uid_str) if uid_str else None
    matched: HealthMember | None = None
    if member_hint:
        matched = registry.get(member_hint)
    if matched is None and uid_num is not None:
        matched = next((m for m in registry.members if m.fnos_uid == uid_num), None)
    if matched is None and username:
        ul = username.lower()
        matched = next(
            (m for m in registry.members if m.fnos_username and m.fnos_username.lower() == ul),
            None,
        )

    if matched is None:
        return None, (
            403,
            "UNMAPPED_USER",
            f"当前账号（{username or uid_str or 'unknown'}）未在家庭健康档案中授权",
        )
    if matched.role == "child":
        return None, (403, "CHILD_DIRECT_LOGIN_FORBIDDEN", "儿童档案需通过家长账号共管访问")

    allowed = (matched.member_id, *matched.managed_members)
    return (
        HealthActor(
            member_id=matched.member_id,
            name=matched.name,
            role=matched.role,
            mode=matched.mode,
            managed_members=matched.managed_members,
            allowed_members=allowed,
            is_admin=is_admin,
            source=source,
            uid=uid_num,
            username=username,
            family_vault_id=matched.family_vault_id,
            is_service=False,
        ),
        None,
    )


def build_member_capabilities(
    member: HealthMember,
    *,
    data_dir: Path,
    primary_id: str,
) -> dict[str, bool]:
    is_primary = member.member_id == primary_id
    has_vault = bool(member.family_vault_id and _find_member_db(data_dir, member.family_vault_id) is not None)
    return {
        "physioLive": is_primary,
        "appleHealthArchive": (not is_primary) and has_vault,
        "proSports": is_primary,
        "football": is_primary,
        "tracksVault": is_primary,
        "nutrition": True,
        "nutritionPerformance": member.mode == "performance",
        "sharedKitchen": True,
    }
