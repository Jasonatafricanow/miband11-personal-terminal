package dev.miband11.bridge

import java.io.Closeable
import java.security.SecureRandom
import java.util.concurrent.CompletableFuture
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger

/**
 * Minimal byte-stream transport abstraction implemented by Android RFCOMM `BluetoothSocket`
 * (or in-memory pipes in unit tests).
 */
interface SppTransport : Closeable {
    fun read(buffer: ByteArray): Int
    fun write(data: ByteArray)
}

/**
 * Headless, transparent MiWear SPPv2 bridge session for Mi Band 11 (firmware 4.100.161).
 *
 * Keeps zero business logic on Android:
 * - Authenticates over RFCOMM Channel 5 using the existing 16-byte AuthKey (no band reset!)
 * - Forwards incoming Vela RPK messages (`CMD_TYPE_RPK / subtype=9`) to NAS `/api/mobile/band/rpk`
 * - Downloads raw `.bin` activity files via paginated `FETCH_TODAY`/`FETCH_PAST` and only sends
 *   `FETCH_ACK` after the caller confirms NAS persisted the `.bin` (leaving newest <20m live chunk un-acked)
 * - Executes NAS outbox commands (`desk_alert`, `set_spo2_mode`, `push_rpk`, `launch_rpk`)
 */
