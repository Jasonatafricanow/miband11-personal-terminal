"""Unit tests for XiaomiBleProtocolV2 framing, CRC-16/ARC, Protobuf2 codecs, and Calendar builder."""

from __future__ import annotations

from zoneinfo import ZoneInfo

import pytest

from miband_sync.miwear_ble import derive_session_keys
from miband_sync.xiaomi_proto import (
    AUTH_SUBTYPE_AUTH,
    AUTH_SUBTYPE_NONCE,
    CMD_TYPE_AUTH,
    CMD_TYPE_CALENDAR,
    CMD_TYPE_RPK,
    CMD_TYPE_SYSTEM,
    RPK_SUBTYPE_MESSAGE,
    SYS_SUBTYPE_BATTERY,
    SYS_SUBTYPE_DEVICE_INFO,
    BandCalendarEvent,
    RpkAppRef,
    decode_auth_device_verify,
    decode_command,
    decode_rpk_list,
    decode_rpk_message,
    decode_system_battery,
    decode_system_device_info,
    encode_auth_step1_nonce,
    encode_auth_step2_confirm,
    encode_calendar_sync,
    encode_companion_device,
    encode_rpk_message,
    pb_bytes,
    pb_string,
    pb_varint,
)
from miband_sync.xiaomi_v2 import (
    CHANNEL_PROTOBUF,
    DATA_OPCODE_PLAINTEXT,
    PACKET_TYPE_ACK,
    PACKET_TYPE_DATA,
    PACKET_TYPE_SESSION_CONFIG,
    V2StreamDecoder,
    build_health_calendar_events,
    crc16_arc,
    decrypt_v2_payload,
    encode_ack_frame,
    encode_data_frame,
    encode_session_config_start,
    encrypt_v2_payload,
)


def _java_ref_crc16(payload: bytes) -> int:
    """Exact port of XiaomiSppPacketV2.calculatePayloadChecksum() bit loop."""
    crc = 0
    for b in payload:
        sb = b if b < 128 else b - 256
        for j in range(8):
            crc = (crc << 1) & 0xFFFFFFFF
            if (((crc >> 16) & 1) ^ ((sb >> j) & 1)) == 1:
                crc ^= 0x8005
    # Java Integer.reverse(crc) >>> 16 reverses lower 16 bits of 32-bit int
    rev = 0
    for i in range(16):
        if crc & (1 << i):
            rev |= 1 << (15 - i)
    return rev


def test_crc16_arc_matches_java_and_standard_vector() -> None:
    assert crc16_arc(b"123456789") == 0xBB3D
    for sample in [b"", b"\x01\x02\x03", b"miwear-auth", bytes(range(32))]:
        assert crc16_arc(sample) == _java_ref_crc16(sample)


def test_v2_stream_decoder_reassembly_and_resync() -> None:
    dec = V2StreamDecoder()
    f1 = encode_session_config_start(seq=0)
    f2 = encode_ack_frame(seq=7)
    f3 = encode_data_frame(seq=1, channel=CHANNEL_PROTOBUF, payload=b"\x08\x01\x10\x1a", encrypted=False)

    # Feed garbage prefix + split across tiny 5-byte BLE chunks
    wire = b"\xff\x00\x11" + f1 + f2 + f3
    out = []
    for i in range(0, len(wire), 5):
        out.extend(dec.feed(wire[i : i + 5]))

    assert len(out) == 3
    assert out[0].packet_type == PACKET_TYPE_SESSION_CONFIG and out[0].seq == 0
    assert out[1].packet_type == PACKET_TYPE_ACK and out[1].seq == 7
    assert out[2].packet_type == PACKET_TYPE_DATA and out[2].seq == 1
    assert out[2].channel == CHANNEL_PROTOBUF
    assert out[2].data_opcode == DATA_OPCODE_PLAINTEXT
    assert out[2].data_body == b"\x08\x01\x10\x1a"


