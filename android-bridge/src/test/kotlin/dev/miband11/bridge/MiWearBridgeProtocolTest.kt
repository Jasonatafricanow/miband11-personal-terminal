package dev.miband11.bridge

import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.PipedInputStream
import java.io.PipedOutputStream
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.zip.CRC32

/**
 * Cross-language byte-exact verification against Python `miwear_ble.py`, `xiaomi_v2.py`, and `xiaomi_proto.py`.
 */
class MiWearBridgeProtocolTest {

    @Test
    fun goldenVectorsMatchPythonByteForByte() {
        val key = MiWearCrypto.hexToBytes("00112233445566778899aabbccddeeff")
        val appNonce = MiWearCrypto.hexToBytes("0102030405060708090a0b0c0d0e0f10")
        val devNonce = MiWearCrypto.hexToBytes("f0e0d0c0b0a090807060504030201000")

        val sk = MiWearCrypto.deriveSessionKeys(key, appNonce, devNonce)
        assertEquals("7fc041f7e1c59d7072e18b2294eac02f", MiWearCrypto.bytesToHex(sk.decryptionKey))
        assertEquals("dbd042dd7a79730bca6678aaffb821aa", MiWearCrypto.bytesToHex(sk.encryptionKey))
        assertEquals("7985a93c", MiWearCrypto.bytesToHex(sk.decryptionNonce))
        assertEquals("eb69e44c", MiWearCrypto.bytesToHex(sk.encryptionNonce))

        val comp = MiWearProto.encodeCompanionDevice(phoneName = "Android-Bridge", phoneApiLevel = 35.0f, region = "CN")
        assertEquals("08001500000c421a0e416e64726f69642d42726964676520e0012a02434e", MiWearCrypto.bytesToHex(comp))

        val ccm = sk.encryptCcm(comp, 0)
        assertEquals("3682d3142d6dca37471cdfe3517a6bf34e4f66b420f4651812a2e2f3aa9908614398", MiWearCrypto.bytesToHex(ccm))

        val encNonces = MiWearCrypto.hmacSha256(sk.encryptionKey, appNonce + devNonce)
        assertEquals("29dc1271b7ee719aa769e3d136d83fa07000226e85ea22b44d6f52bf9ef18187", MiWearCrypto.bytesToHex(encNonces))

        assertEquals(
            "0801101a1a15f201120a100102030405060708090a0b0c0d0e0f10",
            MiWearCrypto.bytesToHex(MiWearProto.encodeAuthStep1Nonce(appNonce)),
        )
        assertEquals(
            "0801101b1a498202460a2029dc1271b7ee719aa769e3d136d83fa07000226e85ea22b44d6f52bf9ef1818712223682d3142d6dca37471cdfe3517a6bf34e4f66b420f4651812a2e2f3aa9908614398",
            MiWearCrypto.bytesToHex(MiWearProto.encodeAuthStep2Confirm(encNonces, ccm)),
        )
        assertEquals(
            "a5a5020016001d4d0101030001000002020000fc03020020000402001027",
            MiWearCrypto.bytesToHex(MiWearV2Frame.encodeSessionConfigStart(0)),
        )
        assertEquals("a5a5010500000000", MiWearCrypto.bytesToHex(MiWearV2Frame.encodeAckFrame(5)))

        val pt = "hello-miband11-sppv2".toByteArray(Charsets.UTF_8)
        assertEquals("7514c70b6239dd7afa65f82a1f4529d86eb0cda8", MiWearCrypto.bytesToHex(sk.encryptV2(pt)))
        assertEquals(
            "a5a5030316007cab01027514c70b6239dd7afa65f82a1f4529d86eb0cda8",
            MiWearCrypto.bytesToHex(MiWearV2Frame.encodeDataFrame(3, MiWearV2Frame.CHANNEL_PROTOBUF, pt, sk, encrypted = true)),
        )
        assertEquals("0808100152042a020800", MiWearCrypto.bytesToHex(MiWearProto.encodeHealthFetchToday(0)))
        assertEquals("08081008", MiWearCrypto.bytesToHex(MiWearProto.encodeHealthGetSpo2()))
        val spo2SetBytes = MiWearProto.encodeHealthSetSpo2(2)
        assertEquals("08081009520e3a0c080110021800220408001000", MiWearCrypto.bytesToHex(spo2SetBytes))
        assertEquals(2, MiWearProto.decodeHealthSpo2Mode(MiWearProto.decodeCommand(spo2SetBytes).healthBytes!!))
        assertEquals(
            "08141008b2012b4a290a1a0a14636f6d2e6a61736f6e2e6865616c746862616e6412020102120b7b226f6b223a747275657d",
            MiWearCrypto.bytesToHex(
                MiWearProto.encodeRpkMessage(
                    MiWearProto.RpkAppRef("com.jason.healthband", byteArrayOf(1, 2)),
                    """{"ok":true}""".toByteArray(Charsets.UTF_8),
                ),
            ),
        )
        assertEquals(
            "080710004a6f1a6d0a6b0a246e6f646f6d61696e2e66726565796f75726761646765742e6761646765746272696467651206e4b8ade69ea21a0ce6b58be8af95e6a087e9a29822002a0ce6b58be8af95e58685e5aeb9320f323032363132313654313230303030380762086d6962616e642d376800",
            MiWearCrypto.bytesToHex(
                MiWearProto.encodeNotificationPush(
                    title = "测试标题",
                    body = "测试内容",
                    appName = "中枢",
                    notifId = 7,
                    timestamp = "20261216T120000",
                ),
            ),
        )
        assertEquals(
            "080710074a023801",
            MiWearCrypto.bytesToHex(MiWearProto.encodeNotificationScreenOn(true)),
        )
        assertEquals(
            "08141001b2011912170a0f636f6d2e6a61736f6e2e666f637573100c18c3a702",
            MiWearCrypto.bytesToHex(MiWearProto.encodeRpkInstall("com.jason.focus", 12, 37827)),
        )
        assertEquals(
            "08161000c2011a0a180840121000112233445566778899aabbccddeeff18c3a702",
            MiWearCrypto.bytesToHex(
                MiWearProto.encodeDataUploadRequest(MiWearProto.UPLOAD_TYPE_RPK, key, 37827),
            ),
        )
        assertEquals(
            "080410043211320f0a0931363732393931323810c0c407",
            MiWearCrypto.bytesToHex(MiWearProto.encodeWatchfaceInstall("167299128", 123456)),
        )
        assertEquals(
            "08041001320b1209313637323939313238",
            MiWearCrypto.bytesToHex(MiWearProto.encodeWatchfaceSet("167299128")),
        )
    }

