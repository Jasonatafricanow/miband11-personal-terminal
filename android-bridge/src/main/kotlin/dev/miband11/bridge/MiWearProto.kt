package dev.miband11.bridge

import java.io.ByteArrayOutputStream
import java.nio.ByteBuffer
import java.nio.ByteOrder

/**
 * Zero-dependency Protobuf2 wire encoder/decoder for Xiaomi MiWear commands.
 *
 * Byte-exact port of `xiaomi_proto.py` (Proto2 semantics: default 0/false fields are explicitly serialized).
 */
object MiWearProto {
    private const val WIRE_VARINT = 0
    private const val WIRE_64BIT = 1
    private const val WIRE_LEN = 2
    private const val WIRE_32BIT = 5

    const val CMD_TYPE_AUTH = 1
    const val CMD_TYPE_SYSTEM = 2
    const val CMD_TYPE_WATCHFACE = 4
    const val CMD_TYPE_NOTIFICATION = 7
    const val CMD_TYPE_HEALTH = 8
    const val CMD_TYPE_RPK = 20
    const val CMD_TYPE_DATA_UPLOAD = 22

    const val AUTH_SUBTYPE_NONCE = 26
    const val AUTH_SUBTYPE_AUTH = 27

    const val SYS_SUBTYPE_BATTERY = 1
    const val SYS_SUBTYPE_DEVICE_INFO = 2

    const val WF_SUBTYPE_LIST = 0
    const val WF_SUBTYPE_SET = 1
    const val WF_SUBTYPE_DELETE = 2
    const val WF_SUBTYPE_INSTALL = 4

    const val NOTIF_SUBTYPE_SEND = 0
    const val NOTIF_SUBTYPE_GET_SCREEN_ON = 6
    const val NOTIF_SUBTYPE_SCREEN_ON = 7
    const val NOTIF_SUBTYPE_ICON_REQUEST = 15
    const val NOTIF_SUBTYPE_ICON_QUERY = 16

    const val HEALTH_SUBTYPE_FETCH_TODAY = 1
    const val HEALTH_SUBTYPE_FETCH_PAST = 2
    const val HEALTH_SUBTYPE_FETCH_REQUEST = 3
    const val HEALTH_SUBTYPE_FETCH_ACK = 5
    const val HEALTH_SUBTYPE_GET_SPO2 = 8
    const val HEALTH_SUBTYPE_SET_SPO2 = 9
    const val HEALTH_SUBTYPE_WORKOUT_STATUS = 26
    const val HEALTH_SUBTYPE_WORKOUT_STATUS_V2 = 29
    const val HEALTH_SUBTYPE_WORKOUT_OPEN = 30
    const val HEALTH_SUBTYPE_WORKOUT_LOCATION = 48
    const val HEALTH_SUBTYPE_WORKOUT_STATS_WATCH = 50

    const val WORKOUT_OPEN_OK = 0
    const val WORKOUT_OPEN_NO_PERMISSION = 3
    const val WORKOUT_PROTOCOL_VERSION = 2
    const val GPS_ACCURACY_HIGH = 2
    const val GPS_ACCURACY_UNKNOWN = 10

    const val RPK_SUBTYPE_LIST = 0
    const val RPK_SUBTYPE_INSTALL = 1
    const val RPK_SUBTYPE_INSTALLED = 2
    const val RPK_SUBTYPE_DELETE = 3
    const val RPK_SUBTYPE_LAUNCH = 4
    const val RPK_SUBTYPE_LAUNCHED = 6
    const val RPK_SUBTYPE_SYNC_STATUS = 7
    const val RPK_SUBTYPE_MESSAGE = 8
    const val RPK_SUBTYPE_WEAR_MESSAGE = 9

    const val UPLOAD_SUBTYPE_START = 0
    const val UPLOAD_TYPE_WATCHFACE = 16
    const val UPLOAD_TYPE_FIRMWARE = 32
    const val UPLOAD_TYPE_RPK = 64

    // ---- Low-level Proto2 primitives ----