def test_protobuf_auth_system_calendar_rpk_codecs() -> None:
    # Auth step 1
    nonce = bytes(range(16))
    s1 = encode_auth_step1_nonce(nonce)
    c1 = decode_command(s1)
    assert c1.cmd_type == CMD_TYPE_AUTH and c1.subtype == AUTH_SUBTYPE_NONCE

    # Simulated DeviceVerify
    dev_nonce = bytes(range(16, 32))
    dev_hmac = b"\xaa" * 32
    dv_msg = pb_bytes(31, pb_bytes(1, dev_nonce) + pb_bytes(2, dev_hmac))
    assert decode_auth_device_verify(dv_msg) == (dev_nonce, dev_hmac)

    # CompanionDevice proto2 explicitly serializes unknown1=0
    comp = encode_companion_device("NAS-MiBandSync")
    assert comp.startswith(b"\x08\x00")

    # Auth step 2
    s2 = encode_auth_step2_confirm(b"\x11" * 32, b"\x22" * 24)
    c2 = decode_command(s2)
    assert c2.cmd_type == CMD_TYPE_AUTH and c2.subtype == AUTH_SUBTYPE_AUTH

    # System DeviceInfo & Battery decoding
    sys_di = pb_bytes(3, pb_string(1, "SN123") + pb_string(2, "4.100.161") + pb_string(4, "miwear.watch.q66cn"))
    di = decode_system_device_info(sys_di)
    assert di is not None and di.firmware == "4.100.161" and di.model == "miwear.watch.q66cn"

    sys_bat = pb_bytes(2, pb_bytes(1, pb_varint(1, 79) + pb_varint(2, 1)))
    bat = decode_system_battery(sys_bat)
    assert bat is not None and bat.level == 79 and bat.state == 1

    # Calendar sync encoding
    ev = BandCalendarEvent("饮食 低碳 余1846kcal", "蛋178 碳103", "NAS", 1765500000, 1765503600)
    cal_cmd = decode_command(encode_calendar_sync([ev]))
    assert cal_cmd.cmd_type == CMD_TYPE_CALENDAR and cal_cmd.calendar_bytes is not None

    # RPK list & message round-trip
    rpk_list_raw = pb_bytes(
        1,
        pb_bytes(1, pb_string(1, "com.jason.healthband") + pb_bytes(2, b"\xab\xcd") + pb_string(5, "个人健康")),
    )
    apps = decode_rpk_list(rpk_list_raw)
    assert len(apps) == 1 and apps[0].app_id == "com.jason.healthband" and apps[0].name == "个人健康"

    rpk_msg_cmd = decode_command(encode_rpk_message(RpkAppRef("com.jason.healthband", b"\xab\xcd"), b'{"ok":true}'))
    assert rpk_msg_cmd.cmd_type == CMD_TYPE_RPK and rpk_msg_cmd.subtype == RPK_SUBTYPE_MESSAGE
    ref, payload = decode_rpk_message(rpk_msg_cmd.rpk_bytes or b"")
    assert ref is not None and ref.app_id == "com.jason.healthband" and payload == b'{"ok":true}'


def test_build_health_calendar_events() -> None:
    summary = {
        "updatedAt": "22:49",
        "diet": {"carb": "低碳", "intakeKcal": 535, "remKcal": 1846, "targetKcal": 2381, "remP": 178, "remC": 103, "remF": 80},
        "supplements": [{"name": "肌酸", "taken": False}, {"name": "鱼油", "taken": True}],
        "recipes": {"cookbook": [{"name": "酸菜炖冻豆腐"}], "recent": [{"name": "老上海双档"}]},
        "sleep": {"date": "2026-12-12", "hours": 7.5, "deepPct": 24.0, "rhr": 54, "weightKg": 73.85},
    }
    events = build_health_calendar_events(summary, ZoneInfo("Asia/Shanghai"))
    assert len(events) == 4
    assert "1846kcal" in events[0].title
    assert "1/2" in events[1].title
    assert "酸菜炖冻豆腐" in events[2].title
    assert "7.5h" in events[3].title


def test_v2_aes_ctr_crypto_if_available() -> None:
    pytest.importorskip("cryptography")
    keys = derive_session_keys(b"\x01" * 16, b"\x02" * 16, b"\x03" * 16)
    ct = encrypt_v2_payload(keys, b"hello mi band 11")
    assert ct != b"hello mi band 11"
    # Symmetric test: decrypting with encryption_key (simulating band receiving our packet)
    from miband_sync.xiaomi_v2 import aes_ctr_crypt

    assert aes_ctr_crypt(keys.encryption_key, keys.encryption_key, ct) == b"hello mi band 11"


