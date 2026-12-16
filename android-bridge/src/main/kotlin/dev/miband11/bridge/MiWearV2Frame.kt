package dev.miband11.bridge

import java.io.ByteArrayOutputStream
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.zip.CRC32

/**
 * Xiaomi MiWear SPPv2 framing, CRC-16/ARC, stream reassembly, and Channel-5 Activity `.bin` assembler.
 *
 * Byte-exact port of `xiaomi_v2.py` and `xiaomi_health.py:ActivityChunkAssembler`.
 */
object MiWearV2Frame {
    val PACKET_PREAMBLE = byteArrayOf(0xA5.toByte(), 0xA5.toByte())
    val V1_VERSION_REQUEST = MiWearCrypto.hexToBytes("badcfe00c00300000000ef")
    const val MIBAND11_RFCOMM_CHANNEL = 5

    const val PACKET_TYPE_NACK = 0
    const val PACKET_TYPE_ACK = 1
    const val PACKET_TYPE_SESSION_CONFIG = 2
    const val PACKET_TYPE_DATA = 3

    const val OPCODE_START_SESSION_REQUEST = 1
    const val OPCODE_START_SESSION_RESPONSE = 2

    const val CHANNEL_PROTOBUF = 1
    const val CHANNEL_DATA = 2
    const val CHANNEL_ACTIVITY = 5

    const val DATA_OPCODE_PLAINTEXT = 1
    const val DATA_OPCODE_ENCRYPTED = 2

    const val MAX_V2_PAYLOAD_LEN = 0xFC00

    /** CRC-16/ARC (poly=0x8005 reflected 0xA001, init=0, xorout=0). */
    fun crc16Arc(payload: ByteArray): Int {
        var crc = 0
        for (b in payload) {
            crc = crc xor (b.toInt() and 0xFF)
            repeat(8) {
                crc = if ((crc and 1) != 0) (crc ushr 1) xor 0xA001 else crc ushr 1
            }
        }
        return crc and 0xFFFF
    }

    fun encodeFrame(packetType: Int, seq: Int, payload: ByteArray): ByteArray {
        val crc = crc16Arc(payload)
        val out = ByteBuffer.allocate(8 + payload.size).order(ByteOrder.LITTLE_ENDIAN)
        out.put(PACKET_PREAMBLE)
        out.put((packetType and 0x0F).toByte())
        out.put((seq and 0xFF).toByte())
        out.putShort((payload.size and 0xFFFF).toShort())
        out.putShort((crc and 0xFFFF).toShort())
        out.put(payload)
        return out.array()
    }

    fun encodeSessionConfigStart(seq: Int = 0): ByteArray {
        val payload = byteArrayOf(
            OPCODE_START_SESSION_REQUEST.toByte(),
            // KEY_VERSION = 01.00.00
            1, 0x03, 0x00, 0x01, 0x00, 0x00,
            // KEY_MAX_PACKET_SIZE = 0xfc00 (64512)
            2, 0x02, 0x00, 0x00, 0xFC.toByte(),
            // KEY_TX_WIN = 0x0020 (32)
            3, 0x02, 0x00, 0x20, 0x00,
            // KEY_SEND_TIMEOUT = 0x2710 (10000ms)
            4, 0x02, 0x00, 0x10, 0x27,
        )
        return encodeFrame(PACKET_TYPE_SESSION_CONFIG, seq, payload)
    }

    fun encodeAckFrame(seq: Int): ByteArray = encodeFrame(PACKET_TYPE_ACK, seq, ByteArray(0))

    fun encodeDataFrame(
        seq: Int,
        channel: Int,
        payload: ByteArray,
        keys: SessionKeys? = null,
        encrypted: Boolean = false,
    ): ByteArray {
        val opcode: Int
        val body: ByteArray
        if (encrypted) {
            val k = requireNotNull(keys) { "Cannot send encrypted V2 frame before session keys are derived" }
            opcode = DATA_OPCODE_ENCRYPTED
            body = k.encryptV2(payload)
        } else {
            opcode = DATA_OPCODE_PLAINTEXT
            body = payload
        }
        val framePayload = ByteArray(2 + body.size)
        framePayload[0] = (channel and 0x0F).toByte()
        framePayload[1] = (opcode and 0xFF).toByte()
        body.copyInto(framePayload, 2)
        return encodeFrame(PACKET_TYPE_DATA, seq, framePayload)
    }
}

data class DecodedV2Frame(
    val packetType: Int,
    val seq: Int,
    val payload: ByteArray,
    val channel: Int? = null,
    val dataOpcode: Int? = null,
    val dataBody: ByteArray? = null,
)

/** Reassembles arbitrary SPP byte chunks into CRC-validated MiWear V2 frames. */
class V2StreamDecoder {
    private val buf = ArrayList<Byte>(256)

