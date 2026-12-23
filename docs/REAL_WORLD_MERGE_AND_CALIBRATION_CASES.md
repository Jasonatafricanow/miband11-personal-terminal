# 真实后台合拢、睡眠校准与多源去噪实证案例集（脱敏版）

> **隐私与脱敏声明 / Privacy & Redaction Notice:** 本文档所列全部数据均来自作者本人真实穿戴硬件（Garmin Forerunner 935、Apple Watch Ultra、Xiaomi Smart Band 11）与本地 NAS 后端的实盘运行日志、取证对账与离线回放测试。所有个人可识别信息（真实姓名、精确日期中的敏感行程、城市/场地名、经纬度坐标、设备 MAC、局域网/公网 IP、主机路径与认证密钥）均已严格遮蔽或抽象为相对窗口编号（`Night A/B/C`、`Day T0..T+k`），所有数量、误差、相关系数与前后对照数值均为真实实测结果，零虚构。

---

## 案例一：三设备 8 年历史主库无损去重合并与 iCloud 断档取证（`vault_merger.py`）

### 1. 背景问题
长期跨三代穿戴设备切换后，本地沉淀了 4 份相互割裂且存在交叉副本的数据库：Garmin Connect 导出的 2018–2023 纵向库、FR935 原机 `.FIT` 导出库、Apple Health 导出库（2023–2026），以及实时运行的小米手环 11 `health_raw.db`。直接堆叠会导致同日双计、二手同步副本污染与基线断裂。

### 2. 合并前取证发现（实锤厂商云同步断档与二手副本）
对三端原始只读库逐月查账发现：
1. **早期过渡段实为二手同步副本**：Apple Health 导出包起始 7 周内包含 **`19` 条来源为 `Connect`（Garmin 同步写入）的运动副本** 与 **`53` 晚标记为 `non_watch_device` 的二手睡眠副本**，均与 Garmin 原库 100% 重复。
2. **三段云端数据黑洞（iCloud 存储空间满导致的静默丢失）**：
   - **断档 1（约 2 个月）**：Apple Watch 心率/睡眠/HRV 全空，其中前两周恰好存在回戴 Garmin 的一手记录，在合并时自动无缝补齐；
   - **断档 2（整整 10 个月）**：中间仅孤立残留 1 天同步数据，其余整段消失；
   - **断档 3（约 16 个月）**：前 `87` 天仅有心率/HRV 但**睡眠与运动记录全部为 0 条**，其后仅剩 `94` 天**无步数、无心率、仅有零散卡路里**的“幽灵空壳天”。

### 3. 合并前后精确对账（进入唯一主库 `health_raw.db`，原始包只读留档）

| 数据维度 | 合并前各源原始条目 | 合并清洗与去重动作 | 合并后统一主库（8 年跨度） |
| :--- | :--- | :--- | :--- |
| **每日汇总** (`daily_summaries`) | Garmin `1,677` + Apple `652` + Mi Band 11 `7` | 剔除 Apple 空壳僵尸天 **`158` 天**；重叠 `89` 天按主佩戴完整度仲裁（含 `61` 天 Garmin 二手副本） | **`2,108` 天**（Garmin `1,670` + Apple Watch `429` + 手机 `2` + 实时手环 `7`） |
| **睡眠记录** (`sleep_sessions`) | Garmin `1,675` + Apple `295` + Mi Band 11 `12` | 剔除 Apple 非手表/二手副本 **`72` 晚**、Garmin 无效/摘表 **`184` 晚** | **`1,726` 晚**（Garmin `1,491` + Apple 去截断校准 `223` + 实时手环 `12`） |
| **运动记录** (`sport_workouts`) | Connect `366` + FR935 `.FIT` `201` + Apple `128` + 手环 `2` | **`199` 条 FR935 原机记录原地并入 Connect 同场次**（补齐 HRR/HRV/胸带标记，不重复）；剔除 Apple 中 **`19` 条 `Connect` 二手副本**与 `1` 条 0 秒空记录 | **`475` 场**（FR935 增强 `199` + Connect `165` + Apple Watch `109` + 实时手环 `2`） |
| **体征/生理锚点** (`body_metrics`) | Garmin `370 + 239` + Apple `133` | 按日期 + 指标主键幂等去重 | **`408` 条**（体重、身高、VO2max、乳酸阈心率、FTP；锁定 8 年真实峰值心率 **`202 bpm`**） |

### 4. 双表切换过渡期逐日仲裁样本（9 个真实重叠日，日期已相对脱敏）

