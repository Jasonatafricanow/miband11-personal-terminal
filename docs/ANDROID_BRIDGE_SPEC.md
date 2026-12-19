# Mi Band 11 × HomeHub-Android 桥接与协议移植规范（方案 A · Stage 2A & 2B 已实机上线）

本文档为 **「中枢」原生 Android App（`HomeHub-Android`, Android 15 / OriginOS 5）** 接管小米手环 11 与接入 **Google Health Connect** 的端到端技术规范。

> **落地状态（2026-12-16 实机验收通过）**：Stage 2A（NAS 网关代理 + Health Connect `schemaVersion: 2` 幂等双写）与 Stage 2B（手机无头 SPPv2 蓝牙直连 + 通知转发 + 无线 RPK/表盘 OTA + 按需 Connected-GPS + 7 源全天行为时间轴）均已在 Android 15 真机全链路通连上线，**Gadgetbridge 已正式退役**。

采用 **方案 A（双份数据 + 单一业务真相 + 极简手机蓝牙透传桥）**：
- **数据双份**：NAS `health_raw.db` + `raw_bin/` 永久保存完整原始健康档案，手机端通过增量 API 幂等双写进 **Android Health Connect**（Google Fit 直接可见）。
- **逻辑单份**：饮食、补剂、睡眠生物日、WorkBench、DeskCoach、智能静息血氧调度全部保留在 NAS Python 端；Android 端只实现 **~400 行极简 SPPv2 透传桥**，零业务分叉。

---

## 一、NAS 网关挂载（10 行接入现有 `nas-gateway:8780`）

`miband-football-web.service`（NAS `:8788`）现已上线 `/api/mobile/*` 全套接口。
在 `HomeHub-Android/nas-gateway/gateway.py` 中新增一条上游目标，复用现有的 **LAN + Tailscale IP 白名单 + WorkBench Owner Token** 鉴权：

```python
MIBAND_TARGET = os.environ.get("HUB_MIBAND_TARGET", "127.0.0.1:8788")
```

路由前缀映射：
- `GET/POST /_miband/api/mobile/*` → 转发至 `127.0.0.1:8788/api/mobile/*`（`:8788` 自动信任同机 `127.0.0.1` 回环转发；如直连 LAN `:8788` 则携带 `Authorization: Bearer <MIBAND_PRESENCE_TOKEN>` 或 `X-Presence-Token`）。

---

## 二、NAS Mobile Bridge HTTP API 契约（Stage 2A 已部署上线）

### 1. `GET /api/mobile/health/export`（Health Connect 增量同步，`schemaVersion: 2`）
Query 参数：
- `since_ms`（默认 `0`）：上次同步的 `nextSinceMs` 游标（毫秒时间戳）
- `sleep_since_ms`（可选）：上次睡眠游标 `nextSleepSinceMs`
- `hrv_since_ms`（可选）：上次 HRV 游标 `nextHrvSinceMs`
- `limit`（默认 `1440`，上限 `2880`）：单页分钟数上限
- `include_diet`（默认 `1`）：是否附带 7 天饮食明细、身体档案及生物日摘要