    private fun writeVarint(out: ByteArrayOutputStream, value: Long) {
        var v = value
        while (true) {
            val b = (v and 0x7FL).toInt()
            v = v ushr 7
            if (v != 0L) out.write(b or 0x80) else {
                out.write(b)
                return
            }
        }
    }

    fun pbVarint(fieldNum: Int, value: Long): ByteArray = ByteArrayOutputStream().apply {
        writeVarint(this, ((fieldNum.toLong() shl 3) or WIRE_VARINT.toLong()))
        writeVarint(this, value)
    }.toByteArray()

    fun pbBool(fieldNum: Int, value: Boolean): ByteArray = pbVarint(fieldNum, if (value) 1L else 0L)

    fun pbFloat(fieldNum: Int, value: Float): ByteArray = ByteArrayOutputStream().apply {
        writeVarint(this, ((fieldNum.toLong() shl 3) or WIRE_32BIT.toLong()))
        val bb = ByteBuffer.allocate(4).order(ByteOrder.LITTLE_ENDIAN).putFloat(value)
        write(bb.array())
    }.toByteArray()

    fun pbDouble(fieldNum: Int, value: Double): ByteArray = ByteArrayOutputStream().apply {
        writeVarint(this, ((fieldNum.toLong() shl 3) or WIRE_64BIT.toLong()))
        val bb = ByteBuffer.allocate(8).order(ByteOrder.LITTLE_ENDIAN).putDouble(value)
        write(bb.array())
    }.toByteArray()

    fun pbBytes(fieldNum: Int, data: ByteArray): ByteArray = ByteArrayOutputStream().apply {
        writeVarint(this, ((fieldNum.toLong() shl 3) or WIRE_LEN.toLong()))
        writeVarint(this, data.size.toLong())
        write(data)
    }.toByteArray()

    fun pbString(fieldNum: Int, text: String): ByteArray = pbBytes(fieldNum, text.toByteArray(Charsets.UTF_8))

    private fun concat(vararg parts: ByteArray): ByteArray {
        val out = ByteArrayOutputStream()
        for (p in parts) out.write(p)
        return out.toByteArray()
    }

    data class PbField(val fieldNum: Int, val wireType: Int, val varint: Long = 0L, val bytes: ByteArray = ByteArray(0))

    fun parseFields(buf: ByteArray): Map<Int, List<PbField>> {
        val res = LinkedHashMap<Int, MutableList<PbField>>()
        var pos = 0
        fun readVarint(): Long {
            var r = 0L
            var shift = 0
            while (pos < buf.size) {
                val b = buf[pos++].toInt() and 0xFF
                r = r or ((b and 0x7F).toLong() shl shift)
                if ((b and 0x80) == 0) return r
                shift += 7
            }
            throw IllegalArgumentException("Truncated varint")
        }
        while (pos < buf.size) {
            val tag = readVarint()
            val fnum = (tag ushr 3).toInt()
            val wtype = (tag and 0x07L).toInt()
            val field = when (wtype) {
                WIRE_VARINT -> PbField(fnum, wtype, varint = readVarint())
                WIRE_64BIT -> {
                    require(pos + 8 <= buf.size) { "Truncated 64-bit field" }
                    val b = buf.copyOfRange(pos, pos + 8)
                    pos += 8
                    PbField(fnum, wtype, bytes = b)
                }
                WIRE_LEN -> {
                    val len = readVarint().toInt()
                    require(len >= 0 && pos + len <= buf.size) { "Truncated len field" }
                    val b = buf.copyOfRange(pos, pos + len)
                    pos += len
                    PbField(fnum, wtype, bytes = b)
                }
                WIRE_32BIT -> {
                    require(pos + 4 <= buf.size) { "Truncated 32-bit field" }
                    val b = buf.copyOfRange(pos, pos + 4)
                    pos += 4
                    PbField(fnum, wtype, bytes = b)
                }
                else -> throw IllegalArgumentException("Unsupported protobuf wire type $wtype")
            }
            res.getOrPut(fnum) { mutableListOf() }.add(field)
        }
        return res
    }

