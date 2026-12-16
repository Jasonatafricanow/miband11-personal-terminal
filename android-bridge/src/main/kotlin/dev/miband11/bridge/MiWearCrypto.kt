package dev.miband11.bridge

import java.nio.ByteBuffer
import java.nio.ByteOrder
import javax.crypto.Cipher
import javax.crypto.Mac
import javax.crypto.spec.IvParameterSpec
import javax.crypto.spec.SecretKeySpec

/**
 * Byte-exact Kotlin port of Xiaomi MiWear V2 session cryptography (`miwear_ble.py` & `xiaomi_v2.py`).
 *
 * Uses only standard JCA (`HmacSHA256`, `AES/ECB/NoPadding`, `AES/CTR/NoPadding`) with an inline
 * RFC 3610 AES-128-CCM (4-byte tag) implementation so it runs identically on Android 10–15 and JVM
 * with zero third-party crypto dependencies.
 */
object MiWearCrypto {
    private val AUTHKEY_0X_RE = Regex("""0[xX]([0-9a-fA-F]{32})\b""")
    private val AUTHKEY_RAW_RE = Regex("""\b([0-9a-fA-F]{32})\b""")
    private val HKDF_INFO = "miwear-auth".toByteArray(Charsets.UTF_8)

    fun parseAuthKey(text: String): ByteArray {
        val cleaned = text.trim()
        val m1 = AUTHKEY_0X_RE.find(cleaned)
        if (m1 != null) return hexToBytes(m1.groupValues[1])
        val m2 = AUTHKEY_RAW_RE.find(cleaned)
        if (m2 != null) return hexToBytes(m2.groupValues[1])
        throw IllegalArgumentException("No valid 32-hex-char (16-byte) Xiaomi AuthKey found")
    }

    fun redactAuthKey(key: ByteArray): String {
        val h = bytesToHex(key)
        return if (h.length >= 8) "0x${h.take(4)}****${h.takeLast(4)}" else "0x****"
    }

    fun hmacSha256(key: ByteArray, data: ByteArray): ByteArray {
        val mac = Mac.getInstance("HmacSHA256")
        mac.init(SecretKeySpec(key, "HmacSHA256"))
        return mac.doFinal(data)
    }

    /**
     * Derive MiWear session keys via HKDF-SHA256:
     * - `salt = appNonce + deviceNonce`
     * - `prk  = HMAC-SHA256(key = salt, msg = secretKey)`
     * - `okm  = HKDF-Expand(prk, info = "miwear-auth", len = 64)`
     */
    fun deriveSessionKeys(
        secretKey: ByteArray,
        appNonce: ByteArray,
        deviceNonce: ByteArray,
    ): SessionKeys {
        require(secretKey.size == 16) { "Expected 16-byte secretKey, got ${secretKey.size}" }
        val salt = appNonce + deviceNonce
        val prk = hmacSha256(salt, secretKey)
        val okm = ByteArray(64)
        var prev = ByteArray(0)
        var offset = 0
        var counter = 1
        while (offset < 64) {
            val input = ByteArray(prev.size + HKDF_INFO.size + 1)
            prev.copyInto(input, 0)
            HKDF_INFO.copyInto(input, prev.size)
            input[prev.size + HKDF_INFO.size] = counter.toByte()
            prev = hmacSha256(prk, input)
            val take = minOf(prev.size, 64 - offset)
            prev.copyInto(okm, offset, 0, take)
            offset += take
            counter++
        }
        return SessionKeys(
            decryptionKey = okm.copyOfRange(0, 16),
            encryptionKey = okm.copyOfRange(16, 32),
            decryptionNonce = okm.copyOfRange(32, 36),
            encryptionNonce = okm.copyOfRange(36, 40),
        )
    }

    fun aesCtrCrypt(key: ByteArray, iv: ByteArray, data: ByteArray): ByteArray {
        if (data.isEmpty()) return ByteArray(0)
        val cipher = Cipher.getInstance("AES/CTR/NoPadding")
        cipher.init(Cipher.ENCRYPT_MODE, SecretKeySpec(key, "AES"), IvParameterSpec(iv))
        return cipher.doFinal(data)
    }