| 过渡日窗口 | Garmin 监测记录 | Apple Watch 监测记录 | 仲裁采信 | 仲裁依据 |
| :--- | :--- | :--- | :---: | :--- |
| `Day T0`（换表试戴日） | `2,328` 步 / RHR `63` | `355` 步 / RHR `76` | **Garmin** | 白天全天佩戴 Garmin，仅晚间短时试戴新表 |
| `Day T+1`（正式切换日） | `11` 步 / 无 RHR | `5,314` 步 / RHR `78` | **Apple Watch** | 穿戴完整度占绝对优势 |
| `Day T+2`（罕见双戴运动日） | `10,797` 步 / RHR `63` | `7,338` 步 / RHR `67` | **Garmin（日常）+ 保留 Apple 球赛** | 日常汇总采信全天步数更全一端，同时保留独立球赛运动记录 |
| `Day T+26 .. T+29`（4 天） | `0–9` 步 / 无 RHR | `2,360–6,580` 步 / 含 RHR+HRV | **Apple Watch** | Garmin 已摘表静置 |
| `Day T+126 .. T+127`（2 天） | `26–118` 步 | `3,024–3,772` 步 / 含 HRV | **Apple Watch** | 主佩戴为 Apple；3 天后云端断档期自动无缝衔接回 Garmin |

### 5. 上线与零泄漏安全验证
- **完整性与幂等性**：升级前整库备份；合并后 `PRAGMA integrity_check = ok`；连续运行两次合并写入增量完全为 `0`；实时小米手环 11 记录字节级零变动。
- **下游零倒灌隔离**：历史行统一标记 `source LIKE 'archive_%'`，实盘调用 `GET /api/mobile/health/export?since_ms=0&include_diet=0` 仅导出实时手环与近期运动（`daily=7, sleeps=12, workouts=10`），**`0` 条历史归档泄漏至 Google Health Connect 或日常 Webhook**。

---

## 案例二：小米手环 11 真实夜间睡眠校准与防回滚闭环（`v6_highfreq.py` + `sleep_calibrator.py`）

所有校准均**只读原厂 `raw_bin/*.bin` 原始归档**，将原分期与会话快照写入 `sleep_calibration_history` 支持一键 `--revert` 无损回退，并通过保留原 `client_record_id` 与时间区间防覆盖护栏实现 Google Health Connect 原位重绘。