    private fun Map<Int, List<PbField>>.firstVarint(fnum: Int): Long? = this[fnum]?.lastOrNull()?.varint
    private fun Map<Int, List<PbField>>.firstBytes(fnum: Int): ByteArray? = this[fnum]?.lastOrNull()?.bytes
    private fun Map<Int, List<PbField>>.firstString(fnum: Int): String? =
        firstBytes(fnum)?.toString(Charsets.UTF_8)

    // ---- Top-level Command ----

    data class DecodedCommand(
        val cmdType: Int,
        val subtype: Int?,
        val status: Int?,
        val fields: Map<Int, List<PbField>>,
    ) {
        val authBytes: ByteArray? get() = fields.firstBytes(3)
        val systemBytes: ByteArray? get() = fields.firstBytes(4)
        val watchfaceBytes: ByteArray? get() = fields.firstBytes(6)
        val notificationBytes: ByteArray? get() = fields.firstBytes(9)
        val healthBytes: ByteArray? get() = fields.firstBytes(10)
        val rpkBytes: ByteArray? get() = fields.firstBytes(22)
        val dataUploadBytes: ByteArray? get() = fields.firstBytes(24)
    }

    fun encodeCommand(
        cmdType: Int,
        subtype: Int? = null,
        auth: ByteArray? = null,
        system: ByteArray? = null,
        watchface: ByteArray? = null,
        notification: ByteArray? = null,
        health: ByteArray? = null,
        rpk: ByteArray? = null,
        dataUpload: ByteArray? = null,
    ): ByteArray {
        val out = ByteArrayOutputStream()
        out.write(pbVarint(1, cmdType.toLong()))
        if (subtype != null) out.write(pbVarint(2, subtype.toLong()))
        if (auth != null) out.write(pbBytes(3, auth))
        if (system != null) out.write(pbBytes(4, system))
        if (watchface != null) out.write(pbBytes(6, watchface))
        if (notification != null) out.write(pbBytes(9, notification))
        if (health != null) out.write(pbBytes(10, health))
        if (rpk != null) out.write(pbBytes(22, rpk))
        if (dataUpload != null) out.write(pbBytes(24, dataUpload))
        return out.toByteArray()
    }

    fun decodeCommand(payload: ByteArray): DecodedCommand {
        val f = parseFields(payload)
        return DecodedCommand(
            cmdType = (f.firstVarint(1) ?: 0L).toInt(),
            subtype = f.firstVarint(2)?.toInt(),
            status = f.firstVarint(100)?.toInt(),
            fields = f,
        )
    }

    // ---- Auth ----

    fun encodeAuthStep1Nonce(appNonce: ByteArray, deviceId: String = ""): ByteArray {
        val appVerify = if (deviceId.isNotEmpty()) {
            concat(pbBytes(1, appNonce), pbString(2, deviceId))
        } else {
            pbBytes(1, appNonce)
        }
        return encodeCommand(CMD_TYPE_AUTH, AUTH_SUBTYPE_NONCE, auth = pbBytes(30, appVerify))
    }

    fun decodeAuthDeviceVerify(authBytes: ByteArray): Pair<ByteArray, ByteArray>? {
        val dvRaw = parseFields(authBytes).firstBytes(31) ?: return null
        val dv = parseFields(dvRaw)
        val nonce = dv.firstBytes(1) ?: return null
        val mac = dv.firstBytes(2) ?: return null
        return nonce to mac
    }

    fun encodeCompanionDevice(
        phoneName: String = "Android-Bridge",
        phoneApiLevel: Float = 35.0f,
        region: String = "CN",
    ): ByteArray = concat(
        pbVarint(1, 0),
        pbFloat(2, phoneApiLevel),
        pbString(3, phoneName),
        pbVarint(4, 224),
        pbString(5, region),
    )