响应结构（`schemaVersion: 2`，100% 向后兼容 `v1`）：
```json
{
  "ok": true,
  "schemaVersion": 2,
  "deviceId": "miband11-xxxx",
  "serverTimeMs": 1797380000000,
  "nextSinceMs": 1797376080000,
  "nextSleepSinceMs": 1797334620000,
  "nextHrvSinceMs": 1797298859000,
  "hasMore": false,
  "activityMinutes": [
    {
      "recordId": "miband11:min:1797376080000",
      "tsMs": 1797376080000,
      "endTsMs": 1797376140000,
      "localDate": "2026-12-16",
      "steps": 10,
      "hr": 98,
      "spo2": 98,
      "stress": 36,
      "distanceCm": 700,
      "activeKcal": 1,
      "rawIntensity": 1,
      "rawKind": 1,
      "isWorn": 1
    }
  ],
  "heartRateBuckets": [
    {
      "recordId": "miband11:hr:1797375600000",
      "bucketStartMs": 1797375600000,
      "startTsMs": 1797375600000,
      "endTsMs": 1797376441000,
      "version": 1797376440000,
      "samples": [{ "tsMs": 1797375600000, "bpm": 74 }]
    }
  ],
  "sleepSessions": [
    {
      "recordId": "miband11:sleep:1797287340000",
      "startTsMs": 1797287340000,
      "wakeupTsMs": 1797299820000,
      "wakeDate": "2026-12-15",
      "totalMin": 208,
      "deepMin": 65,
      "lightMin": 110,
      "remMin": 6,
      "awakeMin": 27,
      "hrvAvg": 53,
      "hrvMin": 29,
      "hrvMax": 96,
      "stages": [
        { "tsMs": 1797287400000, "stageCode": 3, "stageName": "LIGHT" }
      ]
    }
  ],
  "hrvSamples": [
    { "recordId": "miband11:hrv:1797288059000", "tsMs": 1797288059000, "localDate": "2026-12-15", "hrvMs": 96, "metric": "rmssd" }
  ],
  "dailySummaries": [
    {
      "recordId": "miband11:daily:2026-12-16",
      "dayDate": "2026-12-16",
      "tsMs": 1797388200000,
      "steps": 1998,
      "minuteStepsSum": 1602,
      "bandSteps": 1998,
      "stepsReconcileDelta": 396,
      "stepsReconcileId": "miband11:steps-reconcile:2026-12-16",
      "hrResting": 73,
      "spo2Avg": 98,
      "calories": 217,
      "activeCalories": 213
    }
  ],
  "manualSamples": [
    { "recordId": "miband11:manual:18:1797102765000", "tsMs": 1797102765000, "sampleType": 18, "kind": "spo2", "value": 96 }
  ],
  "hydrationDaily": [
    {
      "recordId": "miband11:water:day:2026-12-16",
      "dayDate": "2026-12-16",
      "count": 7,
      "volumeMl": 1750,
      "startTsMs": 1797350400000,
      "endTsMs": 1797389521000,
      "updatedAtMs": 1797389521000
    }
  ],
  "nutritionMeals": [
    {
      "recordId": "miband11:meal:m_uuid",
      "mealId": "m_uuid",
      "date": "2026-12-16",
      "slot": "早餐",
      "name": "示例早餐（面条）",
      "kcal": 450,
      "proteinG": 18.0,
      "carbsG": 68.0,
      "fatG": 10.0,
      "createdAtMs": 1797381722011,
      "revision": 0
    }
  ],
  "bodyProfile": {
    "heightCm": 170.0,
    "bmr": 1650,
    "weightKg": 70.0,
    "weightIsActual": false,
    "ewmaWeightKg": 70.0,
    "weightMeasuredAtMs": 1797149732068,
    "profileUpdatedAtMs": 1797149732068
  },
  "workouts": [
    {
      "recordId": "miband11:kb:1797371800000",
      "exerciseType": "strength_training",
      "title": "壶铃力量训练 (16kg)",
      "notes": "40次 · 16kg · 总容量 640kg",
      "startTsMs": 1797371800000,
      "endTsMs": 1797371920000
    }
  ],
  "mindfulnessSessions": [
    {
      "recordId": "miband11:mindfulness:1797372000000",
      "startTsMs": 1797372000000,
      "endTsMs": 1797372120000,
      "durationSec": 120,
      "sessionType": "breathing"
    }
  ]
}
```

### 2. `POST /api/mobile/band/raw-bin`（Stage 2B 手机上传手环原始 `.bin`）
请求体：
```json
{
  "files": [
    { "fileIdB64": "<7字节FileID的Base64>", "dataB64": "<原始.bin的Base64>" }
  ]
}
```
NAS 原样归档至 `raw_bin/`、解析入库 `health_raw.db` 并触发 Nutrition 推送，返回 `{ ok, savedFiles, counts, bandState }`。