| 实盘脱敏样本 | 原厂固件输出（缺陷现象） | 隐藏高频证据与校准动作 | 校准后结果与实盘闭环 |
| :--- | :--- | :--- | :--- |
| **Night A（假性清醒滞回）** | 总睡跨度内标记 5 段 `18–33 min` 清醒，表观清醒高达 **`113 min (33.4%)`** | 解码 `SleepDetails v6` `type=0x00` 1 Hz 2-bit 腕动，证实多段假清醒实际仅有 **`3–4 s` 翻身微动（`0.2%–1.2%` 活跃）**、零步数且心率维持静息带；触发 1 Hz 去滞回 | 清醒校准回 **`6 min (1.8%)`**，净睡 **`332 min`**，完整保留全夜 HRV **`55 ms [21–81]`** |
| **Night B（`<3h` 截断无分期 + IBI 漏拍伪差）** | 仅录出 **`166 min` 无分期片段**；原始未清洗 `0x01` 逐拍 IBI 因漏拍伪差将 RMSSD 抬高至 **`93–197 ms`** | ① `[350, 1600] ms` + 21 拍滑窗 **MAD 伪差剔除**将 RMSSD 还原至 **`43.6–63.5 ms`**（与手环 `inline1` 吻合）；② `type=0x00` 1 Hz `maxBoutSec` 检出入睡前 `27 s` 真实连续腕动并精准收束边界；③ 融合 87m IBI + 180m 1Hz 腕动执行 PSG 标定 HMM Viterbi 解码 | 重建 **`240 min` 完整 4 阶段睡眠**（深 `63m` / 浅 `110m` / REM `67m` / 清醒 `0m`，13 点 HRV `46 ms [21–78]`）；模拟重同步旧截断包返回 **`0` 行**防回滚，手机自动原位重绘 Google Health |
| **Night C（早期轻睡波动截断 + 睡前刷手机边界）** | 原厂截断为 **`150 min` 无分期**（早期轻睡微波动 73–74 bpm 曾挡住简单心率前扫） | 前扫心率上限优化为 `min(sleep_hr_med+7, rhr+12)`，并引入手机零射频 `PhoneScreenMonitor` 息屏底线防止侵占睡前刷手机时长 | 全自动恢复 **`195 min` 完整分期**（深 `55m` / 浅 `96m` / REM `44m` / 清醒 `6m`，HRV `46 ms`）并自然触发新生物日周期 |
| **Night D（v2.1 40ms 光学滑移与深睡虚高收敛，`b113a57`）** | 旧版校准在光学滑移噪声与绝对呼吸规律度阈值叠加下把深睡虚高至 **`127 min (40.8%)`** | 启用 v2.1 3 阶段留一法光学滑移清洗 + 逐分钟 `sqi` + 跨文件 `±2s` 块去重与时钟对齐 + 限斜率 Theil-Sen 去趋势心率 + 当晚前 25% 呼吸规律度绑定静止/迷走硬门控 | 无损重算近 12 场真实睡眠，Night D 深睡收敛至 **`61 min (19.2%)`**、浅睡 `219m`、REM `37m (11.7%)`、清醒 `7m`，同步提取稳定夜间呼吸率基线 `11.7 次/分` 供零耗电生病预警使用 |
| **Night E（醒前持续卧床刷手机前裁 + 168ms 到达竞态与晚到 `v6.bin` 自动重算，`a2b2ac6`）** | 原厂将持续卧床玩手机计入睡眠（`00:40→05:18`）；且 `raw-bin` 比 `timeline/events` 早到 **`168 ms`**、`v6.bin` 晚到 **`17 min`**，旧版一次性校准反而将醒来外扩至 **`05:38`（`311 min`）** 并把当日生物周期锁死在 `05:38醒` | ① `detect_calibrated_boundaries` 新增**醒前持续亮屏前裁**（`≥10 min` 持续亮屏、`≤3 min` 短闪合并、`≥5 min` 醒前窗），并加装「连续 `≥25 min` 静息低心率/零步数」防漏发 `SCREEN_OFF` 误裁护栏与回缩重算 HRV；② 放开近期 `algo_calibrated` 基于原始基线的幂等重评（严守 `manual_calibrated` 与原 `client_record_id`），在晚到 `phone_screen_*` 与 `v6.bin` 入库时自动重算；③ `band_bridge` 原地刷新同日锁定周期的 `anchorTs`/`anchorLabel`/`sleepMin` 且保留 `key` 不重置当日喝水计数 | 醒来精准前裁回真实亮屏起手点 **`00:20→04:32`**（总睡 **`249 min`**，深 `31m` / 浅 `209m` / REM `9m` / 清醒 `3m`，HRV `55 ms`）；`04:33–06:50` 两段卧床亮屏自动还原为「卧床刷手机」；腕端周期与营养接口同步刷新，Health Connect 原位更新零重复 |

---

## 案例三：户外 Connected-GPS ZUPT 消融、多部位摆臂去噪下限与 8 年 PMC 异常值防护

### 1. 户外 1 Hz `Details v9` + 两层可消融 Connected-GPS ZUPT 去噪（`xiaomi_sports.py`）
- **实盘样本**：一场 27 分钟真实户外健走（`40 KB` `01_16_00_v9.bin`，含 2 段暂停/恢复共 `1,595 s` 1 Hz 遥测，逐秒步数与距离汇总 `726 + 809 = 1,535` 步 / `471 + 327 = 798 m` 与 Summary **100% 比特级吻合**，其中包含 `883 s` 室内零步频停留）。
- **两层独立消融效果**：
  - **Layer 1（流式精度 `≤25m` + 速度门控）**：将建筑物门口漂移毛刺 **`10.86 km/h → 8.00 km/h`**，精准清除 `8` 个尖峰；随后在 `b7b40bf` / `中枢 v1.5.14` 放宽步行模式转慢跑保护，确保合法提速慢跑不被误裁。
  - **Layer 2（1 Hz 零步频 `≥5s` ZUPT 锚定 + 恢复首点零跳变重锚）**：室内漂移距离由 **`43.9 m` 压回真实步行 `21.0 m`**，且从另一侧出口离开时零瞬移距离跳变。