    fun encodeAuthStep2Confirm(encryptedNonces: ByteArray, encryptedDeviceInfo: ByteArray): ByteArray {
        val appConfirm = concat(pbBytes(1, encryptedNonces), pbBytes(2, encryptedDeviceInfo))
        return encodeCommand(CMD_TYPE_AUTH, AUTH_SUBTYPE_AUTH, auth = pbBytes(32, appConfirm))
    }

    // ---- System ----

    data class BatteryInfo(val level: Int?, val state: Int?)
    data class DeviceInfo(val serialNumber: String, val firmware: String, val model: String)

    fun encodeBatteryRequest(): ByteArray = encodeCommand(CMD_TYPE_SYSTEM, SYS_SUBTYPE_BATTERY)
    fun encodeDeviceInfoRequest(): ByteArray = encodeCommand(CMD_TYPE_SYSTEM, SYS_SUBTYPE_DEVICE_INFO)

    fun decodeSystemBattery(systemBytes: ByteArray): BatteryInfo? {
        val pwrRaw = parseFields(systemBytes).firstBytes(2) ?: return null
        val batRaw = parseFields(pwrRaw).firstBytes(1) ?: return null
        val bat = parseFields(batRaw)
        return BatteryInfo(bat.firstVarint(1)?.toInt(), bat.firstVarint(2)?.toInt())
    }

    fun decodeSystemDeviceInfo(systemBytes: ByteArray): DeviceInfo? {
        val diRaw = parseFields(systemBytes).firstBytes(3) ?: return null
        val di = parseFields(diRaw)
        return DeviceInfo(
            serialNumber = di.firstString(1).orEmpty(),
            firmware = di.firstString(2).orEmpty(),
            model = di.firstString(4).orEmpty(),
        )
    }

    // ---- Health ----

    fun encodeHealthFetchToday(mode: Int = 0): ByteArray =
        encodeCommand(CMD_TYPE_HEALTH, HEALTH_SUBTYPE_FETCH_TODAY, health = pbBytes(5, pbVarint(1, mode.toLong())))

    fun encodeHealthFetchPast(): ByteArray = encodeCommand(CMD_TYPE_HEALTH, HEALTH_SUBTYPE_FETCH_PAST)

    fun encodeHealthRequestFile(fileId7: ByteArray): ByteArray =
        encodeCommand(CMD_TYPE_HEALTH, HEALTH_SUBTYPE_FETCH_REQUEST, health = pbBytes(2, fileId7))

    fun encodeHealthAckFile(fileId7: ByteArray): ByteArray =
        encodeCommand(CMD_TYPE_HEALTH, HEALTH_SUBTYPE_FETCH_ACK, health = pbBytes(3, fileId7))

    fun decodeHealthFileIds(healthBytes: ByteArray): List<ByteArray> {
        val raw = parseFields(healthBytes).firstBytes(2) ?: return emptyList()
        if (raw.isEmpty() || raw.size % 7 != 0) return emptyList()
        return (0 until raw.size step 7).map { i -> raw.copyOfRange(i, i + 7) }
    }

    fun encodeHealthGetSpo2(): ByteArray =
        encodeCommand(CMD_TYPE_HEALTH, HEALTH_SUBTYPE_GET_SPO2)

    fun decodeHealthSpo2Mode(healthBytes: ByteArray): Int? {
        val rawSpo2 = parseFields(healthBytes).firstBytes(7) ?: return null
        return parseFields(rawSpo2).firstVarint(2)?.toInt() ?: 0
    }

    fun encodeHealthSetSpo2(
        mode: Int,
        interval: Int = 0,
        allDayCapable: Int = 1,
        alarmLowEnabled: Boolean = false,
        alarmLowThreshold: Int = 0,
    ): ByteArray {
        val alarmLow = concat(
            pbVarint(1, if (alarmLowEnabled) 1L else 0L),
            pbVarint(2, alarmLowThreshold.coerceAtLeast(0).toLong()),
        )
        val spo2 = concat(
            pbVarint(1, allDayCapable.toLong()),
            pbVarint(2, mode.toLong()),
            pbVarint(3, interval.coerceAtLeast(0).toLong()),
            pbBytes(4, alarmLow),
        )
        return encodeCommand(CMD_TYPE_HEALTH, HEALTH_SUBTYPE_SET_SPO2, health = pbBytes(7, spo2))
    }

