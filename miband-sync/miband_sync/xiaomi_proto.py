"""Zero-dependency Protobuf2 wire encoder/decoder for Xiaomi MiWear commands.

Field numbers verified directly against Gadgetbridge 2026.11.1 proto definitions:
- xiaomi.proto
- xiaomi/wear_account.proto
- xiaomi/wear_system.proto
- xiaomi/wear_calendar.proto
- xiaomi/wear_thirdparty_app.proto

Note: Xiaomi requires Proto2 wire semantics (explicitly serializing default 0/false values).
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Any


# ---- Low-level Protobuf2 wire primitives ----

WIRE_VARINT = 0
WIRE_64BIT = 1
WIRE_LEN = 2
WIRE_32BIT = 5


def _encode_varint(value: int) -> bytes:
    if value < 0:
        value &= (1 << 64) - 1
    out = bytearray()
    while True:
        b = value & 0x7F
        value >>= 7
        if value:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _decode_varint(buf: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while pos < len(buf):
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7
    raise ValueError("Truncated varint in protobuf message")


def pb_varint(field_num: int, value: int) -> bytes:
    return _encode_varint((field_num << 3) | WIRE_VARINT) + _encode_varint(int(value))


def pb_bool(field_num: int, value: bool) -> bytes:
    return pb_varint(field_num, 1 if value else 0)


def pb_float(field_num: int, value: float) -> bytes:
    return _encode_varint((field_num << 3) | WIRE_32BIT) + struct.pack("<f", float(value))


def pb_bytes(field_num: int, data: bytes) -> bytes:
    return _encode_varint((field_num << 3) | WIRE_LEN) + _encode_varint(len(data)) + data


def pb_string(field_num: int, text: str) -> bytes:
    return pb_bytes(field_num, text.encode("utf-8"))


def parse_fields(buf: bytes) -> list[tuple[int, int, Any]]:
    """Decode raw protobuf wire fields into list of (field_num, wire_type, value)."""
    pos = 0
    out: list[tuple[int, int, Any]] = []
    n = len(buf)
    while pos < n:
        tag, pos = _decode_varint(buf, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if wire_type == WIRE_VARINT:
            val, pos = _decode_varint(buf, pos)
            out.append((field_num, wire_type, val))
        elif wire_type == WIRE_64BIT:
            val = buf[pos : pos + 8]
            if len(val) < 8:
                raise ValueError("Truncated 64-bit field")
            pos += 8
            out.append((field_num, wire_type, val))
        elif wire_type == WIRE_LEN:
            length, pos = _decode_varint(buf, pos)
            val = buf[pos : pos + length]
            if len(val) < length:
                raise ValueError("Truncated length-delimited field")
            pos += length
            out.append((field_num, wire_type, val))
        elif wire_type == WIRE_32BIT:
            val = buf[pos : pos + 4]
            if len(val) < 4:
                raise ValueError("Truncated 32-bit field")
            pos += 4
            out.append((field_num, wire_type, val))
        else:
            raise ValueError(f"Unsupported protobuf wire type {wire_type}")
    return out


def fields_dict(buf: bytes) -> dict[int, list[tuple[int, Any]]]:
    res: dict[int, list[tuple[int, Any]]] = {}
    for fnum, wtype, val in parse_fields(buf):
        res.setdefault(fnum, []).append((wtype, val))
    return res


def _first_varint(fmap: dict[int, list[tuple[int, Any]]], fnum: int) -> int | None:
    vals = fmap.get(fnum)
    if not vals:
        return None
    return int(vals[-1][1])


def _first_bytes(fmap: dict[int, list[tuple[int, Any]]], fnum: int) -> bytes | None:
    vals = fmap.get(fnum)
    if not vals:
        return None
    v = vals[-1][1]
    return v if isinstance(v, (bytes, bytearray)) else None


def _first_str(fmap: dict[int, list[tuple[int, Any]]], fnum: int) -> str | None:
    b = _first_bytes(fmap, fnum)
    return b.decode("utf-8", errors="replace") if b is not None else None


# ---- Top-level Command (xiaomi.proto) ----

CMD_TYPE_AUTH = 1
CMD_TYPE_SYSTEM = 2
CMD_TYPE_WATCHFACE = 4
CMD_TYPE_NOTIFICATION = 7
CMD_TYPE_HEALTH = 8
CMD_TYPE_CALENDAR = 12
CMD_TYPE_RPK = 20
CMD_TYPE_DATA_UPLOAD = 22

NOTIF_SUBTYPE_SEND = 0
NOTIF_SUBTYPE_GET_SCREEN_ON = 6
NOTIF_SUBTYPE_SCREEN_ON = 7

AUTH_SUBTYPE_NONCE = 26
AUTH_SUBTYPE_AUTH = 27

SYS_SUBTYPE_BATTERY = 1
SYS_SUBTYPE_DEVICE_INFO = 2
SYS_SUBTYPE_DEVICE_STATE_GET = 78

WF_SUBTYPE_LIST = 0
WF_SUBTYPE_SET = 1
WF_SUBTYPE_DELETE = 2
WF_SUBTYPE_INSTALL = 4

CAL_SUBTYPE_SET = 1

HEALTH_SUBTYPE_FETCH_TODAY = 1
HEALTH_SUBTYPE_FETCH_PAST = 2
HEALTH_SUBTYPE_FETCH_REQUEST = 3
HEALTH_SUBTYPE_FETCH_ACK = 5
HEALTH_SUBTYPE_GET_SPO2 = 8
HEALTH_SUBTYPE_SET_SPO2 = 9

SPO2_MODE_OFF = 0
SPO2_MODE_SLEEP_ONLY = 1
SPO2_MODE_ALL_DAY = 2

RPK_SUBTYPE_LIST = 0
RPK_SUBTYPE_INSTALL = 1
RPK_SUBTYPE_INSTALLED = 2
RPK_SUBTYPE_DELETE = 3
RPK_SUBTYPE_LAUNCH = 4
RPK_SUBTYPE_LAUNCHED = 6  # REQUEST_PHONE_APP_STATUS (band -> host)
RPK_SUBTYPE_SYNC_STATUS = 7  # SYNC_PHONE_APP_STATUS (host -> band, 1=CONNECTED, 2=DISCONNECTED)
RPK_SUBTYPE_SESSION_END = 7
RPK_SUBTYPE_MESSAGE = 8  # SEND_PHONE_MESSAGE (host -> band)
RPK_SUBTYPE_WEAR_MESSAGE = 9  # SEND_WEAR_MESSAGE (band -> host)

UPLOAD_SUBTYPE_START = 0
UPLOAD_TYPE_WATCHFACE = 16
UPLOAD_TYPE_FIRMWARE = 32
UPLOAD_TYPE_RPK = 64


def encode_command(
    cmd_type: int,
    subtype: int | None = None,
    *,
    auth: bytes | None = None,
    system: bytes | None = None,
    watchface: bytes | None = None,
    notification: bytes | None = None,
    health: bytes | None = None,
    calendar: bytes | None = None,
    rpk: bytes | None = None,
    data_upload: bytes | None = None,
) -> bytes:
    parts = [pb_varint(1, cmd_type)]
    if subtype is not None:
        parts.append(pb_varint(2, subtype))
    if auth is not None:
        parts.append(pb_bytes(3, auth))
    if system is not None:
        parts.append(pb_bytes(4, system))
    if watchface is not None:
        parts.append(pb_bytes(6, watchface))
    if notification is not None:
        parts.append(pb_bytes(9, notification))
    if health is not None:
        parts.append(pb_bytes(10, health))
    if calendar is not None:
        parts.append(pb_bytes(14, calendar))
    if rpk is not None:
        parts.append(pb_bytes(22, rpk))
    if data_upload is not None:
        parts.append(pb_bytes(24, data_upload))
    return b"".join(parts)


@dataclass(frozen=True)
class DecodedCommand:
    cmd_type: int
    subtype: int | None
    status: int | None
    raw_fields: dict[int, list[tuple[int, Any]]]

    @property
    def auth_bytes(self) -> bytes | None:
        return _first_bytes(self.raw_fields, 3)

    @property
    def system_bytes(self) -> bytes | None:
        return _first_bytes(self.raw_fields, 4)

    @property
    def watchface_bytes(self) -> bytes | None:
        return _first_bytes(self.raw_fields, 6)

    @property
    def notification_bytes(self) -> bytes | None:
        return _first_bytes(self.raw_fields, 9)

    @property
    def health_bytes(self) -> bytes | None:
        return _first_bytes(self.raw_fields, 10)

    @property
    def calendar_bytes(self) -> bytes | None:
        return _first_bytes(self.raw_fields, 14)

    @property
    def rpk_bytes(self) -> bytes | None:
        return _first_bytes(self.raw_fields, 22)

    @property
    def data_upload_bytes(self) -> bytes | None:
        return _first_bytes(self.raw_fields, 24)


def decode_command(payload: bytes) -> DecodedCommand:
    fmap = fields_dict(payload)
    return DecodedCommand(
        cmd_type=_first_varint(fmap, 1) or 0,
        subtype=_first_varint(fmap, 2),
        status=_first_varint(fmap, 100),
        raw_fields=fmap,
    )


# ---- Auth (wear_account.proto) ----

def encode_auth_step1_nonce(app_nonce: bytes, device_id: str = "") -> bytes:
    # Auth.AppVerify { required bytes nonce = 1; optional string deviceId = 2; }
    app_verify = pb_bytes(1, app_nonce)
    if device_id:
        app_verify += pb_string(2, device_id)
    # Account { optional Auth.AppVerify appVerify = 30; }
    account = pb_bytes(30, app_verify)
    return encode_command(CMD_TYPE_AUTH, AUTH_SUBTYPE_NONCE, auth=account)


def decode_auth_device_verify(auth_bytes: bytes) -> tuple[bytes, bytes] | None:
    """Return (device_nonce, device_hmac) from Account.deviceVerify (field 31)."""
    acc = fields_dict(auth_bytes)
    dv_raw = _first_bytes(acc, 31)
    if not dv_raw:
        return None
    dv = fields_dict(dv_raw)
    nonce = _first_bytes(dv, 1)
    mac = _first_bytes(dv, 2)
    if not nonce or not mac:
        return None
    return nonce, mac


def encode_companion_device(
    phone_name: str = "NAS-trim012b",
    phone_api_level: float = 34.0,
    region: str = "CN",
) -> bytes:
    # CompanionDevice: unknown1=0 (1), phoneApiLevel (2 float), phoneName (3), unknown3=224 (4), region (5)
    return (
        pb_varint(1, 0)
        + pb_float(2, phone_api_level)
        + pb_string(3, phone_name)
        + pb_varint(4, 224)
        + pb_string(5, region)
    )


def encode_auth_step2_confirm(encrypted_nonces: bytes, encrypted_device_info: bytes) -> bytes:
    # Auth.AppConfirm { required bytes encryptedNonces = 1; required bytes encryptedDeviceInfo = 2; }
    app_confirm = pb_bytes(1, encrypted_nonces) + pb_bytes(2, encrypted_device_info)
    # Account { optional Auth.AppConfirm appConfirm = 32; }
    account = pb_bytes(32, app_confirm)
    return encode_command(CMD_TYPE_AUTH, AUTH_SUBTYPE_AUTH, auth=account)


# ---- System: DeviceInfo & Battery (wear_system.proto) ----

@dataclass(frozen=True)
class DeviceInfo:
    serial_number: str
    firmware: str
    model: str


@dataclass(frozen=True)
class BatteryInfo:
    level: int | None
    state: int | None


def decode_system_device_info(system_bytes: bytes) -> DeviceInfo | None:
    sys_f = fields_dict(system_bytes)
    di_raw = _first_bytes(sys_f, 3)
    if not di_raw:
        return None
    di = fields_dict(di_raw)
    return DeviceInfo(
        serial_number=_first_str(di, 1) or "",
        firmware=_first_str(di, 2) or "",
        model=_first_str(di, 4) or "",
    )


def decode_system_battery(system_bytes: bytes) -> BatteryInfo | None:
    sys_f = fields_dict(system_bytes)
    power_raw = _first_bytes(sys_f, 2)
    if not power_raw:
        return None
    pwr = fields_dict(power_raw)
    bat_raw = _first_bytes(pwr, 1)
    if not bat_raw:
        return None
    bat = fields_dict(bat_raw)
    return BatteryInfo(
        level=_first_varint(bat, 1),
        state=_first_varint(bat, 2),
    )


# ---- Calendar / Schedule Widget (wear_calendar.proto) ----

@dataclass(frozen=True)
class BandCalendarEvent:
    title: str
    description: str
    location: str
    start_sec: int
    end_sec: int
    all_day: bool = False
    notify_minutes_before: int = 0


def encode_calendar_sync(events: list[BandCalendarEvent], disabled: bool = False) -> bytes:
    list_parts: list[bytes] = []
    if disabled:
        list_parts.append(pb_bool(2, True))
    else:
        for ev in events[:50]:
            ev_bytes = (
                pb_string(1, ev.title)
                + pb_string(2, ev.description)
                + pb_string(3, ev.location)
                + pb_varint(4, ev.start_sec)
                + pb_varint(5, ev.end_sec)
                + pb_bool(6, ev.all_day)
                + pb_varint(7, ev.notify_minutes_before)
            )
            list_parts.append(pb_bytes(1, ev_bytes))
    cal_list = b"".join(list_parts)
    cal = pb_bytes(2, cal_list)  # Calendar.calendarSync = 2
    return encode_command(CMD_TYPE_CALENDAR, CAL_SUBTYPE_SET, calendar=cal)


# ---- RPK QuickApp Messaging (wear_thirdparty_app.proto) ----

@dataclass(frozen=True)
class RpkAppRef:
    app_id: str
    sha: bytes
    name: str = ""


def _encode_rpk_ref(ref: RpkAppRef) -> bytes:
    out = pb_string(1, ref.app_id)
    if ref.sha:
        out += pb_bytes(2, ref.sha)
    return out


def decode_rpk_list(rpk_bytes: bytes) -> list[RpkAppRef]:
    rpk_f = fields_dict(rpk_bytes)
    rlist_raw = _first_bytes(rpk_f, 1)
    if not rlist_raw:
        return []
    rlist_f = fields_dict(rlist_raw)
    out: list[RpkAppRef] = []
    for _, item_raw in rlist_f.get(1, []):
        item_f = fields_dict(item_raw)
        app_id = _first_str(item_f, 1) or ""
        sha = _first_bytes(item_f, 2) or b""
        name = _first_str(item_f, 5) or ""
        if app_id:
            out.append(RpkAppRef(app_id=app_id, sha=sha, name=name))
    return out


def decode_rpk_launched(rpk_bytes: bytes) -> RpkAppRef | None:
    rpk_f = fields_dict(rpk_bytes)
    ref_raw = _first_bytes(rpk_f, 5)  # rpkDel = 5 carries launched app ref
    if not ref_raw:
        return None
    rf = fields_dict(ref_raw)
    app_id = _first_str(rf, 1) or ""
    sha = _first_bytes(rf, 2) or b""
    return RpkAppRef(app_id=app_id, sha=sha) if app_id else None


def decode_rpk_message(rpk_bytes: bytes) -> tuple[RpkAppRef | None, bytes]:
    rpk_f = fields_dict(rpk_bytes)
    msg_raw = _first_bytes(rpk_f, 9)  # rpkMessage = 9
    if not msg_raw:
        return None, b""
    mf = fields_dict(msg_raw)
    ref_raw = _first_bytes(mf, 1)
    ref = None
    if ref_raw:
        rf = fields_dict(ref_raw)
        ref = RpkAppRef(app_id=_first_str(rf, 1) or "", sha=_first_bytes(rf, 2) or b"")
    payload = _first_bytes(mf, 2) or b""
    return ref, payload


def encode_rpk_list_request() -> bytes:
    return encode_command(CMD_TYPE_RPK, RPK_SUBTYPE_LIST)


def encode_rpk_launch(ref: RpkAppRef, wear_package: str | None = None) -> bytes:
    launch = pb_bytes(1, _encode_rpk_ref(ref)) + pb_string(2, wear_package or ref.app_id)
    rpk = pb_bytes(6, launch)  # rpkLaunch = 6
    return encode_command(CMD_TYPE_RPK, RPK_SUBTYPE_LAUNCH, rpk=rpk)


# ---- Health / Activity Fetch (wear_fitness.proto) ----

def encode_health_fetch_today(mode: int = 0) -> bytes:
    # Health { optional ActivitySyncRequestToday activitySyncRequestToday = 5; }
    # ActivitySyncRequestToday { optional uint32 unknown1 = 1; }
    req = pb_varint(1, mode)
    health = pb_bytes(5, req)
    return encode_command(CMD_TYPE_HEALTH, HEALTH_SUBTYPE_FETCH_TODAY, health=health)


def encode_health_fetch_past() -> bytes:
    return encode_command(CMD_TYPE_HEALTH, HEALTH_SUBTYPE_FETCH_PAST)


def encode_health_request_file(file_id_bytes: bytes) -> bytes:
    # Health { optional bytes activityRequestFileIds = 2; }
    health = pb_bytes(2, file_id_bytes)
    return encode_command(CMD_TYPE_HEALTH, HEALTH_SUBTYPE_FETCH_REQUEST, health=health)


def encode_health_ack_file(file_id_bytes: bytes) -> bytes:
    # Health { optional bytes activitySyncAckFileIds = 3; }
    health = pb_bytes(3, file_id_bytes)
    return encode_command(CMD_TYPE_HEALTH, HEALTH_SUBTYPE_FETCH_ACK, health=health)


def decode_health_file_ids(health_bytes: bytes) -> list[bytes]:
    """Decode Health.activityRequestFileIds (field 2) into 7-byte file IDs."""
    hf = fields_dict(health_bytes)
    raw = _first_bytes(hf, 2) or b""
    if not raw or (len(raw) % 7) != 0:
        return []
    return [raw[i : i + 7] for i in range(0, len(raw), 7)]


def encode_health_get_spo2() -> bytes:
    """Encode Health.GET_SPO2_CONFIG (type=8, subtype=8)."""
    return encode_command(CMD_TYPE_HEALTH, HEALTH_SUBTYPE_GET_SPO2)


def encode_health_set_spo2(
    mode: int,
    *,
    interval: int = 0,
    all_day_capable: int = 1,
    alarm_low_enabled: bool = False,
    alarm_low_threshold: int = 0,
) -> bytes:
    """Encode Health.SET_SPO2_CONFIG (type=8, subtype=9, Health.spo2 = field 7)."""
    alarm_low = pb_varint(1, 1 if alarm_low_enabled else 0) + pb_varint(2, max(0, int(alarm_low_threshold)))
    spo2 = (
        pb_varint(1, int(all_day_capable))
        + pb_varint(2, int(mode))
        + pb_varint(3, max(0, int(interval)))
        + pb_bytes(4, alarm_low)
    )
    return encode_command(CMD_TYPE_HEALTH, HEALTH_SUBTYPE_SET_SPO2, health=pb_bytes(7, spo2))


def decode_health_spo2(health_bytes: bytes) -> dict[str, Any]:
    """Decode Health.spo2 (field 7) into a plain dict."""
    hf = fields_dict(health_bytes)
    raw_spo2 = _first_bytes(hf, 7)
    if not raw_spo2:
        return {}
    sf = fields_dict(raw_spo2)
    alarm_raw = _first_bytes(sf, 4)
    alarm_enabled = False
    alarm_threshold = 0
    if alarm_raw:
        af = fields_dict(alarm_raw)
        alarm_enabled = bool(_first_varint(af, 1) or 0)
        alarm_threshold = int(_first_varint(af, 2) or 0)
    return {
        "all_day_capable": int(_first_varint(sf, 1) or 0),
        "mode": int(_first_varint(sf, 2) or 0),
        "interval": int(_first_varint(sf, 3) or 0),
        "alarm_low_enabled": alarm_enabled,
        "alarm_low_threshold": alarm_threshold,
    }


def encode_rpk_message(ref: RpkAppRef, payload: bytes) -> bytes:
    msg = pb_bytes(1, _encode_rpk_ref(ref)) + pb_bytes(2, payload)
    rpk = pb_bytes(9, msg)  # rpkMessage = 9
    return encode_command(CMD_TYPE_RPK, RPK_SUBTYPE_MESSAGE, rpk=rpk)


def encode_rpk_sync_status(ref: RpkAppRef, status: int = 1) -> bytes:
    """ThirdpartyApp.SYNC_PHONE_APP_STATUS (type=20, subtype=7). status: 1=CONNECTED, 2=DISCONNECTED."""
    app_status = pb_bytes(1, _encode_rpk_ref(ref)) + pb_varint(2, status)
    rpk = pb_bytes(8, app_status)  # app_status = 8
    return encode_command(CMD_TYPE_RPK, RPK_SUBTYPE_SYNC_STATUS, rpk=rpk)


def encode_rpk_session_end(ref: RpkAppRef) -> bytes:
    return encode_rpk_sync_status(ref, status=1)


def encode_rpk_install(app_id: str, version_code: int, size: int) -> bytes:
    # RpkInfo { id = 1, unknown2 (versionCode) = 2, size = 3 } inside Rpk.rpkInfo = 2
    info = pb_string(1, app_id) + pb_varint(2, version_code) + pb_varint(3, size)
    rpk = pb_bytes(2, info)
    return encode_command(CMD_TYPE_RPK, RPK_SUBTYPE_INSTALL, rpk=rpk)


def decode_rpk_install_status(rpk_bytes: bytes) -> int | None:
    rf = fields_dict(rpk_bytes)
    start_raw = _first_bytes(rf, 3)  # rpkInstallStart = 3
    if not start_raw:
        return None
    return _first_varint(fields_dict(start_raw), 1)


# ---- Data Upload (wear_mass.proto, type=22) ----

def encode_data_upload_request(upload_type: int, md5_bytes: bytes, size: int) -> bytes:
    # DataUploadRequest { type = 1, md5sum = 2, size = 3 } inside DataUpload.dataUploadRequest = 1
    req = pb_varint(1, upload_type) + pb_bytes(2, md5_bytes) + pb_varint(3, size)
    du = pb_bytes(1, req)
    return encode_command(CMD_TYPE_DATA_UPLOAD, UPLOAD_SUBTYPE_START, data_upload=du)


def decode_data_upload_ack(upload_bytes: bytes) -> tuple[int, int, int]:
    """Return (errno, resume_position, chunk_size) from DataUpload.dataUploadAck (field 2)."""
    duf = fields_dict(upload_bytes)
    ack_raw = _first_bytes(duf, 2)
    if not ack_raw:
        return -1, 0, 2048
    af = fields_dict(ack_raw)
    err = _first_varint(af, 2)
    resume = _first_varint(af, 4) or 0
    chunk = _first_varint(af, 5) or 2048
    return (0 if err is None else err), resume, chunk


# ---- Watchface (wear_watch_face.proto, type=4) ----

@dataclass(frozen=True)
class WatchfaceInfo:
    wf_id: str
    name: str
    active: bool
    can_delete: bool


def encode_watchface_list_request() -> bytes:
    return encode_command(CMD_TYPE_WATCHFACE, WF_SUBTYPE_LIST)


def decode_watchface_list(wf_bytes: bytes) -> list[WatchfaceInfo]:
    wf_f = fields_dict(wf_bytes)
    lst_raw = _first_bytes(wf_f, 1)
    if not lst_raw:
        return []
    out: list[WatchfaceInfo] = []
    for _, item_raw in fields_dict(lst_raw).get(1, []):
        it = fields_dict(item_raw)
        wf_id = _first_str(it, 1) or ""
        if wf_id:
            out.append(
                WatchfaceInfo(
                    wf_id=wf_id,
                    name=_first_str(it, 2) or "",
                    active=bool(_first_varint(it, 3)),
                    can_delete=bool(_first_varint(it, 4)),
                )
            )
    return out


def encode_watchface_install(wf_id: str, size: int) -> bytes:
    start = pb_string(1, wf_id) + pb_varint(2, size)
    wf = pb_bytes(6, start)  # watchfaceInstallStart = 6
    return encode_command(CMD_TYPE_WATCHFACE, WF_SUBTYPE_INSTALL, watchface=wf)


def encode_watchface_set(wf_id: str) -> bytes:
    wf = pb_string(2, wf_id)
    return encode_command(CMD_TYPE_WATCHFACE, WF_SUBTYPE_SET, watchface=wf)


def decode_watchface_install_status(wf_bytes: bytes) -> int | None:
    return _first_varint(fields_dict(wf_bytes), 5)


# ---- Native Notifications (Notification / Notification2 / Notification3, type=7) ----

def encode_notification_push(
    title: str,
    body: str,
    *,
    app_name: str = "个人中枢",
    package: str = "nodomain.freeyourgadget.gadgetbridge",
    notif_id: int = 1,
    timestamp: str = "",
) -> bytes:
    """Encode a native MiWear wrist notification + haptic alert (type=7, subtype=0)."""
    clean_title = (title or app_name)[:32]
    clean_body = (body or "")[:240]
    n3 = b"".join(
        [
            pb_string(1, package or "nodomain.freeyourgadget.gadgetbridge"),
            pb_string(2, app_name or "个人中枢"),
            pb_string(3, clean_title),
            pb_string(4, ""),
            pb_string(5, clean_body),
            pb_string(6, timestamp),
            pb_varint(7, int(notif_id) & 0x7FFFFFFF),
            pb_string(12, f"miband-{int(notif_id)}"),
            pb_bool(13, False),
        ]
    )
    n2 = pb_bytes(1, n3)
    notif = pb_bytes(3, n2)
    return encode_command(CMD_TYPE_NOTIFICATION, NOTIF_SUBTYPE_SEND, notification=notif)


def encode_notification_screen_on(enabled: bool = True) -> bytes:
    notif = pb_bool(7, enabled)
    return encode_command(CMD_TYPE_NOTIFICATION, NOTIF_SUBTYPE_SCREEN_ON, notification=notif)
