"""Configuration loader for miband-sync (env-first, zero external deps)."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def load_timezone(name: str = "Asia/Shanghai") -> tzinfo:
    """Resolve an IANA timezone with safe fixed-offset fallback when tzdata is absent."""
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:  # pragma: no cover - minimal environments without tzdata
        if name == "Asia/Shanghai":
            return timezone(timedelta(hours=8))
        if name.upper() in {"UTC", "ETC/UTC", "GMT"}:
            return timezone.utc
        raise


def read_json_dict(path: Path) -> dict[str, Any]:
    """Read a JSON object from `path`, returning `{}` if missing or malformed."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def write_json_atomic(path: Path, obj: Any) -> None:
    """Atomically write `obj` as formatted UTF-8 JSON to `path` (fsync + os.replace)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, ensure_ascii=False, indent=2) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _env_parsed(name: str, parser: Any, default: Any) -> Any:
    raw = (os.getenv(name) or "").strip()
    return parser(raw) if raw else default


def _env_bool(name: str, default: bool = False) -> bool:
    return _env_parsed(name, lambda s: s.lower() in {"1", "true", "yes", "on"}, default)


def _env_int(name: str, default: int) -> int:
    return _env_parsed(name, int, default)


def _env_float(name: str, default: float) -> float:
    return _env_parsed(name, float, default)


def _env_path(*names: str) -> Path | None:
    for n in names:
        raw = os.getenv(n, "").strip()
        if raw:
            return Path(raw)
    return None


@dataclass(frozen=True)
class Config:
    # Storage & inbox paths
    data_dir: Path
    raw_db_path: Path
    inbox_dir: Path
    archive_dir: Path

    # Timezone & identity
    timezone: str
    device_id: str

    # HTTP server & watcher
    listen_host: str
    listen_port: int
    ingest_token: str
    max_upload_bytes: int
    watch_interval_sec: int

    # Nutrition Tracker MCP webhook
    nutrition_webhook_url: str
    nutrition_webhook_token: str
    nutrition_member_id: str
    nutrition_source: str
    nutrition_push_enabled: bool

    # Optional Statebar webhook (off by default until verified on real data)
    statebar_url: str
    statebar_token: str
    statebar_subject_id: str
    statebar_push_enabled: bool

    # Phase 2: NAS direct BLE
    ble_adapter: str
    ble_mac: str
    ble_mac_suffix: str
    ble_authkey_file: Path | None
    ble_authkey_hex: str

    # Optional WorkBench integration (http://127.0.0.1:8790)
    workbench_url: str = "http://127.0.0.1:8790"
    workbench_owner_token: str = ""
    workbench_db_path: Path | None = None

    # MR-Mem TrueSpan v4.1.1 long-term memory integration (isolated health scope)
    mrmem_url: str = "http://127.0.0.1:8882"
    mrmem_token: str = ""
    mrmem_user_id: str = "health:owner"
    mrmem_scope: str = "health:wearable"
    mrmem_compile_profile: str = "work"
    mrmem_push_enabled: bool = False
    mrmem_require_approval: bool = True
    mrmem_approver_token: str = ""
    # Optional read-only cross-scope MR-Mem conversational context (for symptom/illness recovery tracking)
    mrmem_context_url: str = ""
    mrmem_context_token: str = ""
    mrmem_context_user_id: str = ""
    mrmem_context_scope: str = ""

    # Proactive Health Intervention Agent (LLM optional, deterministic policy fallback)
    agent_llm_base_url: str = ""
    agent_llm_api_key: str = ""
    agent_llm_model: str = "gpt-4o-mini"
    agent_webhook_url: str = ""
    agent_webhook_token: str = ""
    agent_cooldown_min: int = 120
    agent_max_daily_wrist_alerts: int = 4
    agent_auto_dispatch: bool = False
    user_hr_max: int = 190
    circadian_cutoff_hhmm: str = "02:30"
    circadian_late_wake_hour: int = 12
    circadian_target_sleep_hours: float = 7.25
    circadian_guard_enabled: bool = True
    mobile_smart_spo2_enabled: bool = True
    health_gateway_secret: str = ""
    health_gateway_secret_file: Path | None = None
    household_config_path: Path | None = None

    @property
    def tzinfo(self) -> tzinfo:
        return load_timezone(self.timezone)

    @classmethod
    def from_env(cls, base_dir: Path | None = None) -> Config:
        data_dir = Path(os.getenv("MIBAND_DATA_DIR") or (base_dir or Path("./data")))
        raw_db_path = Path(os.getenv("MIBAND_RAW_DB") or (data_dir / "health_raw.db"))
        inbox_dir = Path(os.getenv("MIBAND_INBOX_DIR") or (data_dir / "inbox"))
        archive_dir = Path(os.getenv("MIBAND_ARCHIVE_DIR") or (data_dir / "archive"))

        authkey_file = _env_path("MIBAND_BLE_AUTHKEY_FILE")
        gw_secret_file = _env_path("HEALTH_GATEWAY_SECRET_FILE")
        hh_cfg_path = _env_path("MIBAND_HOUSEHOLD_CONFIG", "HOUSEHOLD_CONFIG")

        wb_token = os.getenv("WORKBENCH_OWNER_TOKEN", "").strip()
        wb_env_file = os.getenv("WORKBENCH_ENV_FILE", "").strip()
        if not wb_token and wb_env_file:
            p = Path(wb_env_file)
            if p.is_file():
                for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                    if line.startswith("WORKBENCH_OWNER_TOKEN="):
                        wb_token = line.split("=", 1)[1].strip().strip('"').strip("'")
                        break

        wb_db_raw = os.getenv("WORKBENCH_DB_PATH", "").strip()
        if wb_db_raw:
            wb_db_path: Path | None = Path(wb_db_raw)
        elif wb_env_file:
            candidate = Path(wb_env_file).parent / "data" / "workbench.sqlite"
            wb_db_path = candidate if candidate.is_file() else None
        else:
            wb_db_path = None

        return cls(
            data_dir=data_dir,
            raw_db_path=raw_db_path,
            inbox_dir=inbox_dir,
            archive_dir=archive_dir,
            timezone=os.getenv("TZ", "Asia/Shanghai").strip() or "Asia/Shanghai",
            device_id=os.getenv("MIBAND_DEVICE_ID", "miband11-eeff").strip() or "miband11-eeff",
            listen_host=os.getenv("MIBAND_LISTEN_HOST", "127.0.0.1").strip() or "127.0.0.1",
            listen_port=_env_int("MIBAND_LISTEN_PORT", 8778),
            ingest_token=os.getenv("MIBAND_INGEST_TOKEN", "").strip(),
            max_upload_bytes=_env_int("MIBAND_MAX_UPLOAD_BYTES", 64 * 1024 * 1024),
            watch_interval_sec=_env_int("MIBAND_WATCH_INTERVAL_SEC", 30),
            nutrition_webhook_url=os.getenv(
                "NUTRITION_WEBHOOK_URL", "http://127.0.0.1:3456/api/health-webhook"
            ).strip(),
            nutrition_webhook_token=os.getenv("HEALTH_WEBHOOK_TOKEN", "").strip(),
            nutrition_member_id=os.getenv("NUTRITION_MEMBER_ID", "owner").strip() or "owner",
            nutrition_source=os.getenv("NUTRITION_SOURCE", "miband11").strip() or "miband11",
            nutrition_push_enabled=_env_bool("NUTRITION_PUSH_ENABLED", True),
            statebar_url=os.getenv("STATEBAR_URL", "http://127.0.0.1:8765/v1/observe").strip(),
            statebar_token=os.getenv("STATEBAR_SERVE_TOKEN", "").strip(),
            statebar_subject_id=os.getenv("STATEBAR_HEALTH_SUBJECT", "owner").strip()
            or "owner",
            statebar_push_enabled=_env_bool("STATEBAR_PUSH_ENABLED", False),
            workbench_url=os.getenv("WORKBENCH_URL", "http://127.0.0.1:8790").strip().rstrip("/")
            or "http://127.0.0.1:8790",
            workbench_owner_token=wb_token,
            workbench_db_path=wb_db_path,
            ble_adapter=os.getenv("MIBAND_BLE_ADAPTER", "hci0").strip() or "hci0",
            ble_mac=os.getenv("MIBAND_BLE_MAC", "").strip(),
            ble_mac_suffix=os.getenv("MIBAND_BLE_MAC_SUFFIX", "EE:FF").strip().upper(),
            ble_authkey_file=authkey_file,
            ble_authkey_hex=os.getenv("MIBAND_BLE_AUTHKEY", "").strip(),
            mrmem_url=os.getenv("MRMEM_URL", "http://127.0.0.1:8882").strip().rstrip("/")
            or "http://127.0.0.1:8882",
            mrmem_token=(
                os.getenv("MRMEM_API_TOKEN", "").strip()
                or os.getenv("MR_MEM_API_TOKEN", "").strip()
            ),
            mrmem_user_id=os.getenv("MRMEM_HEALTH_USER_ID", "health:owner").strip()
            or "health:owner",
            mrmem_scope=os.getenv("MRMEM_HEALTH_SCOPE", "health:wearable").strip()
            or "health:wearable",
            mrmem_compile_profile=os.getenv("MRMEM_COMPILE_PROFILE", "work").strip() or "work",
            mrmem_push_enabled=_env_bool("MRMEM_PUSH_ENABLED", False),
            mrmem_require_approval=_env_bool("MRMEM_REQUIRE_APPROVAL", True),
            mrmem_approver_token=os.getenv("MRMEM_APPROVER_TOKEN", "").strip(),
            mrmem_context_url=os.getenv("MRMEM_CONTEXT_URL", "").strip().rstrip("/"),
            mrmem_context_token=os.getenv("MRMEM_CONTEXT_TOKEN", "").strip(),
            mrmem_context_user_id=os.getenv("MRMEM_CONTEXT_USER_ID", "").strip(),
            mrmem_context_scope=os.getenv("MRMEM_CONTEXT_SCOPE", "").strip(),
            agent_llm_base_url=os.getenv("MIBAND_AGENT_LLM_URL", "").strip().rstrip("/"),
            agent_llm_api_key=os.getenv("MIBAND_AGENT_LLM_API_KEY", "").strip(),
            agent_llm_model=os.getenv("MIBAND_AGENT_LLM_MODEL", "gpt-4o-mini").strip()
            or "gpt-4o-mini",
            agent_webhook_url=os.getenv("MIBAND_AGENT_WEBHOOK_URL", "").strip(),
            agent_webhook_token=os.getenv("MIBAND_AGENT_WEBHOOK_TOKEN", "").strip(),
            agent_cooldown_min=_env_int("MIBAND_AGENT_COOLDOWN_MIN", 120),
            agent_max_daily_wrist_alerts=_env_int("MIBAND_AGENT_MAX_DAILY_ALERTS", 4),
            agent_auto_dispatch=_env_bool("MIBAND_AGENT_AUTO_DISPATCH", False),
            user_hr_max=max(155, min(215, _env_int("MIBAND_USER_HR_MAX", 190))),
            circadian_cutoff_hhmm=(
                os.getenv("MIBAND_CIRCADIAN_CUTOFF_HHMM", "02:30").strip() or "02:30"
            ),
            circadian_late_wake_hour=max(
                9, min(16, _env_int("MIBAND_CIRCADIAN_LATE_WAKE_HOUR", 12))
            ),
            circadian_target_sleep_hours=max(
                5.5, min(9.5, _env_float("MIBAND_CIRCADIAN_TARGET_SLEEP_HOURS", 7.25))
            ),
            circadian_guard_enabled=_env_bool("MIBAND_CIRCADIAN_GUARD_ENABLED", True),
            mobile_smart_spo2_enabled=_env_bool("MIBAND_MOBILE_SMART_SPO2", True),
            health_gateway_secret=os.getenv("HEALTH_GATEWAY_SECRET", "").strip(),
            health_gateway_secret_file=gw_secret_file,
            household_config_path=hh_cfg_path,
        )