### 3. `POST /api/mobile/band/rpk`（Stage 2B 手机 RPK 指令透明代理）
请求体：
```json
{
  "packageId": "com.jason.healthband",
  "payload": { "cmd": "get_summary" }
}
```
NAS 100% 复用 `daemon.handle_rpk_command`，返回 `{ ok, reply, wireBytes }`（保证 `< 1,750 B`），手机直接将 `reply` 经 RPK `subtype=9` 发回手环。

### 4. `POST /api/mobile/band/heartbeat`（Stage 2B 手机主站心跳 & 拉取 NAS 下发指令）
请求体：
```json
{ "host": "vivo-X-Fold5", "appVersion": "1.5.16", "connected": true, "battery": 98, "mac": "XX:XX:XX:XX:XX:XX" }
```
响应返回 `commands` 数组与 `spo2Scheduler` 实时状态摘要，手机按类型执行对应蓝牙包：
- `{"type": "desk_alert", "title": "...", "body": "...", "launchRpk": "com.jason.focus"}`
- `{"type": "set_spo2_mode", "mode": 2, "durationSec": 240, "reason": "sleep_rest|low_spo2_retest(93%)|..."}` / `{"type": "set_spo2_mode", "mode": 0, "reason": "window_elapsed|stuck_all_day_guard"}`
- `{"type": "launch_rpk", "packageId": "com.jason.healthband", "reason": "changed"}`

### 4.5 `GET /api/mobile/spo2/status` & `POST /api/mobile/spo2/mode`（双档自适应血氧与手动生病开关，`v2.5.0` 新增）
- `GET /api/mobile/spo2/status`（可选 `?refresh=1`，30 秒节流防滥用）：返回当前血氧调度档位（`tier: "normal"|"elevated"`、`mode: "normal"|"elevated_auto"|"sick_manual"`）、有效间隔（`effectiveAwakeIntervalSec` / `effectiveSleepIntervalSec`）、确认低血氧标志与 4 项零耗电生理预警信号明细（夜间睡眠心率、HRV `LnRMSSD`、v6 夜间呼吸率 `respRateBpm`、Brage 残差与近期静息 SpO2）。
- `POST /api/mobile/spo2/mode`：
  - 请求体：`{"mode": "sick"|"elevated"|"normal"|"auto", "hours": 48, "note": "发烧观察", "clearAuto": true}`（严格校验有限正数 `hours` 并拒绝布尔/非对象入参）；
  - `sick`/`elevated` 立即切入高警戒档（睡眠 45m / 清醒 60m）；`normal` 切回省电档（清醒 3h / 睡眠 2.5h）并开启 12h 自动静默（仅在静默后新出现连续/严重低血氧时突破）；`auto` 清除手动覆盖与静默并立即重评生理基线。
  - 注：无鉴权的 `GET /api/desk-status` 仅返回只读最小档位摘要，不写盘、不暴露隐私体征与备注。

### 5. `POST /api/mobile/timeline/events` & `GET /api/mobile/timeline/day?date=YYYY-MM-DD`（全天行为时间轴）
- 手机上传低功耗上下文事件：`wifi_home_exit` / `wifi_home_enter` / `geofence_enter` / `activity`（`WALKING` / `RUNNING` / `IN_VEHICLE` / `ON_BICYCLE`）/ `place_note`。
- `GET /api/mobile/timeline/day` 自动融合 **睡眠 + 手机离家/地点 + PC 书房办公心跳 + 手环步数心率**，返回全天分段行为时间轴。

---

## 三、Android Health Connect 映射规范（Jetpack `connect-client`）

Gradle 依赖：
```kotlin
implementation("androidx.health.connect:connect-client:1.1.0-alpha11")
```

