"""XiaomiBleProtocolV2 + XiaomiAuthService + SPP/BLE client for Mi Band 11.

Transport boundary:
- Production path on Mi Band 11 (firmware 4.100.161): BT Classic SPP RFCOMM Channel 5
  (`LinuxSppRfcommTransport`, `transport="spp"`). Used by `ble-daemon`, `sync-band`, `install-rpk`,
  and `install-watchface`. No implicit runtime BLE->SPP fallback exists.
- Experimental/probe path: `LinuxLeAttTransport` / Bleak GATT (`transport="ble"`), retained for
  read-only discovery and older MiWear devices; Band 11 firmware rejects GATT V2 authentication.

Byte-exact port of Gadgetbridge 2026.11.1:
- RX characteristic (notify): 0000005e-0000-1000-8000-00805f9b34fb
- TX characteristic (write_without_response): 0000005f-0000-1000-8000-00805f9b34fb
- Frame header: 0xA5 0xA5 | type(1) | seq(1) | len(2 LE) | crc16_arc(2 LE) | payload
- Session crypto:
  - HKDF-SHA256(salt=app_nonce+dev_nonce, ikm=authkey, info="miwear-auth") -> 64 bytes
  - CompanionDevice in AppConfirm: AES-128-CCM(key=enc_key, nonce=enc_nonce+00000000+00000000, tag=4)
  - V2 encrypted DataPackets (opcode=2): AES-128-CTR(key=enc_key, iv=enc_key) / (dec_key, iv=dec_key)
"""

from __future__ import annotations

import asyncio
import ctypes
import errno
import hashlib
import hmac
import json
import logging
import os
import socket
import struct
import time
import zipfile
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .miwear_ble import (
    UUID_CHAR_V2_5E,
    UUID_CHAR_V2_5F,
    SessionKeys,
    derive_session_keys,
)
from .xiaomi_health import ActivityChunkAssembler, ActivityFileId, save_raw_activity_bin
from .xiaomi_proto import (
    AUTH_SUBTYPE_AUTH,
    AUTH_SUBTYPE_NONCE,
    CMD_TYPE_AUTH,
    CMD_TYPE_DATA_UPLOAD,
    CMD_TYPE_HEALTH,
    CMD_TYPE_RPK,
    CMD_TYPE_SYSTEM,
    CMD_TYPE_WATCHFACE,
    HEALTH_SUBTYPE_FETCH_PAST,
    HEALTH_SUBTYPE_FETCH_TODAY,
    HEALTH_SUBTYPE_GET_SPO2,
    HEALTH_SUBTYPE_SET_SPO2,
    RPK_SUBTYPE_INSTALL,
    RPK_SUBTYPE_INSTALLED,
    RPK_SUBTYPE_LAUNCHED,
    RPK_SUBTYPE_LIST,
    RPK_SUBTYPE_MESSAGE,
    RPK_SUBTYPE_WEAR_MESSAGE,
    SYS_SUBTYPE_BATTERY,
    SYS_SUBTYPE_DEVICE_INFO,
    UPLOAD_SUBTYPE_START,
    UPLOAD_TYPE_RPK,
    UPLOAD_TYPE_WATCHFACE,
    WF_SUBTYPE_INSTALL,
    WF_SUBTYPE_LIST,
    BandCalendarEvent,
    BatteryInfo,
    DecodedCommand,
    DeviceInfo,
    RpkAppRef,
    WatchfaceInfo,
    decode_auth_device_verify,
    decode_command,
    decode_data_upload_ack,
    decode_health_file_ids,
    decode_health_spo2,
    decode_rpk_install_status,
    decode_rpk_launched,
    decode_rpk_list,
    decode_rpk_message,
    decode_system_battery,
    decode_system_device_info,
    decode_watchface_install_status,
    decode_watchface_list,
    encode_auth_step1_nonce,
    encode_auth_step2_confirm,
    encode_calendar_sync,
    encode_command,
    encode_companion_device,
    encode_data_upload_request,
    encode_health_ack_file,
    encode_health_fetch_past,
    encode_health_fetch_today,
    encode_health_get_spo2,
    encode_health_request_file,
    encode_health_set_spo2,
    encode_notification_push,
    encode_notification_screen_on,
    encode_rpk_install,
    encode_rpk_launch,
    encode_rpk_list_request,
    encode_rpk_message,
    encode_rpk_session_end,
    encode_rpk_sync_status,
    encode_watchface_install,
    encode_watchface_list_request,
    encode_watchface_set,
)

logger = logging.getLogger(__name__)

try:
    from bleak.exc import BleakError as _BleakError

    BLE_TRANSPORT_ERRORS: tuple[type[BaseException], ...] = (
        OSError,
        RuntimeError,
        TimeoutError,
        asyncio.TimeoutError,
        _BleakError,
    )
except ImportError:
    BLE_TRANSPORT_ERRORS = (OSError, RuntimeError, TimeoutError, asyncio.TimeoutError)


class _LinuxSocketTransportMixin:
    _reader_task: asyncio.Task[None] | None
    _sock: socket.socket | None
    on_close: Callable[[], None] | None

    def _fire_on_close(self) -> None:
        if self.on_close:
            try:
                self.on_close()
            except (RuntimeError, ValueError, OSError) as exc:
                logger.debug("Transport on_close callback error: %s", exc)

    async def disconnect(self) -> None:
        if self._reader_task is not None:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except (asyncio.CancelledError, OSError, RuntimeError) as exc:
                logger.debug("Transport reader task ended on disconnect: %s", exc)
            self._reader_task = None
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError as exc:
                logger.debug("Transport socket close error: %s", exc)
            self._sock = None

PACKET_PREAMBLE = b"\xa5\xa5"
V1_PACKET_PREAMBLE = b"\xba\xdc\xfe"
V1_PACKET_EPILOGUE = b"\xef"
# XiaomiSppPacketV1: channel=Version(0), flags=0xC0(flag|needsResponse), len=3, op=READ(0), serial=0, dataType=PLAIN(0)
V1_VERSION_REQUEST = bytes.fromhex("badcfe00c00300000000ef")
MIBAND11_SPP_RFCOMM_CHANNEL = 5

PACKET_TYPE_NACK = 0
PACKET_TYPE_ACK = 1
PACKET_TYPE_SESSION_CONFIG = 2
PACKET_TYPE_DATA = 3

OPCODE_START_SESSION_REQUEST = 1
OPCODE_START_SESSION_RESPONSE = 2

CHANNEL_PROTOBUF = 1
CHANNEL_DATA = 2
CHANNEL_ACTIVITY = 5

DATA_OPCODE_PLAINTEXT = 1
DATA_OPCODE_ENCRYPTED = 2


def crc16_arc(payload: bytes) -> int:
    """CRC-16/ARC (poly=0x8005, init=0, refin=True, refout=True, xorout=0).

    Matches XiaomiSppPacketV2.calculatePayloadChecksum() bit-for-bit.
    """
    crc = 0
    for b in payload:
        crc ^= b
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1
    return crc & 0xFFFF


def encode_v2_frame(packet_type: int, seq: int, payload: bytes) -> bytes:
    crc = crc16_arc(payload)
    header = struct.pack(
        "<2sBBHH",
        PACKET_PREAMBLE,
        packet_type & 0x0F,
        seq & 0xFF,
        len(payload),
        crc,
    )
    return header + payload


def encode_session_config_start(seq: int = 0) -> bytes:
    payload = bytes(
        [
            OPCODE_START_SESSION_REQUEST,
            # KEY_VERSION = 01.00.00
            1, 0x03, 0x00, 0x01, 0x00, 0x00,
            # KEY_MAX_PACKET_SIZE = 0xfc00 (64512)
            2, 0x02, 0x00, 0x00, 0xFC,
            # KEY_TX_WIN = 0x0020 (32)
            3, 0x02, 0x00, 0x20, 0x00,
            # KEY_SEND_TIMEOUT = 0x2710 (10000ms)
            4, 0x02, 0x00, 0x10, 0x27,
        ]
    )
    return encode_v2_frame(PACKET_TYPE_SESSION_CONFIG, seq, payload)


def encode_ack_frame(seq: int) -> bytes:
    return encode_v2_frame(PACKET_TYPE_ACK, seq, b"")


