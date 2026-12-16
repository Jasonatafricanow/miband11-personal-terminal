# Mi Band 11 × HomeHub-Android 桥接与协议移植规范（方案 A）

本文档为 **「中枢」原生 Android App（`HomeHub-Android`, vivo X Fold5 / OriginOS 5 / Android 15）** 接管小米手环 11 与接入 **Google Health Connect** 的端到端技术规范。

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
      "name": "红汤肉丝青菜面（一碗）",
      "kcal": 475,
      "proteinG": 20.0,
      "carbsG": 74.0,
      "fatG": 11.0,
      "createdAtMs": 1797381722011,
      "revision": 0
    }
  ],
  "bodyProfile": {
    "heightCm": 168.0,
    "bmr": 1644,
    "weightKg": 73.85,
    "weightIsActual": false,
    "ewmaWeightKg": 73.85,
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
{ "host": "vivo-X-Fold5", "appVersion": "1.3.0", "connected": true, "battery": 98, "mac": "XX:XX:XX:XX:XX:XX" }
```
响应返回 `commands` 数组，手机按类型执行对应蓝牙包：
- `{"type": "desk_alert", "title": "...", "body": "...", "launchRpk": "com.jason.focus"}`
- `{"type": "set_spo2_mode", "mode": 2, "durationSec": 240}` / `{"type": "set_spo2_mode", "mode": 0}`
- `{"type": "push_rpk", "packageId": "com.jason.healthband", "payload": {...}}`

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

## 四、Kotlin 极简 SPPv2 透明蓝牙桥移植规范（Stage 2B，~400 行）

小米手环 11（固件 `4.100.161`）生产通道为 **BT Classic SPP RFCOMM Channel 5**（复用已有 16 字节 `AuthKey`，无需重置手环）：

1. **连接建立（vivo X Fold5 Android 15 实机探针优先）**：
   - 先尝试公开 API：`device.createRfcommSocketToServiceRecord(UUID.fromString("00001101-0000-1000-8000-00805F9B34FB"))` 或通过 `device.fetchUuidsWithSdp()` 匹配手环广播的 MiWear SPP UUID；
   - 若 SDP 未暴露标准 UUID，再回退测试 `createInsecureRfcommSocketToServiceRecord` / channel 5 绑定；
   - **必须先用 20 行真机探针在 vivo X Fold5 上验证通连再写业务层**。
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
4. **三大透传能力（手机不做业务计算）**：
   - **RPK 透传**：收到 `CMD_TYPE_RPK (39)` `subtype=9` 消息 → `POST /_miband/api/mobile/band/rpk` → 将返回的 `reply` 经 `subtype=9` 发回手环；断网时把 `log_water`/`log_dose`/`focus_break_done` 暂存手机队列，恢复网络补发。
   - **健康分页同步**：每 20 分钟发送 `FETCH_TODAY (8,1)` + `FETCH_PAST (8,2)`，下载 `.bin` 后批量 `POST /_miband/api/mobile/band/raw-bin`，**确认 NAS 返回 `ok: true` 后**再对超过 20–30 分钟的历史切片发送 `FETCH_ACK (8,5)`（保留最新 `<20m` 切片不 ACK），突破手环 10 文件分页上限。
   - **指令轮询**：每 3 分钟 `POST /_miband/api/mobile/band/heartbeat`，拿到 `commands` 后本地发手环原生通知 / `launch_rpk` / `SET_SPO2(mode=2|0)`。

---

## 五、vivo X Fold5（OriginOS 5 / Android 15）系统保活与极简接入边界（无重前端）

> **核心极简原则**：健康/睡眠/心率/饮食图表全部交给 **Google Health Connect / Google Fit** 原生展示，**不要在 `HomeHub-Android` 中重复编写健康图表前端或额外桌面组件**。本模块作为纯无头（Headless）协议转发与同步层接入即可。

1. **AndroidManifest 声明（`targetSdk 35`）**：
   - Stage 2A（仅 Health Connect 同步）：`health.READ_*/WRITE_*` 权限 + `WorkManager` 后台同步；
   - Stage 2B（手机蓝牙接管）：新增 `BLUETOOTH_CONNECT`、`BLUETOOTH_SCAN`、`FOREGROUND_SERVICE`、`FOREGROUND_SERVICE_CONNECTED_DEVICE`、`POST_NOTIFICATIONS`，前台服务声明 `android:foregroundServiceType="connectedDevice"` 并用 **`CompanionDeviceManager (CDM)`** 关联手环 MAC 获得系统级保活豁免。
2. **OriginOS 5 一次性设置（3 步，仅 2B 蓝牙常驻时需要）**：
   - 设置 → 电池 → 后台耗电管理 → 「中枢」设为 **允许后台高耗电**；
   - 设置 → 应用与权限 → 权限管理 → 开启 **自启动** 与 **关联启动**；
   - 最近任务列表将「中枢」卡片 **下拉加锁**。
3. **`HomeHub-Android` 极简 UI 触点（只做最小开关，不画重前端）**：
   - 仅保留一处极简入口：**「Health Connect 授权 + 手动同步按钮 + 上次同步状态」**（2B 时加一个手环连接状态/电量指示），所有数据图表直接看 Google Fit。