所有写入必须设置 **`Metadata(clientRecordId = recordId, clientRecordVersion = <单调递增时间戳>)`**（严禁用业务指标数值如 `rhr`/`kcal`/`count` 当版本号，防止数值下降时被 Health Connect 静默拒写！），确保 `WorkManager` 重复跑也 100% 幂等去重：

| 来源字段 | Health Connect Record 类型 | `clientRecordId` | `clientRecordVersion` 与映射细节 |
| :--- | :--- | :--- | :--- |
| `activityMinutes[].steps > 0` | `StepsRecord` | `miband11:steps:<tsMs>` | `version = 1L`，`count = steps` |
| `dailySummaries[].stepsReconcileDelta` | `StepsRecord`（手环步数对齐差额） | `miband11:steps-reconcile:<dayDate>` | `delta > 0` 写尾部补齐条（`version = serverTimeMs`）；`delta == 0` 调用 `deleteRecords` 删掉补齐条，保证总步数与手环 1:1 一致 |
| `activityMinutes[].distanceCm > 0` | `DistanceRecord` | `miband11:dist:<tsMs>` | `distance = Length.meters(distanceCm / 100.0)` |
| `heartRateBuckets[]`（优先于 `activityMinutes`） | `HeartRateRecord` | `miband11:hr:<bucketStartMs>` | NAS 每次返回完整 15 分钟桶，`version = bucket.version`（防分页边界截断） |
| `activityMinutes[].spo2` + `manualSamples[kind="spo2"]` | `OxygenSaturationRecord` | `miband11:spo2:<tsMs>` | `percentage = Percentage(spo2.toDouble())` |
| `activityMinutes[].activeKcal > 0` | `ActiveCaloriesBurnedRecord` | `miband11:kcal:<tsMs>` | `energy = Energy.kilocalories(activeKcal.toDouble())` |
| `dailySummaries[].calories > 0` | `TotalCaloriesBurnedRecord` | `miband11:totalkcal:<dayDate>` | 当日区间 `[00:00, min(23:59, now)]`，`version = d.tsMs` |
| `dailySummaries[].hrResting > 0` | `RestingHeartRateRecord` | `miband11:rhr:<dayDate>` | **`version = d.tsMs`**（绝不用 `rhr` 数值） |
| `sleepSessions[]` | `SleepSessionRecord` | `miband11:sleep:<startTsMs>` | 已在 NAS 去重；`stages` 优先匹配 `stageName`（`DEEP/LIGHT/REM/AWAKE`）；`notes` 附带 `hrvAvg/Min/Max`；`version = wakeupTsMs` |
| `hrvSamples[]`（手环 11 原生睡眠 HRV） | `HeartRateVariabilityRmssdRecord` | `miband11:hrv:<tsMs>` | `heartRateVariabilityMillis = hrvMs.toDouble()`（10 分钟级 RMSSD，直接来自 `SleepDetails v6`） |
| `hydrationDaily[]` | `HydrationRecord` | `miband11:water:day:<dayDate>` | 自然日区间 `[startTsMs, endTsMs]`，`volume = Volume.milliliters(volumeMl)`，**`version = updatedAtMs`**（支持 `-1` 撤回生效） |
| `nutritionMeals[]`（近 7 天） | `NutritionRecord` | `miband11:meal:<mealId>` | 稳定 `mealId` + 精确 `createdAtMs` + 完整 `protein`/`totalCarbohydrate`/`totalFat`/`energy`，`version = max(createdAtMs, serverTimeMs)` |
| `bodyProfile` | `WeightRecord` / `HeightRecord` / `BasalMetabolicRateRecord` | `miband11:weight:<weightDate>` / `miband11:height:profile` / `miband11:bmr:profile` | `Mass.kilograms(weightKg)`、`Length.meters(heightCm / 100.0)`、`Power.kilocaloriesPerDay(bmr.toDouble())` |
| `workouts[]` | `ExerciseSessionRecord` | `miband11:kb:<startTsMs>` / `miband11:football:<sid>` | `strength_training → EXERCISE_TYPE_STRENGTH_TRAINING`、`soccer → EXERCISE_TYPE_SOCCER` |
| `mindfulnessSessions[]` | `MindfulnessSessionRecord` | `miband11:mindfulness:<startTsMs>` | `breathing → MINDFULNESS_SESSION_TYPE_BREATHING`（走官方呼吸字段） |