    /**
     * Pure-JCA RFC 3610 AES-128-CCM encryption with 12-byte nonce (`L = 3`) and `tagLen = 4`.
     * Byte-exact match to Python `cryptography.hazmat.primitives.ciphers.aead.AESCCM(key, tag_length=4)`.
     */
    fun aesCcmEncrypt(
        key: ByteArray,
        nonce12: ByteArray,
        plaintext: ByteArray,
        aad: ByteArray = ByteArray(0),
        tagLen: Int = 4,
    ): ByteArray {
        require(key.size == 16) { "AES-128 key must be 16 bytes" }
        require(nonce12.size == 12) { "CCM nonce must be 12 bytes (L=3)" }
        require(tagLen in intArrayOf(4, 6, 8, 10, 12, 14, 16)) { "Invalid CCM tagLen=$tagLen" }

        val ecb = Cipher.getInstance("AES/ECB/NoPadding")
        ecb.init(Cipher.ENCRYPT_MODE, SecretKeySpec(key, "AES"))

        val q = 3 // 15 - nonce12.size
        val mPrime = (tagLen - 2) / 2
        val qPrime = q - 1
        val flagsB0 = ((if (aad.isNotEmpty()) 0x40 else 0x00) or (mPrime shl 3) or qPrime).toByte()

        // 1. CBC-MAC starting with B_0
        val b0 = ByteArray(16)
        b0[0] = flagsB0
        nonce12.copyInto(b0, 1, 0, 12)
        val pLen = plaintext.size
        b0[13] = ((pLen ushr 16) and 0xFF).toByte()
        b0[14] = ((pLen ushr 8) and 0xFF).toByte()
        b0[15] = (pLen and 0xFF).toByte()

        var x = ecb.doFinal(b0)

        fun cbcUpdate(bytes: ByteArray) {
            var pos = 0
            while (pos < bytes.size) {
                val block = ByteArray(16)
                val take = minOf(16, bytes.size - pos)
                for (i in 0 until take) {
                    block[i] = (x[i].toInt() xor bytes[pos + i].toInt()).toByte()
                }
                for (i in take until 16) {
                    block[i] = x[i]
                }
                x = ecb.doFinal(block)
                pos += take
            }
        }

        if (aad.isNotEmpty()) {
            require(aad.size < 0xFF00) { "AAD >= 65280 bytes unsupported" }
            val aadEncoded = ByteArray(2 + aad.size)
            aadEncoded[0] = ((aad.size ushr 8) and 0xFF).toByte()
            aadEncoded[1] = (aad.size and 0xFF).toByte()
            aad.copyInto(aadEncoded, 2)
            cbcUpdate(aadEncoded)
        }
        if (plaintext.isNotEmpty()) {
            cbcUpdate(plaintext)
        }
        val macT = x.copyOfRange(0, tagLen)

        // 2. CTR keystream blocks A_0 (for tag) and A_1..A_k (for plaintext)
        fun ctrBlock(counter: Int): ByteArray {
            val a = ByteArray(16)
            a[0] = qPrime.toByte()
            nonce12.copyInto(a, 1, 0, 12)
            a[13] = ((counter ushr 16) and 0xFF).toByte()
            a[14] = ((counter ushr 8) and 0xFF).toByte()
            a[15] = (counter and 0xFF).toByte()
            return ecb.doFinal(a)
        }

        val s0 = ctrBlock(0)
        val out = ByteArray(plaintext.size + tagLen)
        var pos = 0
        var blockIdx = 1
        while (pos < plaintext.size) {
            val s = ctrBlock(blockIdx++)
            val take = minOf(16, plaintext.size - pos)
            for (i in 0 until take) {
                out[pos + i] = (plaintext[pos + i].toInt() xor s[i].toInt()).toByte()
            }
            pos += take
        }
        for (i in 0 until tagLen) {
            out[plaintext.size + i] = (macT[i].toInt() xor s0[i].toInt()).toByte()
        }
        return out
    }

    fun hexToBytes(hex: String): ByteArray {
        val clean = hex.replace(" ", "").trim()
        require(clean.length % 2 == 0) { "Hex string must have even length" }
        return ByteArray(clean.length / 2) { i ->
            clean.substring(i * 2, i * 2 + 2).toInt(16).toByte()
        }
    }

    fun bytesToHex(bytes: ByteArray): String = buildString(bytes.size * 2) {
        for (b in bytes) {
            val v = b.toInt() and 0xFF
            append("0123456789abcdef"[v ushr 4])
            append("0123456789abcdef"[v and 0x0F])
        }
    }
}

data class SessionKeys(
    val decryptionKey: ByteArray,
    val encryptionKey: ByteArray,
    val decryptionNonce: ByteArray,
    val encryptionNonce: ByteArray,
) {
    fun makeCcmNonce(baseNonce4: ByteArray, counter: Int): ByteArray {
        val buf = ByteBuffer.allocate(12).order(ByteOrder.LITTLE_ENDIAN)
        buf.put(baseNonce4, 0, 4)
        buf.putInt(0)
        buf.putInt(counter)
        return buf.array()
    }

    fun encryptCcm(plaintext: ByteArray, counter: Int, aad: ByteArray = ByteArray(0)): ByteArray =
        MiWearCrypto.aesCcmEncrypt(encryptionKey, makeCcmNonce(encryptionNonce, counter), plaintext, aad, tagLen = 4)

    fun encryptV2(plaintext: ByteArray): ByteArray =
        MiWearCrypto.aesCtrCrypt(encryptionKey, encryptionKey, plaintext)

    fun decryptV2(ciphertext: ByteArray): ByteArray =
        MiWearCrypto.aesCtrCrypt(decryptionKey, decryptionKey, ciphertext)
}
