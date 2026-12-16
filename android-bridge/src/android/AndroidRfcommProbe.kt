package dev.miband11.bridge.android

import android.annotation.SuppressLint
import android.bluetooth.BluetoothAdapter
import android.bluetooth.BluetoothDevice
import android.bluetooth.BluetoothSocket
import dev.miband11.bridge.MiWearV2Frame
import dev.miband11.bridge.SppTransport
import java.io.InputStream
import java.io.OutputStream
import java.util.UUID

/**
 * Android 15 (vivo X Fold5 / OriginOS 5) Bluetooth Classic RFCOMM Channel 5 probe & [SppTransport].
 *
 * Safety rule: NEVER resets or unbinds Mi Band 11; reuses the existing 16-byte AuthKey.
 * Before connecting on the phone, stop NAS `miband-ble-daemon.service` so only one host holds
 * the RFCOMM Channel 5 link at a time.
 */
object AndroidRfcommProbe {
    val SPP_STANDARD_UUID: UUID = UUID.fromString("00001101-0000-1000-8000-00805F9B34FB")

    data class ProbeResult(
        val ok: Boolean,
        val methodUsed: String,
        val socket: BluetoothSocket? = null,
        val log: List<String> = emptyList(),
    )

    /**
     * Try connecting to Mi Band 11 over BT Classic RFCOMM in order of Android 15 API cleanliness:
     * 1. Public secure SPP UUID (`00001101-...`)
     * 2. Public insecure SPP UUID (`00001101-...`)
     * 3. Cached SDP UUIDs reported by the bonded device
     * 4. Direct RFCOMM Channel 5 (`createInsecureRfcommSocket(5)` / `createRfcommSocket(5)` fallback)
     */
    @SuppressLint("MissingPermission")
    fun probeAndConnect(
        adapter: BluetoothAdapter,
        macAddress: String,
        channel: Int = MiWearV2Frame.MIBAND11_RFCOMM_CHANNEL,
    ): ProbeResult {
        val log = mutableListOf<String>()
        val device: BluetoothDevice = adapter.getRemoteDevice(macAddress.uppercase())
        runCatching { adapter.cancelDiscovery() }

        val attempts = mutableListOf<Pair<String, () -> BluetoothSocket>>(
            "secure-spp-uuid" to { device.createRfcommSocketToServiceRecord(SPP_STANDARD_UUID) },
            "insecure-spp-uuid" to { device.createInsecureRfcommSocketToServiceRecord(SPP_STANDARD_UUID) },
        )

        device.uuids?.mapNotNull { it?.uuid }?.distinct()?.filter { it != SPP_STANDARD_UUID }?.forEach { u ->
            attempts.add("sdp-uuid-$u" to { device.createInsecureRfcommSocketToServiceRecord(u) })
        }

        attempts.add("rfcomm-insecure-ch$channel" to {
            val m = device.javaClass.getMethod("createInsecureRfcommSocket", Int::class.javaPrimitiveType)
            m.invoke(device, channel) as BluetoothSocket
        })
        attempts.add("rfcomm-secure-ch$channel" to {
            val m = device.javaClass.getMethod("createRfcommSocket", Int::class.javaPrimitiveType)
            m.invoke(device, channel) as BluetoothSocket
        })

        for ((name, factory) in attempts) {
            var sock: BluetoothSocket? = null
            try {
                sock = factory()
                sock.connect()
                log.add("OK:$name")
                return ProbeResult(ok = true, methodUsed = name, socket = sock, log = log)
            } catch (e: Exception) {
                log.add("FAIL:$name (${e.javaClass.simpleName}: ${e.message})")
                runCatching { sock?.close() }
            }
        }
        return ProbeResult(ok = false, methodUsed = "none", socket = null, log = log)
    }
}

class BluetoothSocketSppTransport(private val socket: BluetoothSocket) : SppTransport {
    private val input: InputStream = socket.inputStream
    private val output: OutputStream = socket.outputStream

    override fun read(buffer: ByteArray): Int = input.read(buffer)

    override fun write(data: ByteArray) {
        output.write(data)
        output.flush()
    }

    override fun close() {
        runCatching { socket.close() }
    }
}