    @Test
    fun streamDecoderAndActivityChunkAssemblerHandleSplits() {
        val decoder = V2StreamDecoder()
        val f1 = MiWearV2Frame.encodeAckFrame(7)
        val f2 = MiWearV2Frame.encodeSessionConfigStart(1)
        val stream = byteArrayOf(0x00, 0xFF.toByte(), 0xA5.toByte()) + f1 + f2
        val parsed = mutableListOf<DecodedV2Frame>()
        for (i in stream.indices step 3) {
            parsed += decoder.feed(stream.copyOfRange(i, minOf(i + 3, stream.size)))
        }
        assertEquals(2, parsed.size)
        assertEquals(MiWearV2Frame.PACKET_TYPE_ACK, parsed[0].packetType)
        assertEquals(7, parsed[0].seq)
        assertEquals(MiWearV2Frame.PACKET_TYPE_SESSION_CONFIG, parsed[1].packetType)

        // ActivityChunkAssembler 2-chunk reassembly with CRC-32 validation
        val fid = ByteBuffer.allocate(7).order(ByteOrder.LITTLE_ENDIAN)
            .putInt(1_797_300_000).put(32).put(4).put(0).array()
        val body = fid + byteArrayOf(0, 1, 2, 3, 4, 5, 6, 7, 8)
        val crc = CRC32().apply { update(body) }.value
        val fullFile = body + ByteBuffer.allocate(4).order(ByteOrder.LITTLE_ENDIAN).putInt(crc.toInt()).array()
        val c1 = ByteBuffer.allocate(4 + 10).order(ByteOrder.LITTLE_ENDIAN).putShort(2).putShort(1).put(fullFile, 0, 10).array()
        val c2 = ByteBuffer.allocate(4 + fullFile.size - 10).order(ByteOrder.LITTLE_ENDIAN).putShort(2).putShort(2).put(fullFile, 10, fullFile.size - 10).array()
        val asm = ActivityChunkAssembler()
        assertEquals(null, asm.addChunk(c1))
        val res = asm.addChunk(c2)
        assertNotNull(res)
        assertEquals(1_797_300_000L, res!!.first.tsSec)
        assertArrayEquals(fullFile, res.second)
    }

