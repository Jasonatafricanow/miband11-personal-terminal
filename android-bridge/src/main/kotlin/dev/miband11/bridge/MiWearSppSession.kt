package dev.miband11.bridge

import java.io.Closeable
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.security.MessageDigest
import java.security.SecureRandom
import java.util.concurrent.CompletableFuture
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import java.util.zip.CRC32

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
    private val onWorkoutOpen: ((MiWearProto.WorkoutOpenRequest) -> Unit)? = null,
    private val onWorkoutStatus: ((MiWearProto.WorkoutStatusEvent) -> Unit)? = null,
    private val onWorkoutLiveStats: ((MiWearProto.WorkoutLiveStats) -> Unit)? = null,
    private val onDiagnosticLog: ((String) -> Unit)? = null,
) : Closeable {

    private val decoder = V2StreamDecoder()
    private val activityAssembler = ActivityChunkAssembler()
    private val assemblerLock = Any()
    private val txLock = Any()
    private val seqGen = AtomicInteger(0)
    private val running = AtomicBoolean(false)
    private val rpkStatusSyncedApps = ConcurrentHashMap.newKeySet<String>()

    @Volatile private var appNonce: ByteArray = ByteArray(16)
    @Volatile private var keys: SessionKeys? = null
    @Volatile var isAuthenticated: Boolean = false
        private set
    @Volatile var rpkApps: List<MiWearProto.RpkAppRef> = emptyList()
        private set

    private var readerThread: Thread? = null
    private val pendingAcks = ConcurrentHashMap<Int, CompletableFuture<Boolean>>()
    @Volatile private var v1ReadyFuture: CompletableFuture<Unit>? = null
    @Volatile private var sessionReadyFuture: CompletableFuture<Unit>? = null
    @Volatile private var authFuture: CompletableFuture<Unit>? = null
    @Volatile private var batteryFuture: CompletableFuture<MiWearProto.BatteryInfo?>? = null
    @Volatile private var rpkListFuture: CompletableFuture<List<MiWearProto.RpkAppRef>>? = null
    @Volatile private var rpkInstallFuture: CompletableFuture<Int?>? = null
    @Volatile private var rpkInstalledFuture: CompletableFuture<Unit>? = null
    @Volatile private var wfInstallFuture: CompletableFuture<Int?>? = null
    @Volatile private var dataUploadAckFuture: CompletableFuture<MiWearProto.DataUploadAck>? = null
    @Volatile private var fetchTodayFuture: CompletableFuture<List<ActivityFileId>>? = null
    @Volatile private var fetchPastFuture: CompletableFuture<List<ActivityFileId>>? = null
    @Volatile private var activityFileFuture: CompletableFuture<Pair<ActivityFileId, ByteArray>>? = null

    private data class RawCommandWaiter(
        val expectCmdType: Int,
        val expectSubtype: Int?,
        val future: CompletableFuture<ByteArray>,
    )

    @Volatile private var rawCommandWaiter: RawCommandWaiter? = null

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
        val v1Ready = CompletableFuture<Unit>()
        v1ReadyFuture = v1Ready
        writeRaw(MiWearV2Frame.V1_VERSION_REQUEST)
        // Wait for real band V1 version reply (0xBA 0xDC 0xFE ... 0xEF), with short fallback for mocks
        runCatching { v1Ready.get(minOf(600L, timeoutMs), TimeUnit.MILLISECONDS) }
        v1ReadyFuture = null

        val sReady = CompletableFuture<Unit>()
        sessionReadyFuture = sReady
        // SessionConfig MUST use seq=0 WITHOUT consuming seqGen so the first V2 DATA frame starts at seq=0
        writeRaw(MiWearV2Frame.encodeSessionConfigStart(0))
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

    data class ActivityBatchResult(
        val files: List<Pair<ActivityFileId, ByteArray>>,
        val todayCount: Int,
        val pastCount: Int,
        val skippedCount: Int,
        val ackedSkippedCount: Int,
    )

    /**
     * Fetch one page of Today (and optionally Past) activity `.bin` files.
     * Caller MUST upload returned files to NAS `POST /api/mobile/band/raw-bin` first, and only
     * call [ackActivityFiles] on archived files (>20 min old) AFTER NAS returns `ok: true`!
     */
    fun fetchActivityBatch(
        timeoutMs: Long = 12_000L,
        includePast: Boolean = true,
    ): List<Pair<ActivityFileId, ByteArray>> =
        fetchActivityBatchWithSkip(timeoutMs = timeoutMs, includePast = includePast).files

    /**
     * Incremental activity batch fetch mirroring Python `xiaomi_v2.py` `skip_existing_past`:
     * skips files already fetched on an earlier page of this sync (`alreadyHandledHexes`) and
     * allowlisted immutable files whose archived copy was captured AFTER immutability age
     * (`uploadedArchiveTimeSec`), pacing ACKs (50 ms) so band flash commits cleanly.
     */
    fun fetchActivityBatchWithSkip(
        timeoutMs: Long = 12_000L,
        includePast: Boolean = true,
        alreadyHandledHexes: MutableSet<String> = mutableSetOf(),
        uploadedArchiveTimeSec: (ByteArray) -> Long? = { null },
        ackSkippedArchived: Boolean = false,
        nowSec: Long = System.currentTimeMillis() / 1000L,
    ): ActivityBatchResult {
        val todayFut = CompletableFuture<List<ActivityFileId>>()
        fetchTodayFuture = todayFut
        sendCommand(MiWearProto.encodeHealthFetchToday(0), encrypted = true)
        val todayIds = runCatching { todayFut.get(timeoutMs, TimeUnit.MILLISECONDS) }.getOrDefault(emptyList())

        val pastIds = if (includePast) {
            val pastFut = CompletableFuture<List<ActivityFileId>>()
            fetchPastFuture = pastFut
            sendCommand(MiWearProto.encodeHealthFetchPast(), encrypted = true)
            runCatching { pastFut.get(timeoutMs, TimeUnit.MILLISECONDS) }.getOrDefault(emptyList())
        } else {
            emptyList()
        }

        val todayHexes = todayIds.map { MiWearCrypto.bytesToHex(it.raw) }.toSet()
        val todayFull = todayIds.size >= 10
        val todayDailySorted = todayIds
            .filter { it.fileType == 0 && it.subtype == 0 && it.detailType == 0 }
            .sortedBy { it.tsSec }
        val recentTodayDailyHexes = todayDailySorted.takeLast(2).map { MiWearCrypto.bytesToHex(it.raw) }.toSet()
        val newestLiveDailyHex = todayDailySorted.lastOrNull()?.let { MiWearCrypto.bytesToHex(it.raw) }

        val seen = LinkedHashSet<String>()
        val queue = mutableListOf<ActivityFileId>()
        val skippedToAck = mutableListOf<ActivityFileId>()
        var skippedCount = 0

        for (fid in todayIds + pastIds) {
            val hex = MiWearCrypto.bytesToHex(fid.raw)
            if (!seen.add(hex)) continue
            if (hex in alreadyHandledHexes) {
                skippedCount += 1
                continue
            }
            val isToday = hex in todayHexes
            if (shouldSkipArchivedFile(
                    fid = fid,
                    isToday = isToday,
                    recentTodayDailyHexes = recentTodayDailyHexes,
                    uploadedArchiveTimeSec = uploadedArchiveTimeSec(fid.raw),
                )
            ) {
                skippedCount += 1
                alreadyHandledHexes.add(hex)
                if (ackSkippedArchived && isSafeToAckArchived(
                        fid = fid,
                        isToday = isToday,
                        newestLiveDailyHex = newestLiveDailyHex,
                        todayFull = todayFull,
                        nowSec = nowSec,
                    )
                ) {
                    skippedToAck.add(fid)
                }
                continue
            }
            queue.add(fid)
        }

        var ackedSkippedCount = 0
        for (fid in skippedToAck) {
            sendCommand(MiWearProto.encodeHealthAckFile(fid.raw), encrypted = true)
            ackedSkippedCount += 1
            try {
                Thread.sleep(ACK_PACING_MS)
            } catch (_: InterruptedException) {
                Thread.currentThread().interrupt()
                break
            }
        }

        val files = mutableListOf<Pair<ActivityFileId, ByteArray>>()
        for (fid in queue) {
            val fFut = CompletableFuture<Pair<ActivityFileId, ByteArray>>()
            val downloaded = try {
                synchronized(assemblerLock) {
                    activityAssembler.reset()
                    activityFileFuture = fFut
                }
                sendCommand(MiWearProto.encodeHealthRequestFile(fid.raw), encrypted = true)
                runCatching { fFut.get(timeoutMs, TimeUnit.MILLISECONDS) }.getOrNull()
            } finally {
                synchronized(assemblerLock) {
                    if (activityFileFuture === fFut) {
                        activityFileFuture = null
                    }
                }
            }
            if (downloaded != null) {
                val rxHex = MiWearCrypto.bytesToHex(downloaded.first.raw)
                alreadyHandledHexes.add(rxHex)
                if (!downloaded.first.raw.contentEquals(fid.raw)) {
                    onDiagnosticLog?.invoke(
                        "Activity file mismatch: requested=${MiWearCrypto.bytesToHex(fid.raw)} received=$rxHex",
                    )
                }
                files.add(downloaded)
            }
        }
        return ActivityBatchResult(
            files = files,
            todayCount = todayIds.size,
            pastCount = pastIds.size,
            skippedCount = skippedCount,
            ackedSkippedCount = ackedSkippedCount,
        )
    }

    /** Safe ACK: only call on archived chunks (>20m old) AFTER NAS confirms persistence. */
    fun ackActivityFiles(fileIds: List<ActivityFileId>, nowSec: Long = System.currentTimeMillis() / 1000L) {
        for (fid in fileIds) {
            // Keep the newest <20 min live DailyDetails chunk un-acked so live minutes append safely
            val isLiveDaily = fid.fileType == 0 && fid.subtype == 0 && fid.detailType == 0 && (nowSec - fid.tsSec) < 1200L
            if (isLiveDaily) continue
            sendCommand(MiWearProto.encodeHealthAckFile(fid.raw), encrypted = true)
            try {
                Thread.sleep(ACK_PACING_MS)
            } catch (_: InterruptedException) {
                Thread.currentThread().interrupt()
                break
            }
        }
    }

    fun setSpo2Mode(mode: Int) {
        sendCommand(MiWearProto.encodeHealthSetSpo2(mode), encrypted = true)
    }

    fun setNotificationScreenOn(enabled: Boolean = true) {
        val seq = sendCommand(MiWearProto.encodeNotificationScreenOn(enabled), encrypted = true)
        onDiagnosticLog?.invoke("TX notif screen_on=$enabled seq=$seq")
    }

    fun sendNotification(
        title: String,
        body: String,
        appName: String = "办公护航",
        pkg: String = "nodomain.freeyourgadget.gadgetbridge",
        notifId: Int = 1,
        timestamp: String = "",
    ) {
        val cmdBytes = MiWearProto.encodeNotificationPush(
            title = title,
            body = body,
            appName = appName,
            pkg = pkg,
            notifId = notifId,
            timestamp = timestamp,
        )
        val seq = sendCommand(cmdBytes, encrypted = true)
        onDiagnosticLog?.invoke("TX notif seq=$seq id=$notifId pkg=$pkg bytes=${cmdBytes.size}")
    }

    /**
     * Send an RPK JSON/binary payload to a Vela QuickApp.
     *
     * IMPORTANT: Never emit redundant `SYNC_PHONE_APP_STATUS(CONNECTED)` on replies to incoming
     * wear messages (`syncStatusIfNeeded = false`) — Mi Band 11 Vela `@system.interconnect`
     * re-fires `conn.onopen` on every `status=1` frame, which triggers a ~10 Hz ping-pong storm
     * when the QuickApp queries state inside `onReady()`.
     */
    fun sendRpkMessage(
        ref: MiWearProto.RpkAppRef,
        payload: ByteArray,
        syncStatusIfNeeded: Boolean = false,
    ) {
        if (syncStatusIfNeeded && rpkStatusSyncedApps.add(ref.appId)) {
            sendCommand(MiWearProto.encodeRpkSyncStatus(ref, status = 1), encrypted = true)
        }
        sendCommand(MiWearProto.encodeRpkMessage(ref, payload), encrypted = true)
    }

    fun syncRpkStatus(ref: MiWearProto.RpkAppRef, connected: Boolean = true) {
        if (connected) {
            rpkStatusSyncedApps.add(ref.appId)
        } else {
            rpkStatusSyncedApps.remove(ref.appId)
        }
        sendCommand(MiWearProto.encodeRpkSyncStatus(ref, status = if (connected) 1 else 2), encrypted = true)
    }

    fun launchRpk(packageId: String) {
        val ref = rpkApps.firstOrNull { it.appId == packageId } ?: MiWearProto.RpkAppRef(packageId)
        sendCommand(MiWearProto.encodeRpkLaunch(ref), encrypted = true)
    }

    fun sendWorkoutOpenReply(
        code: Int,
        selectedVersion: Int = MiWearProto.WORKOUT_PROTOCOL_VERSION,
        gpsAccuracy: Int = MiWearProto.GPS_ACCURACY_HIGH,
    ) {
        val seq = sendCommand(
            MiWearProto.encodeWorkoutOpenReply(code = code, selectedVersion = selectedVersion, gpsAccuracy = gpsAccuracy),
            encrypted = true,
        )
        onDiagnosticLog?.invoke("TX WorkoutOpenReply seq=$seq code=$code ver=$selectedVersion acc=$gpsAccuracy")
    }

    fun sendWorkoutLocation(
        timestampSec: Long,
        latitude: Double,
        longitude: Double,
        altitude: Double = 0.0,
        speedMps: Float = 0f,
        bearingDeg: Float = 0f,
        accuracyM: Float? = null,
    ) {
        sendCommand(
            MiWearProto.encodeWorkoutLocation(
                timestampSec = timestampSec,
                latitude = latitude,
                longitude = longitude,
                altitude = altitude,
                speedMps = speedMps,
                bearingDeg = bearingDeg,
                accuracyM = accuracyM,
            ),
            encrypted = true,
        )
    }

    /** Query current Mi Band 11 SpO2 monitoring mode (`0=OFF, 1=SLEEP_ONLY, 2=ALL_DAY`). */
    fun getSpo2Mode(timeoutMs: Long = 4_000L): Int? {
        val reply = sendRawCommandAndWait(
            cmdBytes = MiWearProto.encodeHealthGetSpo2(),
            expectCmdType = MiWearProto.CMD_TYPE_HEALTH,
            expectSubtype = MiWearProto.HEALTH_SUBTYPE_GET_SPO2,
            timeoutMs = timeoutMs,
        ) ?: return null
        val dec = MiWearProto.decodeCommand(reply)
        return dec.healthBytes?.let { MiWearProto.decodeHealthSpo2Mode(it) }
    }

    /**
     * Send an arbitrary NAS-encoded MiWear protobuf command and optionally await the raw decrypted
     * reply matching `(expectCmdType, expectSubtype)` (e.g. `DisplayItems GET/SET (2, 29/30)`).
     */
    fun sendRawCommandAndWait(
        cmdBytes: ByteArray,
        expectCmdType: Int? = null,
        expectSubtype: Int? = null,
        timeoutMs: Long = 5_000L,
    ): ByteArray? {
        val waiter = if (expectCmdType != null) {
            RawCommandWaiter(expectCmdType, expectSubtype, CompletableFuture()).also { rawCommandWaiter = it }
        } else {
            null
        }
        return try {
            val seq = sendCommand(cmdBytes, encrypted = true)
            onDiagnosticLog?.invoke("TX raw cmd seq=$seq bytes=${cmdBytes.size} expect=($expectCmdType,$expectSubtype)")
            waiter?.future?.get(timeoutMs.coerceIn(500L, 20_000L), TimeUnit.MILLISECONDS)
        } finally {
            if (waiter != null && rawCommandWaiter === waiter) {
                rawCommandWaiter = null
            }
        }
    }

    /**
     * Byte-exact Kotlin port of `xiaomi_v2.py:_upload_data_bytes` over `CHANNEL_DATA (2)` with
     * per-chunk V2 ACK/NACK retransmission (up to 3 attempts per chunk).
     */
    fun uploadDataBytes(uploadType: Int, rawBytes: ByteArray, timeoutMs: Long = 45_000L) {
        val md5 = MessageDigest.getInstance("MD5").digest(rawBytes)
        val ackFut = CompletableFuture<MiWearProto.DataUploadAck>()
        dataUploadAckFuture = ackFut
        sendCommand(MiWearProto.encodeDataUploadRequest(uploadType, md5, rawBytes.size), encrypted = true)
        val ack = ackFut.get(minOf(10_000L, timeoutMs), TimeUnit.MILLISECONDS)
        if (ack.errno != 0) {
            error("Band rejected data upload: errno=${ack.errno}")
        }
        val chunkSize = ack.chunkSize.coerceAtLeast(128)
        val resumePos = ack.resumePos.coerceIn(0, rawBytes.size)
        val tailLen = rawBytes.size - resumePos
        val body = ByteBuffer.allocate(2 + 16 + 4 + tailLen).order(ByteOrder.LITTLE_ENDIAN)
            .put(0)
            .put((uploadType and 0xFF).toByte())
            .put(md5)
            .putInt(rawBytes.size)
            .put(rawBytes, resumePos, tailLen)
            .array()
        val crc = CRC32().apply { update(body) }.value
        val payload = ByteBuffer.allocate(body.size + 4).order(ByteOrder.LITTLE_ENDIAN)
            .put(body)
            .putInt(crc.toInt())
            .array()

        val partSize = (chunkSize - 4).coerceAtLeast(64)
        val totalParts = (payload.size + partSize - 1) / partSize
        onDiagnosticLog?.invoke("OTA upload type=$uploadType bytes=${payload.size} parts=$totalParts chunk=$chunkSize")

        for (idx in 0 until totalParts) {
            val partNum = idx + 1
            val start = idx * partSize
            val end = minOf(start + partSize, payload.size)
            val chunk = ByteBuffer.allocate(4 + (end - start)).order(ByteOrder.LITTLE_ENDIAN)
                .putShort(totalParts.toShort())
                .putShort(partNum.toShort())
                .put(payload, start, end - start)
                .array()

            var ackOk = false
            for (attempt in 1..3) {
                val seqAck = CompletableFuture<Boolean>()
                val seq = sendDataChannelChunk(chunk, seqAck)
                val res = runCatching {
                    seqAck.get(minOf(10_000L, timeoutMs), TimeUnit.MILLISECONDS)
                }.getOrNull()
                pendingAcks.remove(seq, seqAck)
                if (res == true) {
                    ackOk = true
                    break
                }
                onDiagnosticLog?.invoke("OTA part $partNum/$totalParts retry=$attempt seq=$seq res=$res")
            }
            if (!ackOk) {
                error("OTA upload failed at part $partNum/$totalParts")
            }
        }
    }

    /** Install or upgrade a Vela `.rpk` directly onto Mi Band 11 over SPPv2. */
    fun installRpk(
        appId: String,
        versionCode: Int,
        rawBytes: ByteArray,
        timeoutMs: Long = 45_000L,
    ): List<MiWearProto.RpkAppRef> {
        val statusFut = CompletableFuture<Int?>()
        val doneFut = CompletableFuture<Unit>()
        rpkInstallFuture = statusFut
        rpkInstalledFuture = doneFut
        sendCommand(MiWearProto.encodeRpkInstall(appId, versionCode, rawBytes.size), encrypted = true)
        val status = statusFut.get(10_000L, TimeUnit.MILLISECONDS)
        if (status != null && status != 0) {
            error("Band rejected RPK install: status=$status")
        }
        uploadDataBytes(MiWearProto.UPLOAD_TYPE_RPK, rawBytes, timeoutMs)
        runCatching { doneFut.get(15_000L, TimeUnit.MILLISECONDS) }
        return runCatching { fetchRpkList(timeoutMs = 8_000L) }.getOrDefault(rpkApps)
    }

    /** Install a WatchFace V2 (`.face`) onto Mi Band 11 over SPPv2. */
    fun installWatchface(
        wfId: String,
        rawBytes: ByteArray,
        activate: Boolean = false,
        timeoutMs: Long = 45_000L,
    ) {
        val statusFut = CompletableFuture<Int?>()
        wfInstallFuture = statusFut
        sendCommand(MiWearProto.encodeWatchfaceInstall(wfId, rawBytes.size), encrypted = true)
        val status = statusFut.get(10_000L, TimeUnit.MILLISECONDS)
        if (status != null && status != 0 && status != 2) {
            error("Band rejected watchface install: status=$status")
        }
        if (status == null || status == 0) {
            uploadDataBytes(MiWearProto.UPLOAD_TYPE_WATCHFACE, rawBytes, timeoutMs)
            Thread.sleep(1_500L)
        }
        if (activate) {
            sendCommand(MiWearProto.encodeWatchfaceSet(wfId), encrypted = true)
            Thread.sleep(500L)
        }
    }

    private fun sendDataChannelChunk(chunk: ByteArray, ackFuture: CompletableFuture<Boolean>): Int {
        synchronized(txLock) {
            val seq = nextSeq()
            pendingAcks[seq] = ackFuture
            val frame = MiWearV2Frame.encodeDataFrame(
                seq = seq,
                channel = MiWearV2Frame.CHANNEL_DATA,
                payload = chunk,
                keys = null,
                encrypted = false,
            )
            transport.write(frame)
            return seq
        }
    }

    private fun nextSeq(): Int = seqGen.getAndIncrement() and 0xFF

    private fun writeRaw(bytes: ByteArray) {
        synchronized(txLock) {
            transport.write(bytes)
        }
    }

    private fun sendCommand(cmdBytes: ByteArray, encrypted: Boolean): Int {
        synchronized(txLock) {
            val seq = nextSeq()
            val frame = MiWearV2Frame.encodeDataFrame(
                seq = seq,
                channel = MiWearV2Frame.CHANNEL_PROTOBUF,
                payload = cmdBytes,
                keys = keys,
                encrypted = encrypted,
            )
            transport.write(frame)
            return seq
        }
    }

    private fun onRxBytes(chunk: ByteArray) {
        val v1Fut = v1ReadyFuture
        if (v1Fut != null && !v1Fut.isDone) {
            for (i in 0 until chunk.size - 2) {
                if (chunk[i] == 0xBA.toByte() && chunk[i + 1] == 0xDC.toByte() && chunk[i + 2] == 0xFE.toByte()) {
                    v1Fut.complete(Unit)
                    break
                }
            }
        }
        for (frame in decoder.feed(chunk)) {
            when (frame.packetType) {
                MiWearV2Frame.PACKET_TYPE_ACK -> {
                    pendingAcks.remove(frame.seq)?.complete(true)
                }
                MiWearV2Frame.PACKET_TYPE_NACK -> {
                    pendingAcks.remove(frame.seq)?.complete(false)
                    onDiagnosticLog?.invoke("RX V2 NACK seq=${frame.seq} len=${frame.payload.size}")
                }
                MiWearV2Frame.PACKET_TYPE_SESSION_CONFIG -> sessionReadyFuture?.complete(Unit)
                MiWearV2Frame.PACKET_TYPE_DATA -> {
                    writeRaw(MiWearV2Frame.encodeAckFrame(frame.seq))
                    handleDataFrame(frame)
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
            val pair = synchronized(assemblerLock) {
                val assembled = activityAssembler.addChunk(body)
                if (assembled != null) assembled to activityFileFuture else null
            }
            pair?.second?.complete(pair.first)
            return
        }
        if (frame.channel != MiWearV2Frame.CHANNEL_PROTOBUF) return
        val cmd = runCatching { MiWearProto.decodeCommand(body) }.getOrNull() ?: return
        val waiter = rawCommandWaiter
        if (waiter != null &&
            cmd.cmdType == waiter.expectCmdType &&
            (waiter.expectSubtype == null || cmd.subtype == waiter.expectSubtype)
        ) {
            waiter.future.complete(body)
        }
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
                when (cmd.subtype) {
                    MiWearProto.HEALTH_SUBTYPE_FETCH_TODAY -> {
                        val ids = MiWearProto.decodeHealthFileIds(hb).map { ActivityFileId.fromBytes(it) }.filter { it.isValid }
                        fetchTodayFuture?.complete(ids)
                    }
                    MiWearProto.HEALTH_SUBTYPE_FETCH_PAST -> {
                        val ids = MiWearProto.decodeHealthFileIds(hb).map { ActivityFileId.fromBytes(it) }.filter { it.isValid }
                        fetchPastFuture?.complete(ids)
                    }
                    MiWearProto.HEALTH_SUBTYPE_WORKOUT_OPEN -> {
                        MiWearProto.decodeWorkoutOpen(hb)?.let { req ->
                            onDiagnosticLog?.invoke("RX WorkoutOpenWatch sport=${req.sport} vers=${req.supportedVersions}")
                            onWorkoutOpen?.invoke(req)
                        }
                    }
                    MiWearProto.HEALTH_SUBTYPE_WORKOUT_STATUS -> {
                        MiWearProto.decodeWorkoutStatus(hb)?.let { ev ->
                            onDiagnosticLog?.invoke("RX WorkoutStatusWatch status=${ev.status} sport=${ev.sport}")
                            onWorkoutStatus?.invoke(ev)
                        }
                    }
                    MiWearProto.HEALTH_SUBTYPE_WORKOUT_STATUS_V2 -> {
                        MiWearProto.decodeWorkoutStatusV2(hb)?.let { ev ->
                            onDiagnosticLog?.invoke("RX WorkoutStatusWatchV2 status=${ev.status} sport=${ev.sport}")
                            onWorkoutStatus?.invoke(ev)
                        }
                    }
                    MiWearProto.HEALTH_SUBTYPE_WORKOUT_STATS_WATCH -> {
                        MiWearProto.decodeWorkoutLiveStats(hb)?.let { st ->
                            onWorkoutLiveStats?.invoke(st)
                        }
                    }
                }
            }
            MiWearProto.CMD_TYPE_WATCHFACE -> {
                val wb = cmd.watchfaceBytes ?: return
                if (cmd.subtype == MiWearProto.WF_SUBTYPE_INSTALL) {
                    wfInstallFuture?.complete(MiWearProto.decodeWatchfaceInstallStatus(wb))
                }
            }
            MiWearProto.CMD_TYPE_DATA_UPLOAD -> {
                val dub = cmd.dataUploadBytes ?: return
                if (cmd.subtype == MiWearProto.UPLOAD_SUBTYPE_START) {
                    val ack = MiWearProto.decodeDataUploadAck(dub)
                    onDiagnosticLog?.invoke("RX DataUpload ACK errno=${ack.errno} resume=${ack.resumePos} chunk=${ack.chunkSize}")
                    dataUploadAckFuture?.complete(ack)
                }
            }
            MiWearProto.CMD_TYPE_NOTIFICATION -> {
                val nbHex = cmd.notificationBytes?.let { MiWearCrypto.bytesToHex(it).take(80) }.orEmpty()
                onDiagnosticLog?.invoke("RX notif cmd subtype=${cmd.subtype} status=${cmd.status} nb=$nbHex")
            }
            MiWearProto.CMD_TYPE_RPK -> {
                val rb = cmd.rpkBytes
                if (cmd.subtype == MiWearProto.RPK_SUBTYPE_INSTALLED) {
                    onDiagnosticLog?.invoke("RX RPK_SUBTYPE_INSTALLED complete")
                    rpkInstalledFuture?.complete(Unit)
                    return
                }
                if (rb == null) return
                when (cmd.subtype) {
                    MiWearProto.RPK_SUBTYPE_LIST -> rpkListFuture?.complete(MiWearProto.decodeRpkList(rb))
                    MiWearProto.RPK_SUBTYPE_INSTALL -> {
                        val st = MiWearProto.decodeRpkInstallStatus(rb)
                        onDiagnosticLog?.invoke("RX RPK_SUBTYPE_INSTALL status=$st")
                        rpkInstallFuture?.complete(st)
                    }
                    MiWearProto.RPK_SUBTYPE_LAUNCHED -> {
                        val ref = MiWearProto.decodeRpkLaunched(rb) ?: return
                        rpkStatusSyncedApps.add(ref.appId)
                        sendCommand(MiWearProto.encodeRpkSyncStatus(ref, status = 1), encrypted = true)
                    }
                    MiWearProto.RPK_SUBTYPE_WEAR_MESSAGE -> {
                        val (ref, payload) = MiWearProto.decodeRpkMessage(rb)
                        if (ref != null && payload.isNotEmpty()) {
                            rpkStatusSyncedApps.add(ref.appId)
                            val reply = onWearRpkMessage?.invoke(ref, payload)
                            if (reply != null) sendRpkMessage(ref, reply, syncStatusIfNeeded = false)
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
        pendingAcks.values.forEach { it.completeExceptionally(ex) }
        pendingAcks.clear()
        v1ReadyFuture?.completeExceptionally(ex)
        sessionReadyFuture?.completeExceptionally(ex)
        authFuture?.completeExceptionally(ex)
        batteryFuture?.completeExceptionally(ex)
        rpkListFuture?.completeExceptionally(ex)
        rpkInstallFuture?.completeExceptionally(ex)
        rpkInstalledFuture?.completeExceptionally(ex)
        wfInstallFuture?.completeExceptionally(ex)
        dataUploadAckFuture?.completeExceptionally(ex)
        fetchTodayFuture?.completeExceptionally(ex)
        fetchPastFuture?.completeExceptionally(ex)
        activityFileFuture?.completeExceptionally(ex)
        rawCommandWaiter?.future?.completeExceptionally(ex)
    }

    override fun close() {
        running.set(false)
        runCatching { transport.close() }
        readerThread?.interrupt()
    }

    companion object {
        internal const val DAILY_DETAILS_IMMUTABLE_AGE_SEC = 3_600L
        internal const val SLEEP_IMMUTABLE_AGE_SEC = 14L * 3_600L
        private const val ACK_PACING_MS = 50L

        /**
         * Strict allowlist skip policy based on archive CAPTURE age (`uploadedArchiveTimeSec - fid.tsSec`),
         * never current wall clock alone:
         * - Prevents skipping & permanently ACKing a stale early snapshot of a still-growing DailyDetails or SleepDetails file.
         * - Never skips DailySummary (0,0,1), MANUAL_SAMPLES (0,6,0 which reuses midnight fid for incremental batches),
         *   SLEEP_STAGES (0,3,*), HR_ALERT (0,9,0), or unknown future file types.
         */
        internal fun shouldSkipArchivedFile(
            fid: ActivityFileId,
            isToday: Boolean,
            recentTodayDailyHexes: Set<String>,
            uploadedArchiveTimeSec: Long?,
        ): Boolean {
            if (uploadedArchiveTimeSec == null || fid.tsSec <= 0L) return false
            val capturedAgeSec = uploadedArchiveTimeSec - fid.tsSec
            // 1) Completed TYPE_SPORTS (fileType=1): band only emits after workout finish; never mutates once archived (>12B)
            if (fid.fileType == 1) return true
            // 2) DailyDetails v4 (0,0,0): only immutable when the archived copy itself was captured >= 1h after chunk start
            if (fid.fileType == 0 && fid.subtype == 0 && fid.detailType == 0) {
                if (capturedAgeSec < DAILY_DETAILS_IMMUTABLE_AGE_SEC) return false
                if (isToday && MiWearCrypto.bytesToHex(fid.raw) in recentTodayDailyHexes) return false
                return true
            }
            // 3) SleepDetails v6 (0,8,*): fid.tsSec is sleep START; only immutable when captured >= 14h after sleep start
            if (fid.fileType == 0 && fid.subtype == 8) {
                return capturedAgeSec >= SLEEP_IMMUTABLE_AGE_SEC
            }
            return false
        }

        internal fun isSafeToAckArchived(
            fid: ActivityFileId,
            isToday: Boolean,
            newestLiveDailyHex: String?,
            todayFull: Boolean,
            nowSec: Long,
        ): Boolean {
            if (fid.tsSec <= 0L) return false
            val ageSec = nowSec - fid.tsSec
            if (!isToday) return ageSec >= 1_800L
            val hex = MiWearCrypto.bytesToHex(fid.raw)
            if (hex == newestLiveDailyHex) {
                return todayFull && ageSec >= 1_200L
            }
            return ageSec >= if (todayFull) 1_200L else 1_800L
        }
    }
}