> **兼容性红线**：启动时先查 `HealthConnectClient.getSdkStatus(context) == SDK_AVAILABLE`，未装/未授权时静默跳过写入、绝不崩溃；已装时每 30 分钟 `WorkManager` 自动拉取并双写。

---

## 四、Kotlin 极简 SPPv2 透明蓝牙桥移植规范（Stage 2B，已实机上线）

小米手环 11（固件 `4.100.161`）生产通道为 **BT Classic SPP RFCOMM Channel 5**（复用已有 16 字节 `AuthKey`，无需重置手环；实机已验证通连并替代 Gadgetbridge）：

1. **连接建立与握手要点（Android 15 实机实证）**：
   - 使用 `AndroidRfcommProbe.probeAndConnect()` 按序探测标准 SPP UUID / SDP / Channel 5 绑定；
   - **关键实证修复**：握手阶段必须消费固件返回的 `SessionConfig (seq=0)` 帧、留足 V1 版本探针等待窗口，并将 V2 发送帧序号改为原子递增，避免多线程并发通知/RPK/同步帧错序。
2. **SPPv2 帧头（完全对齐 `xiaomi_v2.py`）**：
   - Preamble：`0xA5 0xA5` + `type(1B)` + `seq(1B)` + `len(2B LE)` + `crc16_arc(2B LE)` + `payload`
3. **会话密钥派生（完全对齐 `miwear_ble.py:derive_session_keys`）**：
   - `salt = app_nonce(16B) + device_nonce(16B)`
   - `prk = HMAC-SHA256(key = salt, msg = authKey16B)`
   - `okm = HKDF-Expand(prk, info = "miwear-auth", len = 64)`
     - `[0..16)`: `decKey`（手环 → 手机）
     - `[16..32)`: `encKey`（手机 → 手环）
     - `[32..36)`: `decNonce`、`[36..40)`: `encNonce`
   - 握手步骤 2 `AppConfirm` 里的 `CompanionDevice` 用 **AES-128-CCM**（`key = encKey`, `nonce = encNonce + 8字节0`, `tag = 4B`）；
   - V2 加密命令包（`opcode = 2`）用 **AES-128-CTR**（`key = encKey, iv = encKey` / `decKey, iv = decKey`）。