### 2. 多部位 50 Hz 摆臂去噪下限实测与上臂刚体补偿突破（`imu_denoiser.py`）
基于真实多部位 50 Hz 开源基准（MHEALTH N=10 腕/胸同步 + RealWorld HAR 50 Hz 前臂/上臂/腰/胸跑跳同步）：
- **手腕 3 轴**：跑步摆臂产生 **`+6.80 m/s²`** 向心直流偏置——适合算宏观机械负荷（`PlayerLoad` 与躯干相关系数 **`r = 0.932`**），但单次起跑/急停加速度波形严重失真；
- **双臂反相**：标量平均因向心加速度 $\omega^2 r$ 偶对称无法抵消；3D 矢量融合将 RMSE 压低 **`65%`（`17.65 → 6.20 m/s²`）**，仍不及单侧上臂；
- **关键突破（上臂 6 轴刚体杠杆臂补偿 `lever_arm_compensate()` + 低 $\beta$ Madgwick）**：扣除肩关节旋转向心/切向加速度后，上臂起跑/冲刺 RMSE 从 **`1.78 → 0.37 m/s²`（`r = 0.936`，峰值误差 `5.6%`）**，**直接追平腰部真值（`0.38 m/s²`、`r = 0.934`、峰值误差 `8.0%`）**。

### 3. 8 年合并主库运行全场景专业算法实盘校验（`pro_sports.py`）
- **历史“忘停表”异常值防护**：首次在 8 年真实合并库（`472` 条 `≥60s` 运动）上运行 Coggan PMC 时，系统捕获到一条长达 **~33 小时**的历史遗留忘停表记录，无防护时会把全史峰值体能 `CTL` 虚高推至 `82.1`；加装 **`12 小时 / 450 hrTSS` 单场生理硬上限**后，全史体能曲线恢复真实的 **`peakCTL = 59.3`**，静息基线 $\text{VO}_2\max$ 为 **`51.5`**（基于真实 `HRmax = 202` 与近 14 日 RHR）。
- **真实 Garmin FR935 `.FIT` 离线回放验证**：在 3 份真实 FR935 `.FIT` 上直接运行 `analyze_pro_workout()`：
  - 稳态有氧跑样本：`hrTss = 36.0`、Minetti GAP `8:50/km`、有氧解耦 **`Pa:Hr = -0.9%`（紧耦合）**、平均代谢功率 `6.8 W/kg`；
  - 变速间歇样本：`hrTss = 21.0`、GAP `7:33/km`、有氧解耦 **`44.08%`**（准确识别非稳态高负荷）、平均代谢功率 `8.47 W/kg`；
  - 所有配速 `< 8.0 km/h` 样本均被 ACSM 门控诚实拒算亚极量 $\text{VO}_2\max$（返回 `null` 与 `gateReason`），零虚构。

---

## 附录：跨仓库关键 Commit 可溯源对照表（便于外部逐条核对 Diff）

> 本系统由**两个独立 Git 仓库**协作构成：后端/协议/算法主仓库 **`miband11-personal-terminal`（主版本 `v2.5.1`）** 与独立 Android 宿主应用仓库 **`HomeHub-Android`（「中枢」App，独立版本 `v1.5.16+`）**。`miband11-personal-terminal/android-bridge/` 仅存放零依赖纯 Kotlin SPPv2 协议库，Android 宿主 UI、Connected-GPS 生命周期、本地单调时钟血氧自关与 Health Connect 同步实现位于 `HomeHub-Android`。