    @Test
    fun endToEndMockedSppHandshakeAndRpkProxy() {
        val key = MiWearCrypto.hexToBytes("00112233445566778899aabbccddeeff")
        val appNonce = MiWearCrypto.hexToBytes("0102030405060708090a0b0c0d0e0f10")
        val devNonce = MiWearCrypto.hexToBytes("f0e0d0c0b0a090807060504030201000")
        val sk = MiWearCrypto.deriveSessionKeys(key, appNonce, devNonce)

        val phoneToBandIn = PipedInputStream(8192)
        val phoneToBandOut = PipedOutputStream(phoneToBandIn)
        val bandToPhoneIn = PipedInputStream(8192)
        val bandToPhoneOut = PipedOutputStream(bandToPhoneIn)

        val transport = object : SppTransport {
            override fun read(buffer: ByteArray): Int = bandToPhoneIn.read(buffer)
            override fun write(data: ByteArray) {
                phoneToBandOut.write(data)
                phoneToBandOut.flush()
            }
            override fun close() {
                runCatching { phoneToBandOut.close() }
                runCatching { bandToPhoneIn.close() }
            }
        }

        // Mock Mi Band 11 responder thread
        val bandDecoder = V2StreamDecoder()
        val bandReplies = mutableListOf<String>()
        var rpkSyncStatusCount = 0
        var fetchTodayCount = 0
        var fetchPastCount = 0
        val bandThread = Thread {
            val buf = ByteArray(4096)
            var bandSeq = 0
            try {
                while (true) {
                    val n = phoneToBandIn.read(buf)
                    if (n <= 0) break
                    for (f in bandDecoder.feed(buf.copyOfRange(0, n))) {
                        when (f.packetType) {
                            MiWearV2Frame.PACKET_TYPE_SESSION_CONFIG -> {
                                bandToPhoneOut.write(MiWearV2Frame.encodeFrame(MiWearV2Frame.PACKET_TYPE_SESSION_CONFIG, bandSeq++, byteArrayOf(2)))
                                bandToPhoneOut.flush()
                            }
                            MiWearV2Frame.PACKET_TYPE_DATA -> {
                                val raw = if (f.dataOpcode == MiWearV2Frame.DATA_OPCODE_ENCRYPTED) {
                                    MiWearCrypto.aesCtrCrypt(sk.encryptionKey, sk.encryptionKey, f.dataBody!!)
                                } else {
                                    f.dataBody!!
                                }
                                val cmd = MiWearProto.decodeCommand(raw)
                                if (cmd.cmdType == MiWearProto.CMD_TYPE_AUTH && cmd.subtype == MiWearProto.AUTH_SUBTYPE_NONCE) {
                                    assertEquals(0, f.seq) // First DATA frame MUST have seq=0 (SessionConfig does not consume seq)
                                    val devHmac = MiWearCrypto.hmacSha256(sk.decryptionKey, devNonce + appNonce)
                                    val dv = MiWearProto.pbBytes(1, devNonce) + MiWearProto.pbBytes(2, devHmac)
                                    val resp = MiWearProto.encodeCommand(MiWearProto.CMD_TYPE_AUTH, MiWearProto.AUTH_SUBTYPE_NONCE, auth = MiWearProto.pbBytes(31, dv))
                                    bandToPhoneOut.write(MiWearV2Frame.encodeDataFrame(bandSeq++, MiWearV2Frame.CHANNEL_PROTOBUF, resp, encrypted = false))
                                    bandToPhoneOut.flush()
                                } else if (cmd.cmdType == MiWearProto.CMD_TYPE_AUTH && cmd.subtype == MiWearProto.AUTH_SUBTYPE_AUTH) {
                                    val ok = MiWearProto.encodeCommand(MiWearProto.CMD_TYPE_AUTH, MiWearProto.AUTH_SUBTYPE_AUTH)
                                    bandToPhoneOut.write(MiWearV2Frame.encodeDataFrame(bandSeq++, MiWearV2Frame.CHANNEL_PROTOBUF, ok, encrypted = false))
                                    bandToPhoneOut.flush()
                                } else if (cmd.cmdType == MiWearProto.CMD_TYPE_RPK && cmd.subtype == MiWearProto.RPK_SUBTYPE_SYNC_STATUS) {
                                    rpkSyncStatusCount++
                                } else if (cmd.cmdType == MiWearProto.CMD_TYPE_RPK && cmd.subtype == MiWearProto.RPK_SUBTYPE_MESSAGE) {
                                    val (_, payload) = MiWearProto.decodeRpkMessage(cmd.rpkBytes!!)
                                    bandReplies.add(payload.toString(Charsets.UTF_8))
                                } else if (cmd.cmdType == MiWearProto.CMD_TYPE_HEALTH && cmd.subtype == MiWearProto.HEALTH_SUBTYPE_FETCH_TODAY) {
                                    fetchTodayCount++
                                    val resp = MiWearProto.encodeCommand(MiWearProto.CMD_TYPE_HEALTH, MiWearProto.HEALTH_SUBTYPE_FETCH_TODAY)
                                    val encResp = MiWearV2Frame.encodeFrame(
                                        MiWearV2Frame.PACKET_TYPE_DATA,
                                        bandSeq++,
                                        byteArrayOf(MiWearV2Frame.CHANNEL_PROTOBUF.toByte(), MiWearV2Frame.DATA_OPCODE_ENCRYPTED.toByte()) +
                                            MiWearCrypto.aesCtrCrypt(sk.decryptionKey, sk.decryptionKey, resp),
                                    )
                                    bandToPhoneOut.write(encResp)
                                    bandToPhoneOut.flush()
                                } else if (cmd.cmdType == MiWearProto.CMD_TYPE_HEALTH && cmd.subtype == MiWearProto.HEALTH_SUBTYPE_FETCH_PAST) {
                                    fetchPastCount++
                                    val resp = MiWearProto.encodeCommand(MiWearProto.CMD_TYPE_HEALTH, MiWearProto.HEALTH_SUBTYPE_FETCH_PAST)
                                    val encResp = MiWearV2Frame.encodeFrame(
                                        MiWearV2Frame.PACKET_TYPE_DATA,
                                        bandSeq++,
                                        byteArrayOf(MiWearV2Frame.CHANNEL_PROTOBUF.toByte(), MiWearV2Frame.DATA_OPCODE_ENCRYPTED.toByte()) +
                                            MiWearCrypto.aesCtrCrypt(sk.decryptionKey, sk.decryptionKey, resp),
                                    )
                                    bandToPhoneOut.write(encResp)
                                    bandToPhoneOut.flush()
                                }
                            }
                        }
                    }
                }
            } catch (_: Exception) {
                // pipe closed
            }
        }.apply { isDaemon = true; start() }

        val session = MiWearSppSession(
            transport = transport,
            authKey = key,
            onWearRpkMessage = { ref, payload ->
                """{"echo":"${ref.appId}","len":${payload.size}}""".toByteArray(Charsets.UTF_8)
            },
        )
        session.use { s ->
            s.authenticate(timeoutMs = 5_000L, fixedAppNonce = appNonce)
            assertTrue(s.isAuthenticated)

            // Simulate band sending RPK wear message (subtype=9) -> phone proxies & replies automatically!
            val wearMsg = MiWearProto.encodeCommand(
                MiWearProto.CMD_TYPE_RPK,
                MiWearProto.RPK_SUBTYPE_WEAR_MESSAGE,
                rpk = MiWearProto.pbBytes(
                    9,
                    MiWearProto.pbBytes(1, MiWearProto.pbString(1, "com.jason.healthband")) +
                        MiWearProto.pbBytes(2, """{"cmd":"log_water"}""".toByteArray(Charsets.UTF_8)),
                ),
            )
            val encWear = MiWearV2Frame.encodeFrame(
                MiWearV2Frame.PACKET_TYPE_DATA,
                99,
                byteArrayOf(MiWearV2Frame.CHANNEL_PROTOBUF.toByte(), MiWearV2Frame.DATA_OPCODE_ENCRYPTED.toByte()) +
                    MiWearCrypto.aesCtrCrypt(sk.decryptionKey, sk.decryptionKey, wearMsg),
            )
            bandToPhoneOut.write(encWear)
            bandToPhoneOut.flush()
            Thread.sleep(200)

            // Verify includePast=false only sends FETCH_TODAY (zero FETCH_PAST overhead)
            s.fetchActivityBatch(timeoutMs = 2_000L, includePast = false)
            assertEquals(1, fetchTodayCount)
            assertEquals(0, fetchPastCount)

            // Verify includePast=true sends both FETCH_TODAY and FETCH_PAST
            s.fetchActivityBatch(timeoutMs = 2_000L, includePast = true)
            assertEquals(2, fetchTodayCount)
            assertEquals(1, fetchPastCount)

            // Proactive push to an unseen app sends SYNC_STATUS(1) at most ONCE per session
            val unseenRef = MiWearProto.RpkAppRef("com.jason.workbench")
            s.sendRpkMessage(unseenRef, """{"a":1}""".toByteArray(), syncStatusIfNeeded = true)
            s.sendRpkMessage(unseenRef, """{"a":2}""".toByteArray(), syncStatusIfNeeded = true)
            Thread.sleep(150)
        }
        bandThread.join(500)
        assertTrue(bandReplies.any { it.contains("com.jason.healthband") && it.contains("19") })
        // 0 for wear-message reply (prevents 10 Hz Vela onopen storm) + 1 for unseen proactive PushRpk
        assertEquals(1, rpkSyncStatusCount)
    }

