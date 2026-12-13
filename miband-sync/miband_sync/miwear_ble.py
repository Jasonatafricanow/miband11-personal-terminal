"""Phase 2: Mi Band 11 (miwear.watch.q66cn) BLE constants, AuthKey loader & crypto primitives.

UUIDs and crypto structure verified against Gadgetbridge 2026.11.1 (versionCode=257) APK:
- Service UUIDs: 0000fe95 (MiBeacon/MiWear), 0000fdab (Xiaomi Wearable)
- Characteristic UUIDs: 00000051 (read/notify), 00000052 (write), 00000053, 00000055, 0000005e, 0000005f
- Auth: 16-byte (32-hex-char) AuthKey + HMAC-SHA256 key derivation + AES-128-CCM transport

IMPORTANT SAFETY RULE:
- Never issue factory-reset or unbind commands; read-only health sync only.
- Live Mi Band 11 (firmware 4.100.161) GATT packet framing & Protobuf IDs are calibrated
  after the first `ble_probe --inspect-gatt` capture against the physical band on NAS `hci0`.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

from .raw_store import (
    ActivityMinuteRow,
    DailySummaryRow,
    HealthRawStore,
    SleepSessionRow,
    SleepStageRow,
)

# Verified Xiaomi BLE UUIDs from Gadgetbridge 2026.11.1 (classes2.dex)
UUID_SERVICE_FE95 = "0000fe95-0000-1000-8000-00805f9b34fb"
UUID_SERVICE_FDAB = "0000fdab-0000-1000-8000-00805f9b34fb"

UUID_CHAR_CMD_READ = "00000051-0000-1000-8000-00805f9b34fb"
UUID_CHAR_CMD_WRITE = "00000052-0000-1000-8000-00805f9b34fb"
UUID_CHAR_ACTIVITY_53 = "00000053-0000-1000-8000-00805f9b34fb"
UUID_CHAR_UPLOAD_55 = "00000055-0000-1000-8000-00805f9b34fb"
UUID_CHAR_V2_5E = "0000005e-0000-1000-8000-00805f9b34fb"
UUID_CHAR_V2_5F = "0000005f-0000-1000-8000-00805f9b34fb"

KNOWN_XIAOMI_UUIDS: dict[str, str] = {
    UUID_SERVICE_FE95: "xiaomi_service_fe95",
    UUID_SERVICE_FDAB: "xiaomi_service_fdab",
    UUID_CHAR_CMD_READ: "xiaomi_cmd_read_or_notify_0051",
    UUID_CHAR_CMD_WRITE: "xiaomi_cmd_write_0052",
    UUID_CHAR_ACTIVITY_53: "xiaomi_activity_0053",
    UUID_CHAR_UPLOAD_55: "xiaomi_data_upload_0055",
    UUID_CHAR_V2_5E: "xiaomi_v2_channel_005e",
    UUID_CHAR_V2_5F: "xiaomi_v2_channel_005f",
}

_AUTHKEY_0X_RE = re.compile(r"0[xX]([0-9a-fA-F]{32})\b")
_AUTHKEY_RAW_RE = re.compile(r"\b([0-9a-fA-F]{32})\b")


def parse_auth_key(text: str) -> bytes:
    """Extract a 16-byte (32-hex-char) Xiaomi AuthKey from raw hex or backup text file."""
    cleaned = text.strip()
    m = _AUTHKEY_0X_RE.search(cleaned)
    if m:
        return bytes.fromhex(m.group(1))
    m = _AUTHKEY_RAW_RE.search(cleaned)
    if m:
        return bytes.fromhex(m.group(1))
    raise ValueError("No valid 32-hex-character (16-byte) Xiaomi AuthKey found")


def load_auth_key(authkey_hex: str = "", authkey_file: Path | str | None = None) -> bytes:
    """Load AuthKey from env string or local backup file without exposing it in logs."""
    if authkey_hex and authkey_hex.strip():
        return parse_auth_key(authkey_hex)
    if authkey_file:
        path = Path(authkey_file)
        if not path.is_file():
            raise FileNotFoundError(f"AuthKey file not found: {path}")
        if os.name == "posix":
            try:
                mode = stat.S_IMODE(path.stat().st_mode)
                if mode & 0o077:
                    logger.warning(
                        "AuthKey file %s has overly permissive mode %04o; recommend `chmod 600`",
                        path,
                        mode,
                    )
            except OSError:
                pass
        return parse_auth_key(path.read_text(encoding="utf-8", errors="replace"))
    raise ValueError("Neither MIBAND_BLE_AUTHKEY nor MIBAND_BLE_AUTHKEY_FILE is configured")


def redact_auth_key(key: bytes) -> str:
    h = key.hex()
    return f"0x{h[:4]}****{h[-4:]}"


def derive_session_keys(secret_key: bytes, app_nonce: bytes, device_nonce: bytes) -> "SessionKeys":
    """Derive Xiaomi MiWear session keys via HKDF-SHA256 (matching Gadgetbridge XiaomiAuthService).

    salt = app_nonce + device_nonce
    prk  = HMAC-SHA256(key=salt, msg=secret_key)
    okm  = HKDF-Expand(prk, info=b"miwear-auth", length=64)
      [0:16]  decryption_key  (device -> app)
      [16:32] encryption_key  (app -> device)
      [32:36] decryption_nonce
      [36:40] encryption_nonce
    """
    if len(secret_key) != 16:
        raise ValueError(f"Expected 16-byte secret_key, got {len(secret_key)}")
    salt = app_nonce + device_nonce
    prk = hmac.new(salt, secret_key, hashlib.sha256).digest()
    info = b"miwear-auth"
    okm = bytearray()
    prev = b""
    counter = 1
    while len(okm) < 64:
        prev = hmac.new(prk, prev + info + bytes([counter]), hashlib.sha256).digest()
        okm.extend(prev)
        counter += 1
    return SessionKeys(
        decryption_key=bytes(okm[0:16]),
        encryption_key=bytes(okm[16:32]),
        decryption_nonce=bytes(okm[32:36]),
        encryption_nonce=bytes(okm[36:40]),
    )


@dataclass(frozen=True)
class SessionKeys:
    decryption_key: bytes
    encryption_key: bytes
    decryption_nonce: bytes
    encryption_nonce: bytes

    def make_ccm_nonce(self, base_nonce4: bytes, counter: int) -> bytes:
        # 12-byte AES-CCM nonce: 4-byte base nonce + 4 zero bytes + 4-byte LE counter
        return base_nonce4 + b"\x00\x00\x00\x00" + int(counter).to_bytes(4, "little")

    def encrypt_ccm(self, plaintext: bytes, counter: int, aad: bytes = b"") -> bytes:
        from cryptography.hazmat.primitives.ciphers.aead import AESCCM

        nonce = self.make_ccm_nonce(self.encryption_nonce, counter)
        return AESCCM(self.encryption_key, tag_length=4).encrypt(nonce, plaintext, aad or None)

    def decrypt_ccm(self, ciphertext: bytes, counter: int, aad: bytes = b"") -> bytes:
        from cryptography.hazmat.primitives.ciphers.aead import AESCCM

        nonce = self.make_ccm_nonce(self.decryption_nonce, counter)
        return AESCCM(self.decryption_key, tag_length=4).decrypt(nonce, ciphertext, aad or None)


@dataclass
class MiWearSyncBatch:
    """Normalized records produced by direct NAS BLE sync, written into the shared HealthRawStore."""

    sleep_sessions: list[SleepSessionRow]
    sleep_stages: list[SleepStageRow]
    activity_minutes: list[ActivityMinuteRow]
    daily_summaries: list[DailySummaryRow]


def commit_ble_batch(store: HealthRawStore, batch: MiWearSyncBatch, origin_ref: str = "nas_hci0") -> dict[str, int]:
    """Persist direct BLE sync results into the exact same HealthRawStore used by Gadgetbridge fallback."""
    counts = {
        "sleep_sessions": store.upsert_sleep_sessions(batch.sleep_sessions),
        "sleep_stages": store.upsert_sleep_stages(batch.sleep_stages),
        "activity_minutes": store.upsert_activity_minutes(batch.activity_minutes),
        "daily_summaries": store.upsert_daily_summaries(batch.daily_summaries),
        "manual_samples": 0,
    }
    store.record_ingest_run(
        source="nas_ble",
        origin_ref=origin_ref,
        file_sha256=None,
        counts=counts,
        status="ok",
    )
    return counts