| 核对主题 | 所属仓库 | 精确 Commit | 实际改动范围（可逐条查 Diff） |
| :--- | :--- | :---: | :--- |
| **Connected-GPS 60s 看门狗根治 + `PAUSE` 关 GPS + 25m/8kmh 门控 (`v1.4.13`)** | `HomeHub-Android` | `cb27733` / `bafe9df` | `BandWorkoutGpsBridge.kt` 移除 60s 断流、改为 `WorkoutStatus` 权威驱动、`PAUSE` 停 GPS、新增 25m 精度与 8km/h 门控 |
| **1 Hz `Details v9` 解析 + 步频耦合 ZUPT 去噪与两层消融** | `miband11-personal-terminal` | `78f5324` / `4594704` | `xiaomi_sports.py`、`raw_store.py`（`sport_workout_samples`）、`test_xiaomi_sports.py` |
| **`battery_history.jsonl` 耗电与通知防连震文档同步 (`v1.4.14`)** | `miband11-personal-terminal` | `b0bf4d0` | `mobile_bridge.py` + `test_mobile_bridge.py` + 文档同步（注：此 commit 对应 `v1.4.14` 电量日志，Connected-GPS 修复见上两行） |
| **手机端 `GET_SPO2` 自愈巡检 + 亮屏静音/30s 防连震 (`v1.4.14`)** | `HomeHub-Android` | `3c036a0` / `501b1be` | `BandBridgeService.kt`、`BandNotificationFilter.kt`、`MiWearProto.kt` |
| **步行转慢跑 GPS 保真 + Scoped WakeLock + 采集期增量跳过 (`v1.5.14`)** | 双仓同步 | `b7b40bf` (`miband11`)<br>`b8e1c95` (`HomeHub`) | 双端同步放宽步行模式慢跑 GPS；`MiWearSppSession.kt` 采集期增量跳过已同步回 `miband11/android-bridge/` |
| **三端 8 年合并 + Garmin `.FIT`/25Hz IMU + 双推闭环 (`v1.5.15`)** | 双仓同步 | `16a5cf2` (`miband11`)<br>`ce24579` (`HomeHub`) | `vault_merger.py`、`garmin_fit.py`、`imu_denoiser.py`、`SportsTrackSyncManager.kt`、`SportsTrackCard.kt` |
| **8 大全场景专业运动算法补齐 + `v2.3–v2.4` 全量文档** | `miband11-personal-terminal` | `3f5c4a2` / `ae17d8d` | `pro_sports.py`、`test_pro_sports.py`、`docs/PRO_SPORTS_ALGORITHMS.md`、本案例集、`DEV_LOG.md`、双语 README 与 `android-bridge/` 同步 |
| **12 项运动解析审计清零 + 4 项方法学升级（10 Hz Kalman-RTS / 1 Hz 心率融 GPX / 84d ACWR / 3 档 Brage）** | `miband11-personal-terminal` | `84a49e7` | `xiaomi_sports.py`、`football_store.py`、`football_bridge.py`、`intervention_agent.py`、`mobile_bridge.py`、`raw_store.py`、`web_console.py` + 2 套回归测试 |
| **睡眠分期算法 v2.1（40ms 光学滑移 SQI / 时钟对齐 / 去趋势心率 / 迷走与静止硬门控 / 12 场无损重算）** | `miband11-personal-terminal` | `b113a57` | `v6_highfreq.py`、`sleep_calibrator.py`、`test_sleep_calibrator.py`（作者内部 4 轮隔离上下文自审 + 305.4h 双 PSG 离线盲测） |
| **运动 v3 双表合拢加固（`gps_valid_sec` / 跨 52m 重校 / FR935 待补心率回填 / 非足球双表去重 / 外部 Brage 排除窗）** | `miband11-personal-terminal` | `e253e8e` / `ee8d74b` | `football_store.py`、`football_bridge.py`、`mobile_bridge.py`、`raw_store.py`、`intervention_agent.py`、`web_console.py`、`xiaomi_sports.py` |
| **双档自适应血氧调度、零耗电 4 信号生病预警、15m 低血氧复测与并发安全锁 (`v2.5.0` / `v1.5.16`)** | 双仓同步 | `de73998` / `2a6ebca` (`miband11`)<br>`fc6d495` (`HomeHub`) | `smart_spo2.py`、`daemon.py`（重入 POSIX `flock` + 字段级原子合并）、`mobile_bridge.py`、`web_console.py`、`cli.py`、`test_smart_spo2.py`；`BandBridgeService.kt`（单调时钟本地自关 + 有序拆链 + WakeLock）与 `MiWearProto.kt`（proto3 默认 0 解码） |
| **睡眠醒前持续亮屏前裁、晚到 `phone_screen`/`v6.bin` 自动重算与周期原地刷新 (`v2.5.1`)** | `miband11-personal-terminal` | `a2b2ac6` | `sleep_calibrator.py`、`v6_highfreq.py`、`band_bridge.py`、`mobile_bridge.py`、`web_console.py`、`test_sleep_doze_fixes.py`（补齐 168ms 竞态、防漏 `SCREEN_OFF` 误裁、`≤3m` 短闪合并、饮水不重置与 `manual_calibrated` 保护回归测试） |
| **深专注运动（`0x1A` / `deep_focus`）解析与 `algo_calibrated` 回笼觉续睡解锁 (`v2.5.1`)** | `miband11-personal-terminal` | `5235fa3` | `xiaomi_health.py`、`xiaomi_sports.py`、`pro_sports.py`、`raw_store.py`（新增 `SUBTYPE_ESPORTS_FOCUS = 0x1A` 专注心率区间与训练负荷隔离；允许回笼觉延续超过 15m 时自动解锁延伸 `algo_calibrated` 会话） |