    // ---- Connected-GPS & Watch Workout Relay (`wear_fitness.proto`) ----

    data class WorkoutOpenRequest(
        val sport: Int,
        val supportedVersions: Int,
        val mainSport: Int,
    )

    data class WorkoutStatusEvent(
        val status: Int,
        val sport: Int,
        val timestampSec: Long,
        val isV2: Boolean,
    ) {
        val isStarted: Boolean get() = status == 0
        val isPaused: Boolean get() = status == 1
        val isResumed: Boolean get() = status == 2
        val isFinished: Boolean get() = status == 3
    }

    data class WorkoutLiveStats(
        val heartRate: Int,
        val calories: Int,
        val steps: Int,
        val distanceM: Int,
    )

    fun decodeWorkoutOpen(healthBytes: ByteArray): WorkoutOpenRequest? {
        val raw = parseFields(healthBytes).firstBytes(25) ?: return null
        val f = parseFields(raw)
        val sport = (f.firstVarint(1) ?: 0L).toInt()
        val vers = (f.firstVarint(2) ?: WORKOUT_PROTOCOL_VERSION.toLong()).toInt()
        val main = (f.firstVarint(3) ?: sport.toLong()).toInt()
        return WorkoutOpenRequest(sport = sport, supportedVersions = vers, mainSport = main)
    }

    fun decodeWorkoutStatus(healthBytes: ByteArray): WorkoutStatusEvent? {
        val raw = parseFields(healthBytes).firstBytes(20) ?: return null
        val f = parseFields(raw)
        return WorkoutStatusEvent(
            status = (f.firstVarint(4) ?: -1L).toInt(),
            sport = (f.firstVarint(3) ?: 0L).toInt(),
            timestampSec = f.firstVarint(1) ?: 0L,
            isV2 = false,
        )
    }

    fun decodeWorkoutStatusV2(healthBytes: ByteArray): WorkoutStatusEvent? {
        val raw = parseFields(healthBytes).firstBytes(24) ?: return null
        val f = parseFields(raw)
        val sportRaw = f.firstBytes(3)
        val sportType = sportRaw?.let { parseFields(it).firstVarint(1)?.toInt() } ?: 0
        return WorkoutStatusEvent(
            status = (f.firstVarint(1) ?: -1L).toInt(),
            sport = sportType,
            timestampSec = f.firstVarint(2) ?: 0L,
            isV2 = true,
        )
    }

    fun decodeWorkoutLiveStats(healthBytes: ByteArray): WorkoutLiveStats? {
        val raw = parseFields(healthBytes).firstBytes(42) ?: return null
        val f = parseFields(raw)
        return WorkoutLiveStats(
            heartRate = (f.firstVarint(1) ?: 0L).toInt(),
            calories = (f.firstVarint(2) ?: 0L).toInt(),
            steps = (f.firstVarint(3) ?: 0L).toInt(),
            distanceM = (f.firstVarint(4) ?: 0L).toInt(),
        )
    }

    fun encodeWorkoutOpenReply(
        code: Int,
        selectedVersion: Int = WORKOUT_PROTOCOL_VERSION,
        gpsAccuracy: Int = GPS_ACCURACY_HIGH,
    ): ByteArray {
        val reply = concat(
            pbVarint(1, code.toLong()),
            pbVarint(2, selectedVersion.toLong()),
            pbVarint(3, gpsAccuracy.toLong()),
        )
        return encodeCommand(CMD_TYPE_HEALTH, HEALTH_SUBTYPE_WORKOUT_OPEN, health = pbBytes(26, reply))
    }