4. **已上线六大无头透传能力（手机不做业务计算）**：
   - **RPK 透传**：收到 `CMD_TYPE_RPK (39)` `subtype=9` 消息 → `POST /_miband/api/mobile/band/rpk` → 将返回的 `reply` 经 `subtype=9` 发回手环；断网时把 `log_water`/`log_dose`/`focus_break_done` 暂存手机队列，恢复网络补发。
   - **健康与运动分页同步 + 入库自动睡眠校对回推 Google Health（`v1.4.15`）**：每 20 分钟（及运动结束时）发送 `FETCH_TODAY (8,1)` + `FETCH_PAST (8,2)`，下载 `.bin` 后批量 `POST /_miband/api/mobile/band/raw-bin`；NAS 入库后立即自动触发自研 PSG 标定 HMM + 10 ms IBI + 1 Hz 睡眠优化校对（`algo_calibrated`，保留原 `client_record_id` 与无损回滚快照），**确认 NAS 返回 `ok: true` 后**再对超过 20–30 分钟的历史切片发送 `FETCH_ACK (8,5)`（保留最新 `<20m` 切片不 ACK），突破手环 10 文件分页上限；当返回 `calibratedSleeps > 0` 时手机桥立即触发 `HealthConnectSyncManager.syncIncremental(forceReplaceSleep = true)`，将校对后的 4 阶段睡眠零重复原位重绘进 Google Health Connect。
   - **指令轮询、血氧重连巡检自愈与 Phone ⇄ NAS 自动主站接力（`v1.4.14`）**：每 3 分钟 `POST /_miband/api/mobile/band/heartbeat`，拿到 `commands` 后本地执行原生通知、`launch_rpk`（含主睡眠周期静默刷新）或 `SET_SPO2(mode=2|0)`；每次重连握手后主动执行 `GET_SPO2 (type=8, subtype=8)` 巡检，非授权血氧窗口若读到粘滞 `mode=2` 立即强关 `mode=0`。NAS 端 `miband-ble-daemon` 默认启用 `--phone-failover-timeout 1200`（20 分钟租约仲裁）：手机桥在线期间 NAS 静默保持 `STANDBY`（零 RFCOMM 抢链），手机断连或心跳超 20 分钟自动接管，手机恢复在线 15 秒内主动断链让权。
   - **手机通知转发（亮屏免震 + 同会话 30 秒防连震，`v1.4.14`）**：通过 `NotificationListenerService` 将白名单应用通知按 MiWear 原生亮屏格式转发至手环；亮屏使用手机期间自动静音，且对同一聊天/群聊（归一化未读数后缀）施加 `30s` 冷却防连环轰炸（来电始终豁免），同时随心跳向 NAS `battery_history.jsonl` 上报 `notifCount` / `notifSuppressed` 用于续航归因。
   - **免电脑无线 OTA**：通过 NAS outbox 指令直接拉取 `.rpk` / `.face` 二进制并走 Channel-2 分片推送到手环安装。
   - **按需 Connected-GPS（状态机优先 + 两层去噪）与低功耗环境感知（`v1.4.13 → v1.4.15`）**：以手环 `WorkoutStatus`（`START/PAUSE/RESUME/STOP`）为权威状态源——`START`/`RESUME` 开启定位并重置锚点，`PAUSE` 真关 `LocationManager` GPS 零耗电零室内漂移，`STOP`/断连即时停机；手机端前置 Layer 1 门控（精度 `≤25m`、步行速度上限 `≤8.0 km/h`），NAS 端叠加 Layer 2（1 Hz `Details v9` 步频耦合 ZUPT + 恢复首个有效点无跳变重锚定）；日常通过零权限 Home-LAN、车载蓝牙与零功耗亮灭屏监听（`PhoneScreenMonitor`，过滤 `<15s` 通知瞥视并随 3m 心跳静默捎带）上报在家/外出/驾车/亮灭屏事件，驱动 NAS 8 源行为时间轴（含自适应个人心率基线的 `bed_rest` 卧床刷手机 / 闭目静休细分）。

---

## 五、Android 15 / OriginOS 5 系统保活与极简接入边界

> **核心极简原则**：详细健康/睡眠/心率/饮食图表全部交给 **Google Health Connect / Google Fit** 原生展示，不在 Android App 内重写重型健康图表前端；仅保留轻量状态开关与可选的桌面原子快览组件（须声明 `android:previewLayout` 才能在 OriginOS 5 原子组件面板显示）。

1. **AndroidManifest 声明（`targetSdk 35`）**：
   - Stage 2A（Health Connect 同步）：`health.READ_*/WRITE_*` 权限（含 HRV、距离、总热量、体重/身高/BMR、运动、正念呼吸）+ `WorkManager` 后台同步；
   - Stage 2B（手机蓝牙接管）：新增 `BLUETOOTH_CONNECT`、`BLUETOOTH_SCAN`、`FOREGROUND_SERVICE`、`FOREGROUND_SERVICE_CONNECTED_DEVICE`、`FOREGROUND_SERVICE_LOCATION`、`POST_NOTIFICATIONS`，前台服务声明 `android:foregroundServiceType="connectedDevice|location"` 并用 **`CompanionDeviceManager (CDM)`** 关联手环 MAC 获得系统级保活豁免。