def aes_ctr_crypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    cipher = Cipher(algorithms.AES(key), modes.CTR(iv))
    enc = cipher.encryptor()
    return enc.update(data) + enc.finalize()


def encrypt_v2_payload(keys: SessionKeys, plaintext: bytes) -> bytes:
    # Exact match to XiaomiAuthService.encryptV2: AES/CTR/NoPadding with IV = encryptionKey
    return aes_ctr_crypt(keys.encryption_key, keys.encryption_key, plaintext)


def decrypt_v2_payload(keys: SessionKeys, ciphertext: bytes) -> bytes:
    # Exact match to XiaomiAuthService.decryptV2: AES/CTR/NoPadding with IV = decryptionKey
    return aes_ctr_crypt(keys.decryption_key, keys.decryption_key, ciphertext)


def encode_data_frame(
    seq: int,
    channel: int,
    payload: bytes,
    *,
    keys: SessionKeys | None = None,
    encrypted: bool = False,
) -> bytes:
    if encrypted:
        if keys is None:
            raise RuntimeError("Cannot send encrypted V2 frame before session keys are derived")
        opcode = DATA_OPCODE_ENCRYPTED
        body = encrypt_v2_payload(keys, payload)
    else:
        opcode = DATA_OPCODE_PLAINTEXT
        body = payload
    frame_payload = bytes([channel & 0x0F, opcode & 0xFF]) + body
    return encode_v2_frame(PACKET_TYPE_DATA, seq, frame_payload)


@dataclass(frozen=True)
class DecodedV2Frame:
    packet_type: int
    seq: int
    payload: bytes
    channel: int | None = None
    data_opcode: int | None = None
    data_body: bytes | None = None


MAX_V2_PAYLOAD_LEN = 0xFC00  # Negotiated KEY_MAX_PACKET_SIZE (64512 bytes)


VALID_V2_PACKET_TYPES = frozenset(
    {PACKET_TYPE_NACK, PACKET_TYPE_ACK, PACKET_TYPE_SESSION_CONFIG, PACKET_TYPE_DATA}
)


