# Mi Band 11 Headless Android SPPv2 Bridge (`android-bridge/`)

Zero-dependency Kotlin port of the Mi Band 11 (`miwear.watch.q66cn`, firmware `4.100.161`) BT Classic **SPPv2** protocol (`miwear_ble.py` + `xiaomi_v2.py` + `xiaomi_proto.py`), designed as a slim, reusable headless forwarder that pairs with NAS `/api/mobile/*` while letting **Google Health Connect / Google Fit** handle all charts and visualizations.

## What's Inside

| File | Responsibility |
| :--- | :--- |
| `src/main/kotlin/dev/miband11/bridge/MiWearCrypto.kt` | `HKDF-SHA256` session key derivation, inline RFC 3610 `AES-128-CCM` (4B tag, zero BouncyCastle dep), `AES-128-CTR`, AuthKey parser |
| `src/main/kotlin/dev/miband11/bridge/MiWearV2Frame.kt` | `CRC-16/ARC`, V1 wake packet, V2 frame encoder, resilient `V2StreamDecoder`, Channel-5 `ActivityChunkAssembler` (CRC-32) |
| `src/main/kotlin/dev/miband11/bridge/MiWearProto.kt` | Zero-dep Proto2 wire codec for Auth, Battery, Health (`FETCH_TODAY`/`PAST`/`REQUEST`/`ACK`/`SET_SPO2`), RPK (`subtype 4/6/7/8/9`), Native Notifications (with screen-on), DataUpload OTA (RPK/WatchFace), and Connected-GPS workout relay |
| `src/main/kotlin/dev/miband11/bridge/MiWearSppSession.kt` | Complete transport-agnostic SPPv2 session (verified live on Android 15 / OriginOS 5): consumes `SessionConfig seq=0`, atomic V2 TX seq, safe `ackActivityFiles()`, transparent RPK callback, notification forwarding, wireless OTA upload, and on-demand Connected-GPS |
| `src/android/AndroidRfcommProbe.kt` | Android 15 (OriginOS 5 / vivo X Fold5) BT Classic RFCOMM Channel 5 probe & `BluetoothSocketSppTransport` |
| `src/test/kotlin/dev/miband11/bridge/MiWearBridgeProtocolTest.kt` | Byte-for-byte cross-language golden vector tests verified against Python `miband-sync` + full mocked SPPv2 handshake & RPK round-trip |

## Quick Integration Into Any Android App (e.g. Personal Hub)

1. Copy the 4 pure-Kotlin files under `src/main/kotlin/dev/miband11/bridge/` plus `src/android/AndroidRfcommProbe.kt` into your Android app module (zero extra Gradle dependencies!).
2. **Before testing on phone**, temporarily stop the NAS BLE daemon so only one host holds RFCOMM Channel 5:
   ```bash
   systemctl --user stop miband-ble-daemon.service
   ```
3. Run the 10-line RFCOMM probe + AuthKey handshake (reuses your existing 16-byte AuthKey — **do NOT factory-reset or unbind the band**):
   ```kotlin
   val probe = AndroidRfcommProbe.probeAndConnect(btAdapter, bandMac)
   check(probe.ok && probe.socket != null) { probe.log.joinToString("\n") }

   val session = MiWearSppSession(
       transport = BluetoothSocketSppTransport(probe.socket),
       authKey = MiWearCrypto.parseAuthKey(savedAuthKeyHex),
       phoneName = "Android-Bridge",
       onWearRpkMessage = { ref, payload ->
           // Forward straight to NAS POST /api/mobile/band/rpk and return reply bytes
           nasClient.proxyRpk(ref.appId, payload)
       },
   )
   session.authenticate()
   val battery = session.fetchBattery()
   val files = session.fetchActivityBatch()
   if (nasClient.uploadRawBins(files)) {
       session.ackActivityFiles(files.map { it.first })
   }
   ```

## Repository Boundary: Protocol Library vs. Android Host App

This directory (`android-bridge/`) intentionally houses **only the pure-Kotlin, zero-dependency SPPv2 protocol library** (`MiWearCrypto`, `MiWearV2Frame`, `MiWearProto`, `MiWearSppSession` incl. capture-age incremental skip, plus `AndroidRfcommProbe`).

Android UI, foreground service keep-alive, notification listener, **Connected-GPS lifecycle (`BandWorkoutGpsBridge.kt`: 60s watchdog removal, `PAUSE` GPS stop, `25m` accuracy & walking-jogging speed gate in `v1.4.13` / `v1.5.14`)**, Health Connect v2 sync, **Garmin `.FIT`/`.GPX` SAF directory/share dual-push (`SportsTrackSyncManager.kt`, `v1.5.15`)**, and **monotonic `elapsedRealtime()` local 240s SpO2 auto-close, Doze WakeLock & ordered teardown `mode=0` guard (`BandBridgeService.kt`, `v1.5.16`)** live in the companion Android host app repository (`HomeHub-Android`, versioned independently at `v1.5.16`).

## OriginOS 5 / Android 15 Keep-Alive Checklist

- Declare `BLUETOOTH_CONNECT`, `BLUETOOTH_SCAN`, `FOREGROUND_SERVICE`, `FOREGROUND_SERVICE_CONNECTED_DEVICE`, and `POST_NOTIFICATIONS` (`foregroundServiceType="connectedDevice"`).
- Associate the band MAC via `CompanionDeviceManager` (CDM) for OS-level background exemption.
- In OriginOS Settings: allow background high power consumption, enable Auto-start, and lock the app card in Recents.