class MiWearSppSession(
    private val transport: SppTransport,
    private val authKey: ByteArray,
    private val phoneName: String = "Android-Bridge",
    private val phoneApiLevel: Float = 35.0f,
    private val onWearRpkMessage: ((MiWearProto.RpkAppRef, ByteArray) -> ByteArray?)? = null,
) : Closeable {

    private val decoder = V2StreamDecoder()
    private val activityAssembler = ActivityChunkAssembler()
    private val txLock = Any()
    private val seqGen = AtomicInteger(0)
    private val running = AtomicBoolean(false)

    @Volatile private var appNonce: ByteArray = ByteArray(16)
    @Volatile private var keys: SessionKeys? = null
    @Volatile var isAuthenticated: Boolean = false
        private set
    @Volatile var rpkApps: List<MiWearProto.RpkAppRef> = emptyList()
        private set

    private var readerThread: Thread? = null
    @Volatile private var sessionReadyFuture: CompletableFuture<Unit>? = null
    @Volatile private var authFuture: CompletableFuture<Unit>? = null
    @Volatile private var batteryFuture: CompletableFuture<MiWearProto.BatteryInfo?>? = null
    @Volatile private var rpkListFuture: CompletableFuture<List<MiWearProto.RpkAppRef>>? = null
    @Volatile private var fetchTodayFuture: CompletableFuture<List<ActivityFileId>>? = null
    @Volatile private var fetchPastFuture: CompletableFuture<List<ActivityFileId>>? = null
    @Volatile private var activityFileFuture: CompletableFuture<Pair<ActivityFileId, ByteArray>>? = null

    fun startReader() {
        if (!running.compareAndSet(false, true)) return
        readerThread = Thread({
            val buf = ByteArray(4096)
            try {
                while (running.get()) {
                    val n = transport.read(buf)
                    if (n <= 0) break
                    onRxBytes(buf.copyOfRange(0, n))
                }
            } catch (_: Exception) {
                // Socket closed
            } finally {
                running.set(false)
                failPending("SPP transport closed")
            }
        }, "miband-sppv2-rx").apply {
            isDaemon = true
            start()
        }
    }

    fun authenticate(timeoutMs: Long = 10_000L, fixedAppNonce: ByteArray? = null) {
        startReader()
        val sReady = CompletableFuture<Unit>()
        sessionReadyFuture = sReady
        writeRaw(MiWearV2Frame.V1_VERSION_REQUEST)
        Thread.sleep(150)
        writeRaw(MiWearV2Frame.encodeSessionConfigStart(nextSeq()))
        sReady.get(timeoutMs, TimeUnit.MILLISECONDS)

        val nonce = fixedAppNonce ?: ByteArray(16).also { SecureRandom().nextBytes(it) }
        appNonce = nonce
        val aFut = CompletableFuture<Unit>()
        authFuture = aFut
        sendCommand(MiWearProto.encodeAuthStep1Nonce(nonce), encrypted = false)
        aFut.get(timeoutMs, TimeUnit.MILLISECONDS)
    }

    fun fetchBattery(timeoutMs: Long = 5_000L): MiWearProto.BatteryInfo? {
        val fut = CompletableFuture<MiWearProto.BatteryInfo?>()
        batteryFuture = fut
        sendCommand(MiWearProto.encodeBatteryRequest(), encrypted = true)
        return fut.get(timeoutMs, TimeUnit.MILLISECONDS)
    }

    fun fetchRpkList(timeoutMs: Long = 5_000L): List<MiWearProto.RpkAppRef> {
        val fut = CompletableFuture<List<MiWearProto.RpkAppRef>>()
        rpkListFuture = fut
        sendCommand(MiWearProto.encodeRpkListRequest(), encrypted = true)
        val list = fut.get(timeoutMs, TimeUnit.MILLISECONDS)
        rpkApps = list
        return list
    }

    /**
     * Fetch one page of Today + Past activity `.bin` files.
     * Caller MUST upload returned files to NAS `POST /api/mobile/band/raw-bin` first, and only
     * call [ackActivityFiles] on archived files (>20 min old) AFTER NAS returns `ok: true`!
     */
    fun fetchActivityBatch(timeoutMs: Long = 12_000L): List<Pair<ActivityFileId, ByteArray>> {
        val todayFut = CompletableFuture<List<ActivityFileId>>()
        fetchTodayFuture = todayFut
        sendCommand(MiWearProto.encodeHealthFetchToday(0), encrypted = true)
        val todayIds = runCatching { todayFut.get(timeoutMs, TimeUnit.MILLISECONDS) }.getOrDefault(emptyList())

        val pastFut = CompletableFuture<List<ActivityFileId>>()
        fetchPastFuture = pastFut
        sendCommand(MiWearProto.encodeHealthFetchPast(), encrypted = true)
        val pastIds = runCatching { pastFut.get(timeoutMs, TimeUnit.MILLISECONDS) }.getOrDefault(emptyList())

        val seen = LinkedHashSet<String>()
        val orderedIds = buildList {
            for (fid in todayIds + pastIds) {
                val hex = MiWearCrypto.bytesToHex(fid.raw)
                if (seen.add(hex)) add(fid)
            }
        }
        val files = mutableListOf<Pair<ActivityFileId, ByteArray>>()
        for (fid in orderedIds) {
            val fFut = CompletableFuture<Pair<ActivityFileId, ByteArray>>()
            activityFileFuture = fFut
            sendCommand(MiWearProto.encodeHealthRequestFile(fid.raw), encrypted = true)
            val downloaded = runCatching { fFut.get(timeoutMs, TimeUnit.MILLISECONDS) }.getOrNull()
            if (downloaded != null) files.add(downloaded)
        }
        return files
    }

    /** Safe ACK: only call on archived chunks (>20m old) AFTER NAS confirms persistence. */
    fun ackActivityFiles(fileIds: List<ActivityFileId>, nowSec: Long = System.currentTimeMillis() / 1000L) {
        for (fid in fileIds) {
            // Keep the newest <20 min live DailyDetails chunk un-acked so live minutes append safely
            val isLiveDaily = fid.fileType == 0 && fid.subtype == 0 && fid.detailType == 0 && (nowSec - fid.tsSec) < 1200L
            if (isLiveDaily) continue
            sendCommand(MiWearProto.encodeHealthAckFile(fid.raw), encrypted = true)
        }
    }

    fun setSpo2Mode(mode: Int) {
        sendCommand(MiWearProto.encodeHealthSetSpo2(mode), encrypted = true)
    }

    fun sendNotification(title: String, body: String, appName: String = "办公护航", notifId: Int = 1, timestamp: String = "") {
        sendCommand(MiWearProto.encodeNotificationPush(title, body, appName = appName, notifId = notifId, timestamp = timestamp), encrypted = true)
    }

    fun sendRpkMessage(ref: MiWearProto.RpkAppRef, payload: ByteArray) {
        sendCommand(MiWearProto.encodeRpkSyncStatus(ref, status = 1), encrypted = true)
        sendCommand(MiWearProto.encodeRpkMessage(ref, payload), encrypted = true)
    }

    fun launchRpk(packageId: String) {
        val ref = rpkApps.firstOrNull { it.appId == packageId } ?: MiWearProto.RpkAppRef(packageId)
        sendCommand(MiWearProto.encodeRpkLaunch(ref), encrypted = true)
    }

    private fun nextSeq(): Int = seqGen.getAndIncrement() and 0xFF

    private fun writeRaw(bytes: ByteArray) {
        synchronized(txLock) {
            transport.write(bytes)
        }
    }

    private fun sendCommand(cmdBytes: ByteArray, encrypted: Boolean) {
        val frame = MiWearV2Frame.encodeDataFrame(
            seq = nextSeq(),
            channel = MiWearV2Frame.CHANNEL_PROTOBUF,
            payload = cmdBytes,
            keys = keys,
            encrypted = encrypted,
        )
        writeRaw(frame)
    }

    private fun onRxBytes(chunk: ByteArray) {
        for (frame in decoder.feed(chunk)) {
            when (frame.packetType) {
                MiWearV2Frame.PACKET_TYPE_SESSION_CONFIG -> sessionReadyFuture?.complete(Unit)
                MiWearV2Frame.PACKET_TYPE_DATA -> {
                    handleDataFrame(frame)
                    writeRaw(MiWearV2Frame.encodeAckFrame(frame.seq))
                }
            }
        }
    }

    private fun handleDataFrame(frame: DecodedV2Frame) {
        var body = frame.dataBody ?: return
        if (frame.dataOpcode == MiWearV2Frame.DATA_OPCODE_ENCRYPTED) {
            val k = keys ?: return
            body = k.decryptV2(body)
        }
        if (frame.channel == MiWearV2Frame.CHANNEL_ACTIVITY) {
            val assembled = activityAssembler.addChunk(body)
            if (assembled != null) activityFileFuture?.complete(assembled)
            return
        }
        if (frame.channel != MiWearV2Frame.CHANNEL_PROTOBUF) return
        val cmd = runCatching { MiWearProto.decodeCommand(body) }.getOrNull() ?: return
        dispatchCommand(cmd)
    }

    private fun dispatchCommand(cmd: MiWearProto.DecodedCommand) {
        when (cmd.cmdType) {
            MiWearProto.CMD_TYPE_AUTH -> handleAuth(cmd)
            MiWearProto.CMD_TYPE_SYSTEM -> {
                val sb = cmd.systemBytes ?: return
                if (cmd.subtype == MiWearProto.SYS_SUBTYPE_BATTERY) {
                    batteryFuture?.complete(MiWearProto.decodeSystemBattery(sb))
                }
            }
            MiWearProto.CMD_TYPE_HEALTH -> {
                val hb = cmd.healthBytes ?: return
                val ids = MiWearProto.decodeHealthFileIds(hb).map { ActivityFileId.fromBytes(it) }.filter { it.isValid }
                when (cmd.subtype) {
                    MiWearProto.HEALTH_SUBTYPE_FETCH_TODAY -> fetchTodayFuture?.complete(ids)
                    MiWearProto.HEALTH_SUBTYPE_FETCH_PAST -> fetchPastFuture?.complete(ids)
                }
            }
            MiWearProto.CMD_TYPE_RPK -> {
                val rb = cmd.rpkBytes ?: return
                when (cmd.subtype) {
                    MiWearProto.RPK_SUBTYPE_LIST -> rpkListFuture?.complete(MiWearProto.decodeRpkList(rb))
                    MiWearProto.RPK_SUBTYPE_LAUNCHED -> {
                        val ref = MiWearProto.decodeRpkLaunched(rb) ?: return
                        sendCommand(MiWearProto.encodeRpkSyncStatus(ref, status = 1), encrypted = true)
                    }
                    MiWearProto.RPK_SUBTYPE_WEAR_MESSAGE -> {
                        val (ref, payload) = MiWearProto.decodeRpkMessage(rb)
                        if (ref != null && payload.isNotEmpty()) {
                            val reply = onWearRpkMessage?.invoke(ref, payload)
                            if (reply != null) sendRpkMessage(ref, reply)
                        }
                    }
                }
            }
        }
    }

    private fun handleAuth(cmd: MiWearProto.DecodedCommand) {
        val ab = cmd.authBytes
        if (cmd.subtype == MiWearProto.AUTH_SUBTYPE_NONCE && ab != null) {
            val dv = MiWearProto.decodeAuthDeviceVerify(ab)
            if (dv == null) {
                authFuture?.completeExceptionally(IllegalStateException("Missing DeviceVerify nonce/hmac"))
                return
            }
            val (devNonce, devHmac) = dv
            val sk = MiWearCrypto.deriveSessionKeys(authKey, appNonce, devNonce)
            val expected = MiWearCrypto.hmacSha256(sk.decryptionKey, devNonce + appNonce)
            if (!expected.contentEquals(devHmac)) {
                authFuture?.completeExceptionally(SecurityException("Watch HMAC mismatch (AuthKey wrong)"))
                return
            }
            keys = sk
            val encNonces = MiWearCrypto.hmacSha256(sk.encryptionKey, appNonce + devNonce)
            val compDev = MiWearProto.encodeCompanionDevice(phoneName, phoneApiLevel, "CN")
            val encDev = sk.encryptCcm(compDev, 0)
            sendCommand(MiWearProto.encodeAuthStep2Confirm(encNonces, encDev), encrypted = false)
            return
        }
        if (cmd.subtype == MiWearProto.AUTH_SUBTYPE_AUTH) {
            isAuthenticated = true
            authFuture?.complete(Unit)
        }
    }

    private fun failPending(msg: String) {
        val ex = IllegalStateException(msg)
        sessionReadyFuture?.completeExceptionally(ex)
        authFuture?.completeExceptionally(ex)
        batteryFuture?.completeExceptionally(ex)
        rpkListFuture?.completeExceptionally(ex)
        fetchTodayFuture?.completeExceptionally(ex)
        fetchPastFuture?.completeExceptionally(ex)
        activityFileFuture?.completeExceptionally(ex)
    }

    override fun close() {
        running.set(false)
        runCatching { transport.close() }
        readerThread?.interrupt()
    }
}