class V2StreamDecoder:
    """Reassembles SPP/BLE notification chunks into validated XiaomiSppPacketV2 frames."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, chunk: bytes) -> list[DecodedV2Frame]:
        self._buf.extend(chunk)
        frames: list[DecodedV2Frame] = []
        while True:
            if len(self._buf) < 2:
                break
            if self._buf[:2] != PACKET_PREAMBLE:
                idx = self._buf.find(PACKET_PREAMBLE, 1)
                if idx == -1:
                    # Preserve a trailing 0xA5 in case the 2-byte preamble splits across chunk boundaries
                    if self._buf[-1:] == PACKET_PREAMBLE[:1]:
                        del self._buf[:-1]
                    else:
                        self._buf.clear()
                    break
                del self._buf[:idx]
                continue
            if len(self._buf) < 8:
                break
            pkt_type = self._buf[2] & 0x0F
            if pkt_type not in VALID_V2_PACKET_TYPES:
                logger.warning("V2 invalid packet_type=%d (raw=0x%02x); resyncing by 1 byte", pkt_type, self._buf[2])
                del self._buf[:1]
                continue
            seq = self._buf[3]
            plen, given_crc = struct.unpack_from("<HH", self._buf, 4)
            if plen > MAX_V2_PAYLOAD_LEN:
                logger.warning("V2 invalid payload len=%d (>%d); resyncing by 1 byte", plen, MAX_V2_PAYLOAD_LEN)
                del self._buf[:1]
                continue
            total = 8 + plen
            if len(self._buf) < total:
                break
            payload = bytes(self._buf[8:total])
            calc_crc = crc16_arc(payload)
            if calc_crc != given_crc:
                logger.warning("V2 CRC mismatch: given=0x%04x calc=0x%04x; resyncing by 1 byte", given_crc, calc_crc)
                del self._buf[:1]
                continue
            del self._buf[:total]
            if pkt_type == PACKET_TYPE_DATA and len(payload) >= 2:
                frames.append(
                    DecodedV2Frame(
                        packet_type=pkt_type,
                        seq=seq,
                        payload=payload,
                        channel=payload[0] & 0x0F,
                        data_opcode=payload[1],
                        data_body=payload[2:],
                    )
                )
            else:
                frames.append(DecodedV2Frame(packet_type=pkt_type, seq=seq, payload=payload))
        return frames


def build_health_calendar_events(summary: dict[str, Any], tz: Any) -> list[BandCalendarEvent]:
    """Convert 4-module health summary into crisp native Calendar/Schedule widget cards for today."""
    now = datetime.now(timezone.utc).astimezone(tz)
    base_day = now.replace(hour=8, minute=0, second=0, microsecond=0)
    events: list[BandCalendarEvent] = []

    diet = summary.get("diet") or {}
    rem_kcal = diet.get("remKcal")
    carb = diet.get("carb") or "常规"
    diet_title = f"饮食 {carb} 余{rem_kcal}kcal" if rem_kcal is not None else f"饮食 {carb}日"
    diet_desc = (
        f"已吃{diet.get('intakeKcal') or 0}/目标{diet.get('targetKcal') or '--'} | "
        f"蛋{diet.get('remP')} 碳{diet.get('remC')} 脂{diet.get('remF')}"
    )
    events.append(
        BandCalendarEvent(
            title=diet_title,
            description=diet_desc,
            location=f"更新 {summary.get('updatedAt', '')}",
            start_sec=int(base_day.timestamp()),
            end_sec=int((base_day + timedelta(hours=1)).timestamp()),
            all_day=False,
        )
    )

    supps = summary.get("supplements") or []
    todo = [s["name"] for s in supps if not s.get("taken")]
    done_cnt = len(supps) - len(todo)
    supp_title = f"补剂 {done_cnt}/{len(supps)} " + ("已齐" if not todo else "待:" + "·".join(todo[:3]))
    supp_desc = "全部待服: " + ("无" if not todo else ", ".join(todo))
    t2 = base_day + timedelta(hours=4)
    events.append(
        BandCalendarEvent(
            title=supp_title[:48],
            description=supp_desc[:120],
            location="健康补剂",
            start_sec=int(t2.timestamp()),
            end_sec=int((t2 + timedelta(hours=1)).timestamp()),
            all_day=False,
        )
    )

    recipes = summary.get("recipes") or {}
    cookbook = [r["name"] for r in (recipes.get("cookbook") or [])[:4]]
    recent = [r["name"] for r in (recipes.get("recent") or [])[:3]]
    rec_title = "菜谱 " + ("·".join(cookbook[:2]) if cookbook else "暂无")
    rec_desc = "菜谱库: " + "、".join(cookbook) + (" | 最近: " + "、".join(recent) if recent else "")
    t3 = base_day + timedelta(hours=9)
    events.append(
        BandCalendarEvent(
            title=rec_title[:48],
            description=rec_desc[:120],
            location="家庭厨房",
            start_sec=int(t3.timestamp()),
            end_sec=int((t3 + timedelta(hours=1)).timestamp()),
            all_day=False,
        )
    )

    sleep = summary.get("sleep") or {}
    slp_h = sleep.get("hours")
    deep_pct = sleep.get("deepPct")
    rhr = sleep.get("rhr")
    slp_title = f"睡眠 {slp_h}h" if slp_h is not None else "睡眠 待同步"
    if deep_pct is not None:
        slp_title += f" 深睡{deep_pct}%"
    slp_desc = f"日期:{sleep.get('date') or '--'} 静息心率:{rhr or '--'} 体重:{sleep.get('weightKg') or '--'}kg"
    t4 = base_day + timedelta(hours=13)
    events.append(
        BandCalendarEvent(
            title=slp_title[:48],
            description=slp_desc[:120],
            location="睡眠体征",
            start_sec=int(t4.timestamp()),
            end_sec=int((t4 + timedelta(hours=1)).timestamp()),
            all_day=False,
        )
    )
    return events


# Verified Mi Band 11 GATT handles under 0xFE95:
#   0x0016 = 0000005e (RX Notify), 0x0017 = CCCD (0x2902)
#   0x0019 = 0000005f (TX Write Without Response)
MIBAND11_RX_HANDLE = 0x0016
MIBAND11_RX_CCCD_HANDLE = 0x0017
MIBAND11_TX_HANDLE = 0x0019

ATT_OP_ERROR_RSP = 0x01
ATT_OP_MTU_REQ = 0x02
ATT_OP_MTU_RSP = 0x03
ATT_OP_WRITE_REQ = 0x12
ATT_OP_WRITE_RSP = 0x13
ATT_OP_NOTIFY = 0x1B
ATT_OP_WRITE_CMD = 0x52

_AF_BLUETOOTH = 31
_BTPROTO_L2CAP = 0
_L2CAP_CID_ATT = 4
_BDADDR_LE_PUBLIC = 1
_SOL_BLUETOOTH = 274
_BT_SECURITY = 4
_BT_SECURITY_LOW = 1


def _pack_sockaddr_l2(mac_str: str, cid: int = _L2CAP_CID_ATT, addr_type: int = _BDADDR_LE_PUBLIC) -> bytes:
    bdaddr = bytes(int(x, 16) for x in reversed(mac_str.split(":")))
    return struct.pack("<HH6sHBx", _AF_BLUETOOTH, 0, bdaddr, cid, addr_type)


class LinuxLeAttTransport(_LinuxSocketTransportMixin):
    """Direct Linux kernel BLE ATT transport over L2CAP CID=4 (BDADDR_LE_PUBLIC).

    Avoids BlueZ ControllerMode=dual BR/EDR hijacking on dual-mode Xiaomi bands
    without requiring root or modifying /etc/bluetooth/main.conf.
    """

    def __init__(
        self,
        address: str,
        *,
        rx_handle: int = MIBAND11_RX_HANDLE,
        rx_cccd_handle: int = MIBAND11_RX_CCCD_HANDLE,
        tx_handle: int = MIBAND11_TX_HANDLE,
    ) -> None:
        self.address = address.upper()
        self.rx_handle = rx_handle
        self.rx_cccd_handle = rx_cccd_handle
        self.tx_handle = tx_handle
        self.mtu_size = 23
        self._sock: socket.socket | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._on_notify: Callable[[Any, bytearray], None] | None = None
        self.on_close: Callable[[], None] | None = None
        self._mtu_ev = asyncio.Event()
        self._write_rsp_ev = asyncio.Event()
        self._send_lock = asyncio.Lock()

    async def connect(self, timeout: float = 15.0) -> None:
        loop = asyncio.get_running_loop()
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        sock = socket.socket(_AF_BLUETOOTH, socket.SOCK_SEQPACKET, _BTPROTO_L2CAP)
        sock.setblocking(False)
        try:
            local = _pack_sockaddr_l2("00:00:00:00:00:00")
            if libc.bind(sock.fileno(), local, len(local)) != 0:
                err = ctypes.get_errno()
                raise OSError(err, f"L2CAP bind failed: {os.strerror(err)}")
            try:
                sock.setsockopt(_SOL_BLUETOOTH, _BT_SECURITY, struct.pack("BB", _BT_SECURITY_LOW, 0))
            except OSError:
                pass
            remote = _pack_sockaddr_l2(self.address)
            rc = libc.connect(sock.fileno(), remote, len(remote))
            if rc != 0:
                err = ctypes.get_errno()
                if err not in (errno.EINPROGRESS, errno.EALREADY):
                    raise OSError(err, f"L2CAP connect failed: {os.strerror(err)}")
                fut: asyncio.Future[None] = loop.create_future()

                def _on_writable() -> None:
                    loop.remove_writer(sock.fileno())
                    so_err = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                    if so_err != 0:
                        if not fut.done():
                            fut.set_exception(OSError(so_err, f"L2CAP connect error: {os.strerror(so_err)}"))
                    else:
                        if not fut.done():
                            fut.set_result(None)

                loop.add_writer(sock.fileno(), _on_writable)
                try:
                    await asyncio.wait_for(fut, timeout=timeout)
                except Exception:
                    loop.remove_writer(sock.fileno())
                    raise
            self._sock = sock
            self._reader_task = loop.create_task(self._read_loop())

            # Negotiate ATT MTU up to 512
            self._mtu_ev.clear()
            await self._send_pdu(struct.pack("<BH", ATT_OP_MTU_REQ, 512))
            try:
                await asyncio.wait_for(self._mtu_ev.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                pass
            logger.info("Linux LE ATT connected to %s (MTU=%d)", self.address, self.mtu_size)
        except Exception:
            sock.close()
            raise

    async def start_notify(self, _uuid: str, cb: Callable[[Any, bytearray], None]) -> None:
        self._on_notify = cb
        self._write_rsp_ev.clear()
        await self._send_pdu(struct.pack("<BHH", ATT_OP_WRITE_REQ, self.rx_cccd_handle, 0x0001))
        await asyncio.wait_for(self._write_rsp_ev.wait(), timeout=5.0)
        logger.info("Enabled ATT notifications on handle 0x%04x (CCCD 0x%04x)", self.rx_handle, self.rx_cccd_handle)

    async def write_gatt_char(self, _uuid: str, data: bytes, response: bool = False) -> None:
        op = ATT_OP_WRITE_REQ if response else ATT_OP_WRITE_CMD
        await self._send_pdu(struct.pack("<BH", op, self.tx_handle) + bytes(data))

    async def _send_pdu(self, pdu: bytes) -> None:
        assert self._sock is not None
        loop = asyncio.get_running_loop()
        async with self._send_lock:
            await loop.sock_sendall(self._sock, pdu)

    async def _read_loop(self) -> None:
        assert self._sock is not None
        loop = asyncio.get_running_loop()
        try:
            while self._sock is not None:
                pdu = await loop.sock_recv(self._sock, 1024)
                if not pdu:
                    break
                op = pdu[0]
                if op == ATT_OP_MTU_RSP and len(pdu) >= 3:
                    server_mtu = struct.unpack_from("<H", pdu, 1)[0]
                    self.mtu_size = max(23, min(512, server_mtu))
                    self._mtu_ev.set()
                elif op == ATT_OP_MTU_REQ and len(pdu) >= 3:
                    client_mtu = struct.unpack_from("<H", pdu, 1)[0]
                    self.mtu_size = max(23, min(512, client_mtu))
                    await self._send_pdu(struct.pack("<BH", ATT_OP_MTU_RSP, self.mtu_size))
                elif op == ATT_OP_WRITE_RSP:
                    self._write_rsp_ev.set()
                elif op == ATT_OP_NOTIFY and len(pdu) >= 3:
                    handle = struct.unpack_from("<H", pdu, 1)[0]
                    val = bytearray(pdu[3:])
                    if handle == self.rx_handle and self._on_notify:
                        self._on_notify(handle, val)
                elif op == ATT_OP_ERROR_RSP and len(pdu) >= 5:
                    req_op, handle, err_code = struct.unpack_from("<BHB", pdu, 1)
                    logger.warning("ATT Error: req=0x%02x handle=0x%04x err=0x%02x", req_op, handle, err_code)
                    if req_op == ATT_OP_MTU_REQ:
                        self._mtu_ev.set()
                    elif req_op == ATT_OP_WRITE_REQ:
                        self._write_rsp_ev.set()
        except asyncio.CancelledError:
            pass
        except OSError as exc:
            logger.debug("LE ATT socket closed: %s", exc)
        finally:
            self._fire_on_close()


class LinuxSppRfcommTransport(_LinuxSocketTransportMixin):
    """Direct Linux BT Classic SPP RFCOMM transport (used by Mi Band 10 / 11 in Gadgetbridge).

    Connects directly to RFCOMM channel 5 (Serial Port Profile 0x1101), performs the
    XiaomiSppPacketV1 version probe, and then streams raw XiaomiSppPacketV2 frames.
    Works without BLE advertising and without root privileges.
    """

    def __init__(self, address: str, *, channel: int = MIBAND11_SPP_RFCOMM_CHANNEL) -> None:
        self.address = address.upper()
        self.channel = channel
        self.mtu_size = 4096
        self.spp_version: bytes = b""
        self._sock: socket.socket | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._on_notify: Callable[[Any, bytearray], None] | None = None
        self.on_close: Callable[[], None] | None = None
        self._send_lock = asyncio.Lock()
        self._pending_v2_bytes = b""

    async def connect(self, timeout: float = 15.0) -> None:
        sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
        sock.settimeout(timeout)
        try:
            logger.info("Connecting BT Classic SPP RFCOMM to %s channel %d...", self.address, self.channel)
            await asyncio.to_thread(sock.connect, (self.address, self.channel))
            # Send XiaomiSppPacketV1 Version Request and read Version Response
            await asyncio.to_thread(sock.sendall, V1_VERSION_REQUEST)
            buf = bytearray()
            deadline = asyncio.get_running_loop().time() + min(5.0, timeout)
            while True:
                remaining = max(0.1, deadline - asyncio.get_running_loop().time())
                sock.settimeout(remaining)
                chunk = await asyncio.to_thread(sock.recv, 1024)
                if not chunk:
                    raise RuntimeError("RFCOMM socket closed during SPP V1 version probe")
                buf.extend(chunk)
                idx = buf.find(V1_PACKET_PREAMBLE)
                if idx != -1 and len(buf) - idx >= 11:
                    plen = struct.unpack_from("<H", buf, idx + 5)[0] - 3
                    total = idx + 11 + max(0, plen)
                    if len(buf) >= total and buf[total - 1 : total] == V1_PACKET_EPILOGUE:
                        self.spp_version = bytes(buf[idx + 10 : total - 1])
                        self._pending_v2_bytes = bytes(buf[total:])
                        break
            if not self.spp_version or self.spp_version[0] < 2:
                raise RuntimeError(f"Unsupported SPP protocol version: {self.spp_version.hex()}")
            logger.info("BT Classic SPP connected! Protocol version=%s -> switching to SPPv2", self.spp_version.hex())
            sock.setblocking(False)
            self._sock = sock
        except Exception:
            try:
                sock.close()
            except OSError:
                pass
            raise

    async def start_notify(self, _uuid: str, cb: Callable[[Any, bytearray], None]) -> None:
        self._on_notify = cb
        if self._pending_v2_bytes:
            cb(0, bytearray(self._pending_v2_bytes))
            self._pending_v2_bytes = b""
        loop = asyncio.get_running_loop()
        self._reader_task = loop.create_task(self._read_loop())

    async def write_gatt_char(self, _uuid: str, data: bytes, response: bool = False) -> None:
        assert self._sock is not None
        loop = asyncio.get_running_loop()
        async with self._send_lock:
            await loop.sock_sendall(self._sock, bytes(data))

    async def _read_loop(self) -> None:
        assert self._sock is not None
        loop = asyncio.get_running_loop()
        try:
            while self._sock is not None:
                chunk = await loop.sock_recv(self._sock, 4096)
                if not chunk:
                    logger.info("BT Classic SPP RFCOMM stream closed by peer")
                    break
                if self._on_notify:
                    self._on_notify(0, bytearray(chunk))
        except asyncio.CancelledError:
            pass
        except OSError as exc:
            logger.debug("RFCOMM socket closed: %s", exc)
        finally:
            self._fire_on_close()


class XiaomiBleV2Client:
    """Async Bleak client implementing XiaomiBleProtocolV2 + encrypted MiWear handshake."""

    def __init__(
        self,
        address: str,
        auth_key: bytes,
        *,
        adapter: str = "hci0",
        transport: str = "spp",
        rfcomm_channel: int = MIBAND11_SPP_RFCOMM_CHANNEL,
        phone_name: str = "NAS-MiBandSync",
        on_rpk_message: Callable[[RpkAppRef | None, bytes], None] | None = None,
        auto_accept_rpk: bool = False,
    ) -> None:
        if len(auth_key) != 16:
            raise ValueError("auth_key must be 16 bytes")
        self.address = address.upper()
        self.auth_key = auth_key
        self.adapter = adapter
        self.transport = transport.lower()
        self.rfcomm_channel = rfcomm_channel
        self.phone_name = phone_name
        self.on_rpk_message = on_rpk_message
        self.auto_accept_rpk = auto_accept_rpk

        self._client: Any = None
        self._decoder = V2StreamDecoder()
        self._seq = 0
        self._max_chunk = 240
        self._app_nonce = b""
        self._keys: SessionKeys | None = None
        self._authenticated = False

        self._session_ready = asyncio.Event()
        self._auth_done = asyncio.Event()
        self._auth_error: str | None = None

        self._device_info_ev = asyncio.Event()
        self._battery_ev = asyncio.Event()
        self._rpk_list_ev = asyncio.Event()
        self._rpk_launched_ev = asyncio.Event()
        self._rpk_install_ev = asyncio.Event()
        self._rpk_installed_ev = asyncio.Event()
        self._rpk_install_status: int | None = None

        self._wf_list_ev = asyncio.Event()
        self._wf_install_ev = asyncio.Event()
        self._wf_install_status: int | None = None
        self.watchfaces: list[WatchfaceInfo] = []

        self._upload_ack_ev = asyncio.Event()
        self._upload_ack: tuple[int, int, int] = (-1, 0, 2048)
        self._last_ack_seq: int = -1
        self._last_nack_seq: int = -1
        self._acked_seqs: set[int] = set()
        self._nacked_seqs: set[int] = set()
        self._ack_ev = asyncio.Event()
        self._nack_ev = asyncio.Event()
        self._nack_count: int = 0

        self._disconnected_ev = asyncio.Event()

        self._health_today_ev = asyncio.Event()
        self._health_past_ev = asyncio.Event()
        self._health_today_ids: list[ActivityFileId] = []
        self._health_past_ids: list[ActivityFileId] = []
        self._spo2_get_ev = asyncio.Event()
        self._spo2_set_ev = asyncio.Event()
        self.spo2_config: dict[str, Any] | None = None
        self._activity_assembler = ActivityChunkAssembler()
        self._activity_file_ev = asyncio.Event()
        self._activity_last_file: tuple[ActivityFileId, bytes] | None = None

        self.device_info: DeviceInfo | None = None
        self.battery_info: BatteryInfo | None = None
        self.rpk_apps: list[RpkAppRef] = []
        self._last_launched_rpk: RpkAppRef | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._tx_lock = asyncio.Lock()
        self._notif_seq: int = int(time.time()) & 0xFFFF

    @property
    def disconnected_event(self) -> asyncio.Event:
        return self._disconnected_ev

    def _spawn(self, coro: Any, label: str) -> None:
        if not self._loop:
            return
        task = self._loop.create_task(coro)

        def _done(t: asyncio.Task[Any]) -> None:
            exc = t.exception() if not t.cancelled() else None
            if exc is not None:
                logger.error("Background BLE task %s failed: %s: %s", label, type(exc).__name__, exc)

        task.add_done_callback(_done)

    def _next_seq(self) -> int:
        s = self._seq & 0xFF
        self._seq = (self._seq + 1) & 0xFF
        return s

    async def _write_raw(self, data: bytes) -> None:
        assert self._client is not None
        if isinstance(self._client, LinuxSppRfcommTransport):
            async with self._tx_lock:
                await self._client.write_gatt_char(UUID_CHAR_V2_5F, data, response=False)
            return
        mtu = getattr(self._client, "mtu_size", 247) or 247
        chunk_size = max(20, min(self._max_chunk, int(mtu) - 3))
        async with self._tx_lock:
            for i in range(0, len(data), chunk_size):
                await self._client.write_gatt_char(UUID_CHAR_V2_5F, data[i : i + chunk_size], response=False)

    async def _send_command(self, cmd_bytes: bytes, *, encrypted: bool) -> None:
        frame = encode_data_frame(
            self._next_seq(),
            CHANNEL_PROTOBUF,
            cmd_bytes,
            keys=self._keys,
            encrypted=encrypted,
        )
        await self._write_raw(frame)

    def _on_notify(self, _sender: Any, data: bytearray) -> None:
        frames = self._decoder.feed(bytes(data))
        for frame in frames:
            if frame.packet_type == PACKET_TYPE_SESSION_CONFIG:
                logger.info("V2 SessionConfig received (seq=%d, len=%d)", frame.seq, len(frame.payload))
                self._session_ready.set()
            elif frame.packet_type == PACKET_TYPE_ACK:
                logger.debug("V2 ACK seq=%d", frame.seq)
                self._last_ack_seq = frame.seq
                self._acked_seqs.add(frame.seq)
                self._ack_ev.set()
            elif frame.packet_type == PACKET_TYPE_NACK:
                self._nack_count += 1
                self._last_nack_seq = frame.seq
                self._nacked_seqs.add(frame.seq)
                self._nack_ev.set()
                logger.warning("V2 NACK seq=%d (total_nacks=%d)", frame.seq, self._nack_count)
            elif frame.packet_type == PACKET_TYPE_DATA:
                logger.debug(
                    "V2 DATA seq=%d ch=%s op=%s len=%d",
                    frame.seq,
                    frame.channel,
                    frame.data_opcode,
                    len(frame.data_body or b""),
                )
                self._handle_data_frame(frame)
                self._spawn(self._write_raw(encode_ack_frame(frame.seq)), f"ack-{frame.seq}")

    def _handle_data_frame(self, frame: DecodedV2Frame) -> None:
        body = frame.data_body or b""
        if frame.data_opcode == DATA_OPCODE_ENCRYPTED:
            if not self._keys:
                logger.warning("Encrypted V2 frame arrived before session keys ready")
                return
            body = decrypt_v2_payload(self._keys, body)

        if frame.channel == CHANNEL_ACTIVITY:
            assembled = self._activity_assembler.add_chunk(body)
            if assembled is not None:
                self._activity_last_file = assembled
                self._activity_file_ev.set()
            return

        if frame.channel != CHANNEL_PROTOBUF:
            logger.debug("V2 non-protobuf channel=%s len=%d", frame.channel, len(body))
            return

        try:
            cmd = decode_command(body)
        except (ValueError, KeyError, IndexError, struct.error) as exc:
            logger.warning("Failed to decode protobuf command: %s", exc)
            return

        logger.debug("RX Command type=%s subtype=%s status=%s raw=%s", cmd.cmd_type, cmd.subtype, cmd.status, body.hex()[:120])
        self._dispatch_command(cmd)

    def _dispatch_command(self, cmd: DecodedCommand) -> None:
        if cmd.cmd_type == CMD_TYPE_AUTH:
            if cmd.subtype == AUTH_SUBTYPE_NONCE and cmd.auth_bytes:
                dv = decode_auth_device_verify(cmd.auth_bytes)
                if not dv:
                    self._auth_error = "Band did not return DeviceVerify nonce/hmac"
                    self._auth_done.set()
                    return
                dev_nonce, dev_hmac = dv
                keys = derive_session_keys(self.auth_key, self._app_nonce, dev_nonce)
                expected = hmac.new(keys.decryption_key, dev_nonce + self._app_nonce, hashlib.sha256).digest()
                if not hmac.compare_digest(expected, dev_hmac):
                    self._auth_error = "Watch HMAC verification failed (AuthKey mismatch)"
                    self._auth_done.set()
                    return
                self._keys = keys
                enc_nonces = hmac.new(keys.encryption_key, self._app_nonce + dev_nonce, hashlib.sha256).digest()
                comp_dev = encode_companion_device(phone_name=self.phone_name)
                enc_dev = keys.encrypt_ccm(comp_dev, 0)
                step2 = encode_auth_step2_confirm(enc_nonces, enc_dev)
                logger.info("Watch HMAC verified OK! Sending Auth step 2 (AppConfirm)...")
                self._spawn(self._send_command(step2, encrypted=False), "auth-step2")
                return
            if cmd.subtype == AUTH_SUBTYPE_AUTH:
                self._authenticated = True
                logger.info("Mi Band 11 V2 encrypted authentication SUCCEEDED!")
                self._auth_done.set()
                return

        if cmd.cmd_type == CMD_TYPE_SYSTEM and cmd.system_bytes:
            if cmd.subtype == SYS_SUBTYPE_DEVICE_INFO:
                self.device_info = decode_system_device_info(cmd.system_bytes)
                self._device_info_ev.set()
                return
            if cmd.subtype == SYS_SUBTYPE_BATTERY:
                self.battery_info = decode_system_battery(cmd.system_bytes)
                self._battery_ev.set()
                return

        if cmd.cmd_type == CMD_TYPE_HEALTH:
            if cmd.subtype == HEALTH_SUBTYPE_SET_SPO2:
                self._spo2_set_ev.set()
                return
            if cmd.health_bytes is not None:
                if cmd.subtype == HEALTH_SUBTYPE_FETCH_TODAY:
                    raw_ids = decode_health_file_ids(cmd.health_bytes)
                    self._health_today_ids = [fid for b in raw_ids if (fid := ActivityFileId.from_bytes(b)).is_valid]
                    logger.info("Health FETCH_TODAY returned %d file IDs", len(self._health_today_ids))
                    self._health_today_ev.set()
                    return
                if cmd.subtype == HEALTH_SUBTYPE_FETCH_PAST:
                    raw_ids = decode_health_file_ids(cmd.health_bytes)
                    self._health_past_ids = [fid for b in raw_ids if (fid := ActivityFileId.from_bytes(b)).is_valid]
                    logger.info("Health FETCH_PAST returned %d file IDs", len(self._health_past_ids))
                    self._health_past_ev.set()
                    return
                if cmd.subtype == HEALTH_SUBTYPE_GET_SPO2:
                    self.spo2_config = decode_health_spo2(cmd.health_bytes)
                    self._spo2_get_ev.set()
                    return

        if cmd.cmd_type == CMD_TYPE_WATCHFACE and cmd.watchface_bytes is not None:
            if cmd.subtype == WF_SUBTYPE_LIST:
                self.watchfaces = decode_watchface_list(cmd.watchface_bytes)
                self._wf_list_ev.set()
                return
            if cmd.subtype == WF_SUBTYPE_INSTALL:
                self._wf_install_status = decode_watchface_install_status(cmd.watchface_bytes)
                self._wf_install_ev.set()
                return

        if cmd.cmd_type == CMD_TYPE_DATA_UPLOAD and cmd.data_upload_bytes is not None:
            if cmd.subtype == UPLOAD_SUBTYPE_START:
                self._upload_ack = decode_data_upload_ack(cmd.data_upload_bytes)
                logger.info("DataUpload ACK: errno=%d resume=%d chunk=%d", *self._upload_ack)
                self._upload_ack_ev.set()
                return

        if cmd.cmd_type == CMD_TYPE_RPK and cmd.rpk_bytes:
            if cmd.subtype == RPK_SUBTYPE_LIST:
                self.rpk_apps = decode_rpk_list(cmd.rpk_bytes)
                self._rpk_list_ev.set()
                return
            if cmd.subtype == RPK_SUBTYPE_INSTALL:
                self._rpk_install_status = decode_rpk_install_status(cmd.rpk_bytes)
                logger.info("RPK install status=%s", self._rpk_install_status)
                self._rpk_install_ev.set()
                return
            if cmd.subtype == RPK_SUBTYPE_INSTALLED:
                logger.info("RPK install COMPLETE notification from band!")
                self._rpk_installed_ev.set()
                return
            if cmd.subtype == RPK_SUBTYPE_LAUNCHED:
                ref = decode_rpk_launched(cmd.rpk_bytes)
                self._last_launched_rpk = ref
                self._rpk_launched_ev.set()
                if self.auto_accept_rpk and ref is not None:
                    logger.info(
                        "Band asked phone-app status for %s -> replying SYNC_PHONE_APP_STATUS(CONNECTED)",
                        ref.app_id,
                    )
                    self._spawn(
                        self._send_command(encode_rpk_sync_status(ref, status=1), encrypted=True),
                        f"rpk-connected-{ref.app_id}",
                    )
                return
            if cmd.subtype in (RPK_SUBTYPE_MESSAGE, RPK_SUBTYPE_WEAR_MESSAGE):
                ref, payload = decode_rpk_message(cmd.rpk_bytes)
                logger.info(
                    "RX RPK message (subtype=%s) from %s (%d bytes): %s",
                    cmd.subtype,
                    ref.app_id if ref else "?",
                    len(payload),
                    payload.decode("utf-8", errors="replace")[:160],
                )
                if self.on_rpk_message:
                    self.on_rpk_message(ref, payload)
                return

    async def connect_and_authenticate(self, timeout: float = 15.0) -> None:
        self._loop = asyncio.get_running_loop()

        if self.transport == "spp" and os.name == "posix" and hasattr(socket, "AF_BLUETOOTH"):
            spp = LinuxSppRfcommTransport(self.address, channel=self.rfcomm_channel)
            spp.on_close = self._disconnected_ev.set
            self._client = spp
            await self._client.connect(timeout=timeout)
        else:
            from bleak import BleakClient, BleakScanner

            logger.info("Scanning for Mi Band 11 (%s) on %s (timeout=%.0fs)...", self.address, self.adapter, timeout)
            dev = await BleakScanner.find_device_by_address(self.address, adapter=self.adapter, timeout=timeout)
            if dev is None:
                raise RuntimeError(f"Device {self.address} did not advertise within {timeout:.0f}s")
            logger.info("Found %s (%s), connecting over pure BLE ATT...", dev.address, dev.name)

            if os.name == "posix" and hasattr(socket, "AF_BLUETOOTH"):
                le_transport = LinuxLeAttTransport(self.address)
                le_transport.on_close = self._disconnected_ev.set
                self._client = le_transport
                await self._client.connect(timeout=min(15.0, timeout))
            else:
                self._client = BleakClient(
                    dev,
                    adapter=self.adapter,
                    timeout=min(15.0, timeout),
                    disconnected_callback=lambda _c: self._disconnected_ev.set(),
                )
                await self._client.connect()

        await self._client.start_notify(UUID_CHAR_V2_5E, self._on_notify)

        # 1. Start V2 session config
        await self._write_raw(encode_session_config_start(seq=0))
        await asyncio.wait_for(self._session_ready.wait(), timeout=8.0)

        # 2. Send Auth step 1 (AppVerify nonce)
        self._app_nonce = os.urandom(16)
        await self._send_command(encode_auth_step1_nonce(self._app_nonce), encrypted=False)
        await asyncio.wait_for(self._auth_done.wait(), timeout=10.0)
        if self._auth_error or not self._authenticated:
            raise RuntimeError(self._auth_error or "Mi Band 11 authentication failed")

    async def disconnect(self) -> None:
        if self._client is not None:
            try:
                await self._client.disconnect()
            except BLE_TRANSPORT_ERRORS as exc:
                logger.debug("Client disconnect ignored error: %s", exc)
            self._client = None

    async def fetch_device_info(self, timeout: float = 6.0) -> DeviceInfo | None:
        self._device_info_ev.clear()
        await self._send_command(encode_command(CMD_TYPE_SYSTEM, SYS_SUBTYPE_DEVICE_INFO), encrypted=True)
        try:
            await asyncio.wait_for(self._device_info_ev.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            pass
        return self.device_info

    async def fetch_battery(self, timeout: float = 6.0) -> BatteryInfo | None:
        self._battery_ev.clear()
        await self._send_command(encode_command(CMD_TYPE_SYSTEM, SYS_SUBTYPE_BATTERY), encrypted=True)
        try:
            await asyncio.wait_for(self._battery_ev.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            pass
        return self.battery_info

    async def get_spo2_config(self, timeout: float = 6.0) -> dict[str, Any] | None:
        self._spo2_get_ev.clear()
        self.spo2_config = None
        await self._send_command(encode_health_get_spo2(), encrypted=True)
        try:
            await asyncio.wait_for(self._spo2_get_ev.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            pass
        return self.spo2_config

    async def set_spo2_mode(self, mode: int, *, interval: int = 0, timeout: float = 6.0) -> bool:
        self._spo2_set_ev.clear()
        await self._send_command(encode_health_set_spo2(mode, interval=interval), encrypted=True)
        try:
            await asyncio.wait_for(self._spo2_set_ev.wait(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            return False

    async def fetch_rpk_list(self, timeout: float = 6.0) -> list[RpkAppRef]:
        self._rpk_list_ev.clear()
        await self._send_command(encode_rpk_list_request(), encrypted=True)
        try:
            await asyncio.wait_for(self._rpk_list_ev.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            pass
        return self.rpk_apps

    async def sync_calendar_events(self, events: list[BandCalendarEvent]) -> None:
        await self._send_command(encode_calendar_sync(events), encrypted=True)

    async def set_notification_screen_on(self, enabled: bool = True) -> None:
        await self._send_command(encode_notification_screen_on(enabled), encrypted=True)

    async def send_notification(
        self,
        title: str,
        body: str,
        *,
        app_name: str = "个人中枢",
        package: str = "nodomain.freeyourgadget.gadgetbridge",
        notif_id: int | None = None,
        tz: Any = None,
    ) -> int:
        """Push a native MiWear notification + vibration directly to the band."""
        if notif_id is None:
            self._notif_seq = (self._notif_seq + 1) & 0x7FFFFFFF
            nid = self._notif_seq
        else:
            nid = int(notif_id) & 0x7FFFFFFF
        now_dt = datetime.now(tz) if tz is not None else datetime.now()
        ts_str = now_dt.strftime("%Y%m%dT%H%M%S")
        cmd = encode_notification_push(
            title,
            body,
            app_name=app_name,
            package=package,
            notif_id=nid,
            timestamp=ts_str,
        )
        await self._send_command(cmd, encrypted=True)
        logger.info("Sent native wrist notification #%d [%s] %s", nid, app_name, title)
        return nid

    async def send_rpk_json(
        self,
        package_id: str,
        payload_obj: Any,
        timeout: float = 8.0,
        *,
        end_session: bool = True,
    ) -> bool:
        apps = self.rpk_apps or await self.fetch_rpk_list(timeout=timeout)
        target = next((a for a in apps if a.app_id == package_id), None)
        if not target:
            logger.warning("RPK %s not found on band (installed: %s)", package_id, [a.app_id for a in apps])
            return False
        self._rpk_launched_ev.clear()
        await self._send_command(encode_rpk_launch(target, package_id), encrypted=True)
        try:
            await asyncio.wait_for(self._rpk_launched_ev.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning("Timed out waiting for RPK %s launch confirmation", package_id)
            return False
        ref = self._last_launched_rpk or target
        raw = json.dumps(payload_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        await self._send_command(encode_rpk_message(ref, raw), encrypted=True)
        if end_session:
            await asyncio.sleep(0.3)
            await self._send_command(encode_rpk_session_end(ref), encrypted=True)
        return True

    async def reply_rpk_json(self, ref: RpkAppRef, payload_obj: Any) -> None:
        raw = json.dumps(payload_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        await self._send_command(encode_rpk_message(ref, raw), encrypted=True)

    async def sync_rpk_status(self, package_id: str, *, connected: bool = True) -> bool:
        apps = self.rpk_apps or await self.fetch_rpk_list()
        target = next((a for a in apps if a.app_id == package_id), None)
        if not target:
            return False
        await self._send_command(encode_rpk_sync_status(target, status=1 if connected else 2), encrypted=True)
        return True

    async def launch_rpk(self, package_id: str) -> bool:
        """Send RPK_LAUNCH to wake a QuickApp on the band for a brief sync session."""
        apps = self.rpk_apps or await self.fetch_rpk_list()
        target = next((a for a in apps if a.app_id == package_id), None)
        if not target:
            return False
        await self._send_command(encode_rpk_launch(target, package_id), encrypted=True)
        return True

    async def fetch_watchface_list(self, timeout: float = 6.0) -> list[WatchfaceInfo]:
        self._wf_list_ev.clear()
        await self._send_command(encode_watchface_list_request(), encrypted=True)
        try:
            await asyncio.wait_for(self._wf_list_ev.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            pass
        return self.watchfaces

    async def delete_watchface(self, wf_id: str) -> None:
        from .xiaomi_proto import WF_SUBTYPE_DELETE, pb_string

        await self._send_command(
            encode_command(CMD_TYPE_WATCHFACE, WF_SUBTYPE_DELETE, watchface=pb_string(2, wf_id)),
            encrypted=True,
        )
        await asyncio.sleep(0.4)

    async def _upload_data_bytes(self, upload_type: int, raw_bytes: bytes, timeout: float = 30.0) -> None:
        """Exact port of XiaomiDataUploadService.requestUpload + doUpload over CHANNEL_DATA (2)."""
        md5_bytes = hashlib.md5(raw_bytes).digest()
        self._upload_ack_ev.clear()
        await self._send_command(
            encode_data_upload_request(upload_type, md5_bytes, len(raw_bytes)),
            encrypted=True,
        )
        ack_req_task = asyncio.create_task(self._upload_ack_ev.wait())
        disc_req_task = asyncio.create_task(self._disconnected_ev.wait())
        try:
            done_req, pending_req = await asyncio.wait(
                {ack_req_task, disc_req_task},
                timeout=10.0,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for t in pending_req:
                t.cancel()
            if pending_req:
                await asyncio.gather(*pending_req, return_exceptions=True)
            if disc_req_task in done_req:
                raise RuntimeError("Link disconnected while waiting for data upload ACK")
            if ack_req_task not in done_req:
                raise asyncio.TimeoutError("Timed out waiting for data upload ACK")
        finally:
            rem_req = [t for t in (ack_req_task, disc_req_task) if not t.done()]
            for t in rem_req:
                t.cancel()
            if rem_req:
                await asyncio.gather(*rem_req, return_exceptions=True)

        errno_val, resume_pos, chunk_size = self._upload_ack
        if errno_val != 0:
            raise RuntimeError(f"Band rejected data upload: errno={errno_val}")
        chunk_size = max(128, int(chunk_size or 2048))
        resume_pos = max(0, min(len(raw_bytes), int(resume_pos)))

        body = bytes([0, upload_type & 0xFF]) + md5_bytes + struct.pack("<I", len(raw_bytes)) + raw_bytes[resume_pos:]
        payload = body + struct.pack("<I", zlib.crc32(body) & 0xFFFFFFFF)
        part_size = max(64, chunk_size - 4)
        total_parts = (len(payload) + part_size - 1) // part_size
        logger.info("Uploading %d bytes (%d parts, chunk=%d) on CHANNEL_DATA...", len(payload), total_parts, chunk_size)

        for idx in range(total_parts):
            part_num = idx + 1
            chunk_body = payload[idx * part_size : (idx + 1) * part_size]
            chunk = struct.pack("<HH", total_parts, part_num) + chunk_body
            ack_ok = False
            max_attempts = 3
            loop = asyncio.get_running_loop()
            for attempt in range(1, max_attempts + 1):
                if self._disconnected_ev.is_set():
                    raise RuntimeError(f"Link disconnected during upload part {part_num}/{total_parts}")
                seq = self._next_seq()
                frame = encode_data_frame(seq, CHANNEL_DATA, chunk, encrypted=False)
                self._acked_seqs.discard(seq)
                self._nacked_seqs.discard(seq)
                self._ack_ev.clear()
                self._nack_ev.clear()
                await self._write_raw(frame)

                deadline = loop.time() + min(10.0, timeout)
                while True:
                    if self._disconnected_ev.is_set():
                        raise RuntimeError(f"Link disconnected waiting ACK for upload part {part_num}/{total_parts}")
                    if seq in self._acked_seqs:
                        self._acked_seqs.discard(seq)
                        ack_ok = True
                        break
                    if seq in self._nacked_seqs:
                        self._nacked_seqs.discard(seq)
                        logger.warning(
                            "Upload part %d/%d NACKed (seq=%d, attempt %d/%d); retransmitting",
                            part_num,
                            total_parts,
                            seq,
                            attempt,
                            max_attempts,
                        )
                        break
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        logger.warning(
                            "Timed out waiting ACK on upload part %d/%d (seq=%d, last_ack=%d, attempt %d/%d)",
                            part_num,
                            total_parts,
                            seq,
                            self._last_ack_seq,
                            attempt,
                            max_attempts,
                        )
                        break
                    ack_task = asyncio.create_task(self._ack_ev.wait())
                    nack_task = asyncio.create_task(self._nack_ev.wait())
                    disc_task = asyncio.create_task(self._disconnected_ev.wait())
                    try:
                        done, pending = await asyncio.wait(
                            {ack_task, nack_task, disc_task},
                            timeout=remaining,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        for t in pending:
                            t.cancel()
                        if pending:
                            await asyncio.gather(*pending, return_exceptions=True)
                        if not done:
                            logger.warning(
                                "Timed out waiting ACK on upload part %d/%d (seq=%d, attempt %d/%d)",
                                part_num,
                                total_parts,
                                seq,
                                attempt,
                                max_attempts,
                            )
                            break
                        if disc_task in done:
                            raise RuntimeError(f"Link disconnected waiting ACK for upload part {part_num}/{total_parts}")
                        if ack_task in done:
                            self._ack_ev.clear()
                        if nack_task in done:
                            self._nack_ev.clear()
                    finally:
                        rem = [t for t in (ack_task, nack_task, disc_task) if not t.done()]
                        for t in rem:
                            t.cancel()
                        if rem:
                            await asyncio.gather(*rem, return_exceptions=True)
                if ack_ok:
                    break
            if not ack_ok:
                raise RuntimeError(f"Failed to upload part {part_num}/{total_parts} after {max_attempts} attempts")

    async def install_rpk(self, rpk_path: Path, timeout: float = 45.0) -> dict[str, Any]:
        """Install or upgrade a Vela .rpk directly onto Mi Band 11 over BT Classic SPP."""
        raw_bytes = Path(rpk_path).read_bytes()
        with zipfile.ZipFile(rpk_path, "r") as zf:
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        app_id = str(manifest["package"])
        version_code = int(manifest.get("versionCode") or 1)
        version_name = str(manifest.get("versionName") or "")

        logger.info("Installing RPK %s v%s (code=%d, %d bytes)...", app_id, version_name, version_code, len(raw_bytes))
        self._rpk_install_ev.clear()
        self._rpk_installed_ev.clear()
        self._rpk_install_status = None
        await self._send_command(encode_rpk_install(app_id, version_code, len(raw_bytes)), encrypted=True)
        await asyncio.wait_for(self._rpk_install_ev.wait(), timeout=10.0)
        if self._rpk_install_status not in (0, None):
            raise RuntimeError(f"Band rejected RPK install request: status={self._rpk_install_status}")

        await self._upload_data_bytes(UPLOAD_TYPE_RPK, raw_bytes, timeout=timeout)
        try:
            await asyncio.wait_for(self._rpk_installed_ev.wait(), timeout=15.0)
        except asyncio.TimeoutError:
            logger.info("Did not get explicit RPK_INSTALLED event within 15s, verifying via RPK list...")
        apps = await self.fetch_rpk_list(timeout=8.0)
        installed = any(a.app_id == app_id for a in apps)
        return {
            "ok": installed,
            "package": app_id,
            "versionName": version_name,
            "versionCode": version_code,
            "size": len(raw_bytes),
            "installedApps": [{"id": a.app_id, "name": a.name} for a in apps],
        }

    async def install_watchface(
        self,
        face_path: Path,
        *,
        activate: bool = False,
        timeout: float = 45.0,
    ) -> dict[str, Any]:
        """Install a WatchFace V2 (.face/.bin) directly onto Mi Band 11 over BT Classic SPP.

        Never deletes existing watchfaces. By default `activate=False` so user can preview/select
        safely from the band's watchface list without disrupting the current face.
        """
        raw_bytes = Path(face_path).read_bytes()
        if len(raw_bytes) < 0xA8 or raw_bytes[:2] != b"\x5a\xa5":
            raise ValueError("Not a WatchFace V2 (0x5A 0xA5) file")
        wf_id = raw_bytes[0x28:0x68].split(b"\x00", 1)[0].decode("ascii", errors="strict")
        wf_name = raw_bytes[0x68:0xA8].split(b"\x00", 1)[0].decode("utf-8", errors="replace")
        if not wf_id.isdigit():
            raise ValueError(f"Invalid watchface numeric ID: {wf_id!r}")

        logger.info("Requesting watchface install: id=%s name=%s (%d bytes)...", wf_id, wf_name, len(raw_bytes))
        self._wf_install_ev.clear()
        self._wf_install_status = None
        await self._send_command(encode_watchface_install(wf_id, len(raw_bytes)), encrypted=True)
        await asyncio.wait_for(self._wf_install_ev.wait(), timeout=10.0)
        if self._wf_install_status not in (0, 2):
            raise RuntimeError(f"Band rejected watchface install: status={self._wf_install_status}")

        if self._wf_install_status == 0:
            await self._upload_data_bytes(UPLOAD_TYPE_WATCHFACE, raw_bytes, timeout=timeout)
            await asyncio.sleep(1.5)

        if activate:
            await self._send_command(encode_watchface_set(wf_id), encrypted=True)
            await asyncio.sleep(0.5)

        wfs = await self.fetch_watchface_list(timeout=8.0)
        installed = any(w.wf_id == wf_id for w in wfs)
        return {
            "ok": installed,
            "wf_id": wf_id,
            "name": wf_name,
            "installStatus": self._wf_install_status,
            "activated": activate,
            "size": len(raw_bytes),
            "watchfaces": [{"id": w.wf_id, "name": w.name, "active": w.active} for w in wfs],
        }

    async def fetch_activity_files(
        self,
        *,
        raw_bin_dir: Path | None = None,
        ack_on_device: bool = False,
        ack_archived: bool = False,
        max_pages: int = 6,
        file_timeout: float = 8.0,
        skip_existing_past: bool = False,
        past_immutable_age_sec: int = 7200,
    ) -> list[tuple[ActivityFileId, bytes]]:
        """Fetch today + past activity/sleep/vitals files over encrypted channel 5.

        Mi Band 11 caps each FETCH_TODAY and FETCH_PAST response to at most 10 un-acked
        file IDs. When `ack_archived=True` (with `raw_bin_dir` set), older files that are
        already safely persisted on NAS disk are acknowledged via FETCH_ACK so the band's
        10-slot sync window slides forward instead of deadlocking on old chunks, while
        keeping the current live (<20 min) DAILY/DETAILS chunk un-acked.
        """
        if raw_bin_dir is not None:
            raw_bin_dir.mkdir(parents=True, exist_ok=True)

        results: list[tuple[ActivityFileId, bytes]] = []
        downloaded_raws: set[bytes] = set()
        acked_raws: set[bytes] = set()
        total_pages = max(1, int(max_pages)) if ack_archived else 1

        for page in range(1, total_pages + 1):
            self._health_today_ev.clear()
            self._health_today_ids = []
            await self._send_command(encode_health_fetch_today(mode=0), encrypted=True)
            try:
                await asyncio.wait_for(self._health_today_ev.wait(), timeout=file_timeout)
            except asyncio.TimeoutError:
                logger.warning("Timed out waiting for Health FETCH_TODAY response")

            self._health_past_ev.clear()
            self._health_past_ids = []
            await self._send_command(encode_health_fetch_past(), encrypted=True)
            try:
                await asyncio.wait_for(self._health_past_ev.wait(), timeout=file_timeout)
            except asyncio.TimeoutError:
                logger.warning("Timed out waiting for Health FETCH_PAST response")

            today_ids = list(self._health_today_ids)
            past_ids = list(self._health_past_ids)
            today_raw_ids = {f.raw for f in today_ids}
            today_full = len(today_ids) >= 10
            past_full = len(past_ids) >= 10

            # Among FETCH_TODAY DailyDetails (ftype=0, subtype=0), keep the 2 newest live segments
            # from skipping and keep the single newest (<20m) chunk un-acked so live minutes finish writing.
            today_dd = sorted(
                [f for f in today_ids if f.file_type == 0 and f.subtype == 0 and f.detail_type == 0],
                key=lambda f: f.ts_sec,
            )
            recent_today_dd_raws = {f.raw for f in today_dd[-2:]}
            newest_live_dd_raw = today_dd[-1].raw if today_dd else None
            now_sec = int(time.time())

            def _is_safe_to_ack(
                fid: ActivityFileId,
                *,
                _now_sec: int = now_sec,
                _today_raw_ids: set[bytes] = today_raw_ids,
                _newest_live_dd_raw: bytes | None = newest_live_dd_raw,
                _today_full: bool = today_full,
            ) -> bool:
                if fid.raw in acked_raws or fid.ts_sec <= 0:
                    return False
                age = _now_sec - fid.ts_sec
                if fid.raw not in _today_raw_ids:
                    return age >= 1800
                if fid.raw == _newest_live_dd_raw:
                    # Only ACK the newest returned chunk when the 10-slot window is saturated
                    # and even this chunk is already >= 20 min old (newer chunks trapped behind it).
                    return _today_full and age >= 1200
                return age >= (1200 if _today_full else 1800)

            seen: set[bytes] = set()
            queue: list[ActivityFileId] = []
            pending_archived_acks: list[ActivityFileId] = []
            skipped_archived = 0
            for fid in today_ids + past_ids:
                if fid.raw in seen:
                    continue
                seen.add(fid.raw)
                if fid.raw in downloaded_raws:
                    if ack_archived and raw_bin_dir is not None and _is_safe_to_ack(fid):
                        archived = raw_bin_dir / fid.filename
                        if archived.is_file() and archived.stat().st_size > 0:
                            pending_archived_acks.append(fid)
                    continue

                is_immutable_past = (
                    fid.raw not in today_raw_ids
                    and fid.ts_sec > 0
                    and (now_sec - fid.ts_sec) >= past_immutable_age_sec
                )
                is_immutable_old_today_dd = (
                    fid.raw in today_raw_ids
                    and fid.file_type == 0
                    and fid.subtype == 0
                    and fid.detail_type == 0
                    and fid.raw not in recent_today_dd_raws
                    and fid.ts_sec > 0
                    and (now_sec - fid.ts_sec) >= 3600
                )
                if skip_existing_past and raw_bin_dir is not None and (is_immutable_past or is_immutable_old_today_dd):
                    archived = raw_bin_dir / fid.filename
                    try:
                        if archived.is_file() and archived.stat().st_size > 0:
                            skipped_archived += 1
                            if ack_archived and _is_safe_to_ack(fid):
                                pending_archived_acks.append(fid)
                            continue
                    except OSError:
                        pass
                queue.append(fid)
            queue.sort(key=lambda f: (f.ts_sec, f.file_type, f.subtype, f.detail_type, f.version))

            logger.info(
                "Fetching %d activity files from Mi Band 11 (page %d, skipped %d archived immutable files)...",
                len(queue),
                page,
                skipped_archived,
            )

            page_acked = 0
            for fid in pending_archived_acks:
                await self._send_command(encode_health_ack_file(fid.raw), encrypted=True)
                acked_raws.add(fid.raw)
                page_acked += 1
                await asyncio.sleep(0.05)

            for idx, fid in enumerate(queue, start=1):
                self._activity_assembler.reset()
                self._activity_last_file = None
                self._activity_file_ev.clear()
                logger.debug("[%d/%d] Requesting %s", idx, len(queue), fid.label)
                await self._send_command(encode_health_request_file(fid.raw), encrypted=True)
                try:
                    await asyncio.wait_for(self._activity_file_ev.wait(), timeout=file_timeout)
                except asyncio.TimeoutError:
                    logger.warning("Timed out waiting for activity file %s", fid.label)
                    continue
                item = self._activity_last_file
                if item is None:
                    continue
                rx_fid, data = item
                downloaded_raws.add(rx_fid.raw)
                persisted = False
                if raw_bin_dir is not None and data:
                    save_raw_activity_bin(raw_bin_dir, rx_fid, data)
                    persisted = True
                if ack_on_device or (ack_archived and persisted and _is_safe_to_ack(rx_fid)):
                    await self._send_command(encode_health_ack_file(rx_fid.raw), encrypted=True)
                    acked_raws.add(rx_fid.raw)
                    page_acked += 1
                    await asyncio.sleep(0.05)
                results.append((rx_fid, data))

            if page_acked > 0:
                logger.info(
                    "Health sync page %d: ACKed %d archived files (today_ids=%d past_ids=%d)",
                    page,
                    page_acked,
                    len(today_ids),
                    len(past_ids),
                )
            if not ack_archived or page_acked == 0 or (not today_full and not past_full):
                break
            await asyncio.sleep(0.25)

        return results