    fun encodeWorkoutLocation(
        timestampSec: Long,
        latitude: Double,
        longitude: Double,
        altitude: Double = 0.0,
        speedMps: Float = 0f,
        bearingDeg: Float = 0f,
        accuracyM: Float? = null,
    ): ByteArray {
        val out = ByteArrayOutputStream().apply {
            write(pbVarint(1, 2L))
            write(pbVarint(2, timestampSec.coerceAtLeast(0L)))
            write(pbDouble(3, longitude))
            write(pbDouble(4, latitude))
            write(pbDouble(5, altitude))
            write(pbFloat(6, speedMps.coerceAtLeast(0f)))
            write(pbFloat(7, bearingDeg.coerceIn(0f, 360f)))
            if (accuracyM != null && accuracyM > 0f && accuracyM < 100f) {
                write(pbFloat(8, accuracyM))
            }
        }.toByteArray()
        return encodeCommand(CMD_TYPE_HEALTH, HEALTH_SUBTYPE_WORKOUT_LOCATION, health = pbBytes(40, out))
    }

    // ---- RPK ----

    data class RpkAppRef(val appId: String, val sha: ByteArray = ByteArray(0), val name: String = "")

    private fun encodeRpkRef(ref: RpkAppRef): ByteArray =
        if (ref.sha.isNotEmpty()) concat(pbString(1, ref.appId), pbBytes(2, ref.sha)) else pbString(1, ref.appId)

    fun encodeRpkListRequest(): ByteArray = encodeCommand(CMD_TYPE_RPK, RPK_SUBTYPE_LIST)

    fun decodeRpkList(rpkBytes: ByteArray): List<RpkAppRef> {
        val listRaw = parseFields(rpkBytes).firstBytes(1) ?: return emptyList()
        val items = parseFields(listRaw)[1].orEmpty()
        return items.mapNotNull { item ->
            val f = parseFields(item.bytes)
            val id = f.firstString(1).orEmpty()
            if (id.isEmpty()) null else RpkAppRef(id, f.firstBytes(2) ?: ByteArray(0), f.firstString(5).orEmpty())
        }
    }

    fun decodeRpkLaunched(rpkBytes: ByteArray): RpkAppRef? {
        val refRaw = parseFields(rpkBytes).firstBytes(5) ?: return null
        val f = parseFields(refRaw)
        val id = f.firstString(1).orEmpty()
        return if (id.isEmpty()) null else RpkAppRef(id, f.firstBytes(2) ?: ByteArray(0))
    }

    fun decodeRpkMessage(rpkBytes: ByteArray): Pair<RpkAppRef?, ByteArray> {
        val msgRaw = parseFields(rpkBytes).firstBytes(9) ?: return null to ByteArray(0)
        val mf = parseFields(msgRaw)
        val refRaw = mf.firstBytes(1)
        val ref = refRaw?.let {
            val rf = parseFields(it)
            RpkAppRef(rf.firstString(1).orEmpty(), rf.firstBytes(2) ?: ByteArray(0))
        }
        return ref to (mf.firstBytes(2) ?: ByteArray(0))
    }

    fun encodeRpkMessage(ref: RpkAppRef, payload: ByteArray): ByteArray {
        val msg = concat(pbBytes(1, encodeRpkRef(ref)), pbBytes(2, payload))
        return encodeCommand(CMD_TYPE_RPK, RPK_SUBTYPE_MESSAGE, rpk = pbBytes(9, msg))
    }

    fun encodeRpkSyncStatus(ref: RpkAppRef, status: Int = 1): ByteArray {
        val st = concat(pbBytes(1, encodeRpkRef(ref)), pbVarint(2, status.toLong()))
        return encodeCommand(CMD_TYPE_RPK, RPK_SUBTYPE_SYNC_STATUS, rpk = pbBytes(8, st))
    }

    fun encodeRpkLaunch(ref: RpkAppRef, wearPackage: String? = null): ByteArray {
        val launch = concat(pbBytes(1, encodeRpkRef(ref)), pbString(2, wearPackage ?: ref.appId))
        return encodeCommand(CMD_TYPE_RPK, RPK_SUBTYPE_LAUNCH, rpk = pbBytes(6, launch))
    }