2. **OriginOS 5 一次性设置（3 步，确保蓝牙桥后台常驻）**：
   - 设置 → 电池 → 后台耗电管理 → 设为 **允许后台高耗电**；
   - 设置 → 应用与权限 → 权限管理 → 开启 **自启动** 与 **关联启动**；
   - 最近任务列表将卡片 **下拉加锁**。
3. **极简 UI 触点**：
   - 保留 **「Health Connect 授权 + 立即同步」** 与 **「蓝牙探针测试 + 开启手机蓝牙桥 + 通知转发开关」** 轻量控制卡，不堆叠重型图表页面。

---

## 六、近期演进补充（`中枢 v1.5.11 → v1.5.16`）

1. **Android Doze 夜间假外出防护（`v1.5.11`）**：`HomeContextMonitor` 新增 `LanProbeOutcome.INCONCLUSIVE_DOZE`，当手机息屏进入 Doze 且仍连 Wi-Fi 未切蜂窝网时保持原在家状态，杜绝夜间睡梦中被误判外出。
2. **健走模式慢跑 GPS 保真、Scoped WakeLock 与增量跳过（`v1.5.14`）**：
   - 放宽 Connected-GPS 步行模式门控（保留步行转慢跑轨迹，不再误裁 `>8 km/h` 合法慢跑）；
   - 蓝牙重连与同步阶段改用有限时长 Scoped `WakeLock`，并实现时间轴事件单飞冲刷（single-flight）与基于采集时间的 `raw-bin` 增量跳过，进一步压低手机与手环双端耗电。
3. **多设备进阶运动合拢与双路推送闭环（`v1.5.15`）**：
   - 新增 `SportsTrackSyncManager.kt` 与 **「进阶运动合拢（.FIT / .GPX）」** 卡片（`SportsTrackCard.kt`），支持三种无云入口：**SAF 自动目录绑定**（如 Gadgetbridge / 佳明导出文件夹）、**手动多文件选择**、以及系统 **分享直入（`ACTION_SEND` / `ACTION_SEND_MULTIPLE`）**；
   - 采用本地 **SHA-256 去重**（上限 500 条滚动记录），上传至 NAS `POST /_miband/api/mobile/sports/upload-track` 与 ±10 分钟手环 11 运动自动合拢并计算进阶指标；
   - 每次上传成功立即触发 `HealthConnectSyncManager.syncIncremental()`，且 `HealthConnectSyncWorker` 每 30 分钟后台先静默扫目录再推 Health Connect；`HealthConnectMapper` 自动将佳明/融合记录标注为 `Garmin Forerunner 935` 设备元信息并复用同一 `clientRecordId` 原地更新，确保 NAS 与 Google Health Connect 零重复记账。
4. **本地血氧单调时钟自关与有序拆链防泄漏加固（`v1.5.16` · `fc6d495`）**：
   - `BandBridgeService.kt` 本地 240s 自动关窗切换至单调时钟 `SystemClock.elapsedRealtime()` + `spo2Lock` 同步（`durationSec <= 0` 默认 240s）；仅在 `setSpo2Mode(0)` 真正成功后清零 deadline，失败则由心跳守卫自动重试；
   - 重连 `GET_SPO2` 巡检读到 `mode=2` 一律强制 `setSpo2Mode(0)`（消除窗口内短断连重连后定时被撤而巡检放行的漏洞）；`MiWearProto.decodeHealthSpo2Mode` 修复 proto3 省略默认值 `0` 返回 `null` 的问题；
   - `stopBridgeCleanly()` 与 `onDestroy()` 通过 `!loopJob.isCompleted` 保留拆链所有权，交由 `runConnectionLoop` 的 `finally` 在 `session.close()` / `transport.close()` 之前有序发出 `setSpo2Mode(0)` + 150ms RFCOMM 刷新；`ACTION_CLOSE_SPO2_WINDOW` 先判活再持有 10s `PARTIAL_WAKE_LOCK`（带 `invokeOnCompletion` 释放）防 OriginOS Doze 吞包。
