package dev.miband11.bridge

import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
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
        assertEquals("08081009520e3a0c080110021800220408001000", MiWearCrypto.bytesToHex(MiWearProto.encodeHealthSetSpo2(2)))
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
                                } else if (cmd.cmdType == MiWearProto.CMD_TYPE_RPK && cmd.subtype == MiWearProto.RPK_SUBTYPE_MESSAGE) {
                                    val (_, payload) = MiWearProto.decodeRpkMessage(cmd.rpkBytes!!)
                                    bandReplies.add(payload.toString(Charsets.UTF_8))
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
        }
        bandThread.join(500)
        assertTrue(bandReplies.any { it.contains("com.jason.healthband") && it.contains("19") })
    }
}