    fun encodeRpkInstall(appId: String, versionCode: Int, size: Int): ByteArray {
        val info = concat(pbString(1, appId), pbVarint(2, versionCode.toLong()), pbVarint(3, size.toLong()))
        return encodeCommand(CMD_TYPE_RPK, RPK_SUBTYPE_INSTALL, rpk = pbBytes(2, info))
    }

    fun decodeRpkInstallStatus(rpkBytes: ByteArray): Int? {
        val startRaw = parseFields(rpkBytes).firstBytes(3) ?: return null
        return parseFields(startRaw).firstVarint(1)?.toInt()
    }

    // ---- Watchface & Data Upload (Channel 2 OTA) ----

    fun encodeWatchfaceInstall(wfId: String, size: Int): ByteArray {
        val start = concat(pbString(1, wfId), pbVarint(2, size.toLong()))
        return encodeCommand(CMD_TYPE_WATCHFACE, WF_SUBTYPE_INSTALL, watchface = pbBytes(6, start))
    }

    fun encodeWatchfaceSet(wfId: String): ByteArray =
        encodeCommand(CMD_TYPE_WATCHFACE, WF_SUBTYPE_SET, watchface = pbString(2, wfId))

    fun decodeWatchfaceInstallStatus(wfBytes: ByteArray): Int? =
        parseFields(wfBytes).firstVarint(5)?.toInt()

    data class DataUploadAck(val errno: Int, val resumePos: Int, val chunkSize: Int)

    fun encodeDataUploadRequest(uploadType: Int, md5Bytes: ByteArray, size: Int): ByteArray {
        val req = concat(pbVarint(1, uploadType.toLong()), pbBytes(2, md5Bytes), pbVarint(3, size.toLong()))
        return encodeCommand(CMD_TYPE_DATA_UPLOAD, UPLOAD_SUBTYPE_START, dataUpload = pbBytes(1, req))
    }

    fun decodeDataUploadAck(uploadBytes: ByteArray): DataUploadAck {
        val ackRaw = parseFields(uploadBytes).firstBytes(2) ?: return DataUploadAck(-1, 0, 2048)
        val af = parseFields(ackRaw)
        val err = af.firstVarint(2)?.toInt() ?: 0
        val resume = af.firstVarint(4)?.toInt() ?: 0
        val chunk = (af.firstVarint(5)?.toInt() ?: 2048).coerceAtLeast(128)
        return DataUploadAck(err, resume, chunk)
    }

    // ---- Native Wrist Notification ----

    private fun takeSafe(s: String, maxChars: Int): String {
        if (s.length <= maxChars) return s
        val cut = if (maxChars > 0 && Character.isHighSurrogate(s[maxChars - 1])) maxChars - 1 else maxChars
        return s.substring(0, cut.coerceAtLeast(0))
    }

    fun encodeNotificationPush(
        title: String,
        body: String,
        appName: String = "个人中枢",
        pkg: String = "nodomain.freeyourgadget.gadgetbridge",
        notifId: Int = 1,
        timestamp: String = "",
    ): ByteArray {
        val cleanTitle = takeSafe(title.ifEmpty { appName }, 32)
        val cleanBody = takeSafe(body, 240)
        val n3 = concat(
            pbString(1, pkg.ifEmpty { "nodomain.freeyourgadget.gadgetbridge" }),
            pbString(2, appName.ifEmpty { "个人中枢" }),
            pbString(3, cleanTitle),
            pbString(4, ""),
            pbString(5, cleanBody),
            pbString(6, timestamp),
            pbVarint(7, (notifId and 0x7FFFFFFF).toLong()),
            pbString(12, "miband-$notifId"),
            pbBool(13, false),
        )
        return encodeCommand(CMD_TYPE_NOTIFICATION, NOTIF_SUBTYPE_SEND, notification = pbBytes(3, pbBytes(1, n3)))
    }

    fun encodeNotificationScreenOn(enabled: Boolean = true): ByteArray =
        encodeCommand(CMD_TYPE_NOTIFICATION, NOTIF_SUBTYPE_SCREEN_ON, notification = pbBool(7, enabled))
}