    @Test
    fun mockedRpkInstallChunkUploadAndRawCommandRpc() {
        val key = MiWearCrypto.hexToBytes("00112233445566778899aabbccddeeff")
        val appNonce = MiWearCrypto.hexToBytes("0102030405060708090a0b0c0d0e0f10")
        val devNonce = MiWearCrypto.hexToBytes("f0e0d0c0b0a090807060504030201000")
        val sk = MiWearCrypto.deriveSessionKeys(key, appNonce, devNonce)

        val phoneToBandOut = PipedOutputStream()
        val phoneToBandIn = PipedInputStream(phoneToBandOut, 65536)
        val bandToPhoneOut = PipedOutputStream()
        val bandToPhoneIn = PipedInputStream(bandToPhoneOut, 65536)

        val transport = object : SppTransport {
            override fun read(buffer: ByteArray): Int = bandToPhoneIn.read(buffer)
            override fun write(data: ByteArray) {
                phoneToBandOut.write(data)
                phoneToBandOut.flush()
            }
            override fun close() {
                runCatching { phoneToBandOut.close() }
                runCatching { bandToPhoneIn.close() }
            }
        }

        val receivedChunks = mutableListOf<ByteArray>()
        val bandThread = Thread {
            val dec = V2StreamDecoder()
            var bandSeq = 1
            val buf = ByteArray(4096)
            fun sendEnc(cmdBytes: ByteArray) {
                val enc = MiWearV2Frame.encodeFrame(
                    MiWearV2Frame.PACKET_TYPE_DATA,
                    bandSeq++,
                    byteArrayOf(MiWearV2Frame.CHANNEL_PROTOBUF.toByte(), MiWearV2Frame.DATA_OPCODE_ENCRYPTED.toByte()) +
                        MiWearCrypto.aesCtrCrypt(sk.decryptionKey, sk.decryptionKey, cmdBytes),
                )
                bandToPhoneOut.write(enc)
                bandToPhoneOut.flush()
            }
            try {
                while (true) {
                    val n = phoneToBandIn.read(buf)
                    if (n <= 0) break
                    for (frame in dec.feed(buf.copyOfRange(0, n))) {
                        when (frame.packetType) {
                            MiWearV2Frame.PACKET_TYPE_SESSION_CONFIG -> {
                                bandToPhoneOut.write(MiWearV2Frame.encodeFrame(MiWearV2Frame.PACKET_TYPE_SESSION_CONFIG, 0, byteArrayOf(2)))
                                bandToPhoneOut.flush()
                            }
                            MiWearV2Frame.PACKET_TYPE_DATA -> {
                                bandToPhoneOut.write(MiWearV2Frame.encodeAckFrame(frame.seq))
                                bandToPhoneOut.flush()
                                if (frame.channel == MiWearV2Frame.CHANNEL_DATA) {
                                    val chunk = frame.dataBody!!
                                    receivedChunks.add(chunk)
                                    val total = (chunk[0].toInt() and 0xFF) or ((chunk[1].toInt() and 0xFF) shl 8)
                                    val num = (chunk[2].toInt() and 0xFF) or ((chunk[3].toInt() and 0xFF) shl 8)
                                    if (num == total) {
                                        sendEnc(MiWearProto.encodeCommand(MiWearProto.CMD_TYPE_RPK, MiWearProto.RPK_SUBTYPE_INSTALLED))
                                    }
                                    continue
                                }
                                val raw = frame.dataBody ?: continue
                                val body = if (frame.dataOpcode == MiWearV2Frame.DATA_OPCODE_ENCRYPTED) sk.encryptV2(raw) else raw
                                val cmd = MiWearProto.decodeCommand(body)
                                when {
                                    cmd.cmdType == MiWearProto.CMD_TYPE_AUTH && cmd.subtype == MiWearProto.AUTH_SUBTYPE_NONCE -> {
                                        val devHmac = MiWearCrypto.hmacSha256(sk.decryptionKey, devNonce + appNonce)
                                        val dv = MiWearProto.pbBytes(1, devNonce) + MiWearProto.pbBytes(2, devHmac)
                                        val resp = MiWearProto.encodeCommand(MiWearProto.CMD_TYPE_AUTH, MiWearProto.AUTH_SUBTYPE_NONCE, auth = MiWearProto.pbBytes(31, dv))
                                        bandToPhoneOut.write(MiWearV2Frame.encodeDataFrame(bandSeq++, MiWearV2Frame.CHANNEL_PROTOBUF, resp, encrypted = false))
                                        bandToPhoneOut.flush()
                                    }
                                    cmd.cmdType == MiWearProto.CMD_TYPE_AUTH && cmd.subtype == MiWearProto.AUTH_SUBTYPE_AUTH -> {
                                        val ok = MiWearProto.encodeCommand(MiWearProto.CMD_TYPE_AUTH, MiWearProto.AUTH_SUBTYPE_AUTH)
                                        bandToPhoneOut.write(MiWearV2Frame.encodeDataFrame(bandSeq++, MiWearV2Frame.CHANNEL_PROTOBUF, ok, encrypted = false))
                                        bandToPhoneOut.flush()
                                    }
                                    cmd.cmdType == MiWearProto.CMD_TYPE_RPK && cmd.subtype == MiWearProto.RPK_SUBTYPE_INSTALL -> {
                                        sendEnc(MiWearProto.encodeCommand(MiWearProto.CMD_TYPE_RPK, MiWearProto.RPK_SUBTYPE_INSTALL, rpk = MiWearProto.pbBytes(3, MiWearProto.pbVarint(1, 0))))
                                    }
                                    cmd.cmdType == MiWearProto.CMD_TYPE_DATA_UPLOAD && cmd.subtype == MiWearProto.UPLOAD_SUBTYPE_START -> {
                                        val ackMsg = MiWearProto.pbVarint(2, 0) + MiWearProto.pbVarint(4, 0) + MiWearProto.pbVarint(5, 132)
                                        sendEnc(MiWearProto.encodeCommand(MiWearProto.CMD_TYPE_DATA_UPLOAD, MiWearProto.UPLOAD_SUBTYPE_START, dataUpload = MiWearProto.pbBytes(2, ackMsg)))
                                    }
                                    cmd.cmdType == MiWearProto.CMD_TYPE_RPK && cmd.subtype == MiWearProto.RPK_SUBTYPE_LIST -> {
                                        val appItem = MiWearProto.pbString(1, "com.jason.focus") + MiWearProto.pbString(5, "专注起身")
                                        sendEnc(MiWearProto.encodeCommand(MiWearProto.CMD_TYPE_RPK, MiWearProto.RPK_SUBTYPE_LIST, rpk = MiWearProto.pbBytes(1, MiWearProto.pbBytes(1, appItem))))
                                    }
                                    cmd.cmdType == MiWearProto.CMD_TYPE_SYSTEM && cmd.subtype == 29 -> {
                                        val item = MiWearProto.pbString(1, "com.xiaomi.miwear.breath") + MiWearProto.pbString(2, "呼吸放松") + MiWearProto.pbBool(6, true)
                                        sendEnc(MiWearProto.encodeCommand(MiWearProto.CMD_TYPE_SYSTEM, 29, system = MiWearProto.pbBytes(18, MiWearProto.pbBytes(1, item))))
                                    }
                                }
                            }
                        }
                    }
                }
            } catch (_: Exception) {
                // pipe closed
            }
        }.apply { isDaemon = true; start() }

        val fakeRpk = ByteArray(300) { (it and 0xFF).toByte() }
        val session = MiWearSppSession(transport = transport, authKey = key)
        session.use { s ->
            s.authenticate(timeoutMs = 5_000L, fixedAppNonce = appNonce)
            val apps = s.installRpk("com.jason.focus", 12, fakeRpk, timeoutMs = 5_000L)
            assertEquals(1, apps.size)
            assertEquals("com.jason.focus", apps[0].appId)
            assertTrue("Expected multi-chunk upload", receivedChunks.size >= 3)

            val rawReply = s.sendRawCommandAndWait(
                cmdBytes = MiWearProto.encodeCommand(MiWearProto.CMD_TYPE_SYSTEM, 29),
                expectCmdType = MiWearProto.CMD_TYPE_SYSTEM,
                expectSubtype = 29,
                timeoutMs = 3_000L,
            )
            assertNotNull(rawReply)
            assertTrue(rawReply!!.toString(Charsets.UTF_8).contains("com.xiaomi.miwear.breath"))
        }
        bandThread.join(500)
    }