    fun feed(chunk: ByteArray): List<DecodedV2Frame> {
        for (b in chunk) buf.add(b)
        val out = mutableListOf<DecodedV2Frame>()
        while (true) {
            if (buf.size < 2) break
            if (buf[0] != MiWearV2Frame.PACKET_PREAMBLE[0] || buf[1] != MiWearV2Frame.PACKET_PREAMBLE[1]) {
                val idx = indexOfPreamble(startFrom = 1)
                if (idx == -1) {
                    val keepTrailing = buf.last() == MiWearV2Frame.PACKET_PREAMBLE[0]
                    buf.clear()
                    if (keepTrailing) buf.add(MiWearV2Frame.PACKET_PREAMBLE[0])
                    break
                }
                dropFront(idx)
                continue
            }
            if (buf.size < 8) break
            val pktType = buf[2].toInt() and 0x0F
            if (pktType !in 0..3) {
                dropFront(1)
                continue
            }
            val seq = buf[3].toInt() and 0xFF
            val plen = (buf[4].toInt() and 0xFF) or ((buf[5].toInt() and 0xFF) shl 8)
            val givenCrc = (buf[6].toInt() and 0xFF) or ((buf[7].toInt() and 0xFF) shl 8)
            if (plen > MiWearV2Frame.MAX_V2_PAYLOAD_LEN) {
                dropFront(1)
                continue
            }
            val total = 8 + plen
            if (buf.size < total) break
            val payload = ByteArray(plen) { i -> buf[8 + i] }
            val calcCrc = MiWearV2Frame.crc16Arc(payload)
            if (calcCrc != givenCrc) {
                dropFront(1)
                continue
            }
            dropFront(total)
            if (pktType == MiWearV2Frame.PACKET_TYPE_DATA && payload.size >= 2) {
                out.add(
                    DecodedV2Frame(
                        packetType = pktType,
                        seq = seq,
                        payload = payload,
                        channel = payload[0].toInt() and 0x0F,
                        dataOpcode = payload[1].toInt() and 0xFF,
                        dataBody = payload.copyOfRange(2, payload.size),
                    ),
                )
            } else {
                out.add(DecodedV2Frame(packetType = pktType, seq = seq, payload = payload))
            }
        }
        return out
    }

    private fun indexOfPreamble(startFrom: Int): Int {
        for (i in startFrom until buf.size - 1) {
            if (buf[i] == MiWearV2Frame.PACKET_PREAMBLE[0] && buf[i + 1] == MiWearV2Frame.PACKET_PREAMBLE[1]) {
                return i
            }
        }
        return -1
    }

    private fun dropFront(n: Int) {
        buf.subList(0, n).clear()
    }
}

data class ActivityFileId(
    val raw: ByteArray,
    val tsSec: Long,
    val tzQtr: Int,
    val version: Int,
    val fileType: Int,
    val subtype: Int,
    val detailType: Int,
) {
    val isValid: Boolean get() = !(tsSec == 0L && version == 0)

    companion object {
        fun fromBytes(raw: ByteArray): ActivityFileId {
            require(raw.size >= 7) { "ActivityFileId requires 7 bytes, got ${raw.size}" }
            val bb = ByteBuffer.wrap(raw, 0, 7).order(ByteOrder.LITTLE_ENDIAN)
            val tsSec = bb.int.toLong() and 0xFFFFFFFFL
            val tzQtr = bb.get().toInt()
            val version = bb.get().toInt() and 0xFF
            val flags = bb.get().toInt() and 0xFF
            return ActivityFileId(
                raw = raw.copyOfRange(0, 7),
                tsSec = tsSec,
                tzQtr = tzQtr,
                version = version,
                fileType = (flags ushr 7) and 1,
                subtype = (flags and 0x7F) ushr 2,
                detailType = flags and 0x03,
            )
        }
    }
}

/** Reassembles Channel-5 activity chunks (`<HH` total/num header) and verifies trailing CRC-32. */
class ActivityChunkAssembler {
    private val out = ByteArrayOutputStream()

    fun reset() {
        out.reset()
    }

    fun addChunk(chunk: ByteArray): Pair<ActivityFileId, ByteArray>? {
        if (chunk.size < 4) return null
        val total = (chunk[0].toInt() and 0xFF) or ((chunk[1].toInt() and 0xFF) shl 8)
        val num = (chunk[2].toInt() and 0xFF) or ((chunk[3].toInt() and 0xFF) shl 8)
        if (num == 1) out.reset()
        out.write(chunk, 4, chunk.size - 4)
        if (num != total) return null

        val data = out.toByteArray()
        reset()
        if (data.size < 12) return null
        val crc = CRC32().apply { update(data, 0, data.size - 4) }.value
        val exp = ByteBuffer.wrap(data, data.size - 4, 4).order(ByteOrder.LITTLE_ENDIAN).int.toLong() and 0xFFFFFFFFL
        if (crc != exp) return null
        return ActivityFileId.fromBytes(data) to data
    }
}