def test_v2_stream_decoder_split_preamble_corrupt_crc_and_false_len() -> None:
    import struct

    dec = V2StreamDecoder()
    good = encode_ack_frame(seq=42)

    # 1. Garbage ending with first byte (0xA5) of preamble split across chunk boundary
    assert dec.feed(b"\x10\x20\x30\xa5") == []
    frames = dec.feed(good[1:])
    assert len(frames) == 1 and frames[0].packet_type == PACKET_TYPE_ACK and frames[0].seq == 42

    # 2. False preamble with invalid huge payload length (> 64512) followed immediately by real frame
    bad_len_hdr = struct.pack("<2sBBHH", b"\xa5\xa5", PACKET_TYPE_DATA, 0, 65500, 0x1234)
    frames2 = dec.feed(bad_len_hdr + good)
    assert len(frames2) == 1 and frames2[0].seq == 42

    # 3. Corrupted CRC packet followed by valid packet must resync cleanly
    corrupt = bytearray(encode_data_frame(seq=9, channel=CHANNEL_PROTOBUF, payload=b"\x01\x02\x03", encrypted=False))
    corrupt[-1] ^= 0xFF
    frames3 = dec.feed(bytes(corrupt) + good)
    assert len(frames3) == 1 and frames3[0].seq == 42

    # 4. Single stray 0xA5 immediately before valid ACK frames (seq=0 and seq=2) must resync by 1 byte
    frames4 = dec.feed(b"\xa5" + encode_ack_frame(seq=0))
    assert len(frames4) == 1 and frames4[0].packet_type == PACKET_TYPE_ACK and frames4[0].seq == 0
    frames5 = dec.feed(b"\xa5" + encode_ack_frame(seq=2) + b"\x00\x00")
    assert len(frames5) == 1 and frames5[0].packet_type == PACKET_TYPE_ACK and frames5[0].seq == 2
    # 5. Single stray 0xA5 before a valid DATA frame whose shifted plen exceeds 64512
    big_data = encode_data_frame(seq=1, channel=CHANNEL_PROTOBUF, payload=b"\xaa" * 253, encrypted=False)
    frames6 = dec.feed(b"\xa5" + big_data)
    assert len(frames6) == 1 and frames6[0].packet_type == PACKET_TYPE_DATA and frames6[0].seq == 1


def test_v2_client_seq_wraparound_and_upload_nack_retry() -> None:
    import asyncio
    from miband_sync.xiaomi_v2 import (
        PACKET_TYPE_NACK,
        XiaomiBleV2Client,
        encode_v2_frame,
    )
    from miband_sync.xiaomi_proto import (
        CMD_TYPE_DATA_UPLOAD,
        UPLOAD_SUBTYPE_START,
        encode_command,
    )

    async def _run() -> None:
        client = XiaomiBleV2Client("AA:BB:CC:DD:EE:FF", b"\x11" * 16, transport="spp")
        client._seq = 254
        assert [client._next_seq() for _ in range(4)] == [254, 255, 0, 1]

        # Test _upload_data_bytes NACK retransmission with seq wraparound (255 -> 0)
        client._seq = 254
        sent_frames: list[bytes] = []
        data_attempts = 0

        async def _fake_write(raw: bytes) -> None:
            nonlocal data_attempts
            sent_frames.append(raw)
            dec = V2StreamDecoder()
            frames = dec.feed(raw)
            assert len(frames) == 1
            f = frames[0]
            if f.channel == CHANNEL_PROTOBUF:
                # Simulate DataUpload ACK: errno=0, resume=0, chunk_size=256
                client._upload_ack = (0, 0, 256)
                client._upload_ack_ev.set()
            else:
                data_attempts += 1
                if data_attempts == 1:
                    # NACK the first upload chunk attempt (seq=255)
                    nack = encode_v2_frame(PACKET_TYPE_NACK, f.seq, b"")
                    client._on_notify(0, bytearray(nack))
                else:
                    # Send matching ACK FIRST followed immediately by an unrelated ACK in the same read
                    ok = encode_ack_frame(f.seq)
                    other = encode_ack_frame((f.seq - 1) & 0xFF)
                    client._on_notify(0, bytearray(ok + other))

        client._write_raw = _fake_write  # type: ignore[method-assign]
        client._keys = derive_session_keys(b"\x11" * 16, b"\x02" * 16, b"\x03" * 16)
        await client._upload_data_bytes(upload_type=1, raw_bytes=b"hello-ota-payload", timeout=2.0)
        assert data_attempts == 2
        assert client._nack_count == 1

        # Disconnect mid-upload must abort immediately with RuntimeError
        client2 = XiaomiBleV2Client("AA:BB:CC:DD:EE:FF", b"\x11" * 16, transport="spp")
        client2._keys = derive_session_keys(b"\x11" * 16, b"\x02" * 16, b"\x03" * 16)

        async def _fake_write_disconnect(raw: bytes) -> None:
            f = V2StreamDecoder().feed(raw)[0]
            if f.channel == CHANNEL_PROTOBUF:
                client2._upload_ack = (0, 0, 256)
                client2._upload_ack_ev.set()
            else:
                client2._disconnected_ev.set()

        client2._write_raw = _fake_write_disconnect  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="disconnected"):
            await client2._upload_data_bytes(upload_type=1, raw_bytes=b"hello-ota-payload", timeout=2.0)

    asyncio.run(_run())