    @Test
    fun incrementalActivitySkipPolicyProtectsGrowingChunksManualSamplesAndSleep() {
        fun makeFid(tsSec: Long, fileType: Int, subtype: Int, detailType: Int, version: Int = 4): ActivityFileId {
            val flags = ((fileType and 1) shl 7) or ((subtype and 0x1F) shl 2) or (detailType and 0x03)
            val raw = ByteBuffer.allocate(7).order(ByteOrder.LITTLE_ENDIAN)
                .putInt(tsSec.toInt())
                .put(32)
                .put(version.toByte())
                .put(flags.toByte())
                .array()
            return ActivityFileId(raw, tsSec, 32, version, fileType, subtype, detailType)
        }

        val nowSec = 1_797_650_000L
        // 1. DailySummary (0,0,1) must NEVER be skipped even when archived long after tsSec
        val dailySummary = makeFid(nowSec - 10 * 3600L, 0, 0, 1, version = 5)
        assertFalse(MiWearSppSession.shouldSkipArchivedFile(dailySummary, true, emptySet(), nowSec))

        // 2. DailyDetails (0,0,0): MUST verify archive CAPTURE age (archivedAtSec - fid.tsSec >= 1h),
        //    so a stale partial snapshot captured 5 min after fid.tsSec is NEVER skipped even 90 min later!
        val liveDd = makeFid(nowSec - 600L, 0, 0, 0)
        val recentDd = makeFid(nowSec - 4_000L, 0, 0, 0)
        val oldDd = makeFid(nowSec - 5_400L, 0, 0, 0) // started 90 min ago
        val recentHexes = setOf(MiWearCrypto.bytesToHex(liveDd.raw), MiWearCrypto.bytesToHex(recentDd.raw))
        // Stale early capture (captured only 5 min after chunk opened) -> MUST NOT skip!
        assertFalse(MiWearSppSession.shouldSkipArchivedFile(oldDd, true, recentHexes, oldDd.tsSec + 300L))
        assertFalse(MiWearSppSession.shouldSkipArchivedFile(oldDd, false, recentHexes, oldDd.tsSec + 300L))
        // Complete capture (captured 70 min after chunk opened) -> safe to skip when not in newest 2
        assertTrue(MiWearSppSession.shouldSkipArchivedFile(oldDd, true, recentHexes, oldDd.tsSec + 4_200L))
        assertFalse(MiWearSppSession.shouldSkipArchivedFile(recentDd, true, recentHexes, recentDd.tsSec + 4_200L))
        // Un-uploaded (null archive time) -> NEVER skip
        assertFalse(MiWearSppSession.shouldSkipArchivedFile(oldDd, true, recentHexes, null))

        // 3. SleepDetails (0,8,1): fid.tsSec is sleep START -> stale mid-sleep capture (3h after start)
        //    MUST NOT be skipped even 15h later; only skip when captured >=14h after sleep start!
        val sleepFid = makeFid(nowSec - 15 * 3600L, 0, 8, 1, version = 6)
        assertFalse(MiWearSppSession.shouldSkipArchivedFile(sleepFid, true, recentHexes, sleepFid.tsSec + 3 * 3600L))
        assertFalse(MiWearSppSession.shouldSkipArchivedFile(sleepFid, false, recentHexes, sleepFid.tsSec + 3 * 3600L))
        assertTrue(MiWearSppSession.shouldSkipArchivedFile(sleepFid, true, recentHexes, sleepFid.tsSec + 14 * 3600L))
        assertTrue(MiWearSppSession.shouldSkipArchivedFile(sleepFid, false, recentHexes, sleepFid.tsSec + 14 * 3600L))

        // 4. MANUAL_SAMPLES (0,6,0) and SLEEP_STAGES (0,3,0) MUST NEVER be skipped (reused midnight fid / growing)
        val manualSamples = makeFid(nowSec - 24 * 3600L, 0, 6, 0, version = 1)
        val sleepStages = makeFid(nowSec - 5 * 3600L, 0, 3, 0, version = 1)
        assertFalse(MiWearSppSession.shouldSkipArchivedFile(manualSamples, false, recentHexes, nowSec))
        assertFalse(MiWearSppSession.shouldSkipArchivedFile(sleepStages, false, recentHexes, nowSec))

        // 5. Finished TYPE_SPORTS (1, 0x16, 0/1/2) is immutable once uploaded & archived
        val sportDet = makeFid(nowSec - 1_800L, 1, 0x16, 0, version = 9)
        assertTrue(MiWearSppSession.shouldSkipArchivedFile(sportDet, true, recentHexes, nowSec - 600L))
        assertFalse(MiWearSppSession.shouldSkipArchivedFile(sportDet, true, recentHexes, null))

        // 6. Safe ACK guard keeps newest <20m DailyDetails un-acked even when today window is full
        val newestHex = MiWearCrypto.bytesToHex(liveDd.raw)
        assertFalse(MiWearSppSession.isSafeToAckArchived(liveDd, true, newestHex, todayFull = true, nowSec = nowSec))
        assertTrue(MiWearSppSession.isSafeToAckArchived(oldDd, true, newestHex, todayFull = false, nowSec = nowSec))
    }
}
