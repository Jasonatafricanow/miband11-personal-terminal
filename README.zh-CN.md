# Wearable Physiological Telemetry & Out-of-Hospital Digital Twin Pipeline (`miband11-personal-terminal`)

[English](README.md) | **简体中文**

[![GitHub Release](https://img.shields.io/github/v/release/Jasonatafricanow/miband11-personal-terminal?style=flat-square&color=0284C7)](https://github.com/Jasonatafricanow/miband11-personal-terminal/releases)
[![Official MCP Registry](https://img.shields.io/badge/MCP%20Registry-Official-0A66C2?style=flat-square)](https://registry.modelcontextprotocol.io/v0.1/servers/io.github.Jasonatafricanow%2Fmiband-mcp/versions/latest)
[![M8ven Score](https://m8ven.ai/badge/mcp/jasonatafricanow/miband11-personal-terminal)](https://m8ven.ai/mcp/jasonatafricanow/miband11-personal-terminal?s=readme)
[![CI](https://img.shields.io/github/actions/workflow/status/Jasonatafricanow/miband11-personal-terminal/ci.yml?branch=main&style=flat-square&label=CI)](https://github.com/Jasonatafricanow/miband11-personal-terminal/actions/workflows/ci.yml)
[![Device](https://img.shields.io/badge/Mi%20Band%2011-Stock%20FW%204.100.161-334155?style=flat-square)](#验证矩阵单测覆盖-vs-实机验证边界)
[![License: MIT](https://img.shields.io/badge/license-MIT-059669?style=flat-square)](LICENSE)

<!-- mcp-name: io.github.Jasonatafricanow/miband-mcp -->

> **为什么做这个项目？** 原厂穿戴 App 把原始数据锁死在云端、`<3 小时` 短睡直接零分期、偶发翻身拉出长达百分钟的假清醒滞回、血氧 `mode=2` 断连粘滞狂掉电、跨厂商 8 年历史记录断档锁死，且无法接入本地 AI Agent。本项目以 **零刷机、100% 可逆** 的方式，在 200 元级原厂小米手环 11（`4.100.161`）上构建了一套**去云端、高度模块化、每个组件都可单独复用的个人健康遥测与 AI 治理闭环**。
>
> **关于生态边界与独立可用性**：
> - **本仓库统一版本为 `v2.5.1`**（腕端表盘与 4 套内置快应用均作为本项目的内置能力随主仓演进，正文不再散落子版本号，详细演进见 [DEV_LOG.md](DEV_LOG.md)；MCP 协议契约按接口兼容性独立计版，当前为 `miband-mcp v2.3.0`）。
> - **所有模块均可脱离外部 App 独立运行**：外部用户今天就可以直接用本仓全开源的 **NAS 蓝牙直连（`miband-ble-daemon` + `web-console` + `miband-mcp` + 表盘/快应用）** 跑通完整无云闭环，或把 `android-bridge/` Kotlin 协议库、睡眠校准器、自适应血氧、运动科学栈单独拆走使用。
> - **伴生手机端 [`HomeHub-Android`](https://github.com/Jasonatafricanow/HomeHub-Android)**：定位为整个个人终端生态的人机交互中枢（`v1.5.21` + 统一反向代理网关 `nas-gateway`），现已在 [Jasonatafricanow/HomeHub-Android](https://github.com/Jasonatafricanow/HomeHub-Android) **正式开源**；其核心零依赖 Kotlin 蓝牙协议库 `android-bridge/` 同步维护在本仓。

> [!IMPORTANT]
> **非破坏性、100% 可逆与原厂边界声明 / Non-Destructive & 100% Reversible Scope Notice**
> - **零破坏、零硬刷破解：** 本项目的全部逆向分析与协议联调**未采用任何破坏性操作，不修改、不硬刷、不破解原厂固件或系统分区**，所有能力均建立在小米手环 11 现有原厂固件（`4.100.161`）的可逆交互边界之上。
> - **随时一键恢复官方初始状态：** 只要重新下载并安装官方「小米运动健康」App 重新配对，手环即可完全恢复原厂初始状态，不存在变砖或永久锁定风险。
> - **原厂可获取数据内的极限探索：** 全部体征采集、本地存储与算法建模均严格基于原厂固件实际可拿到的数据（部分硬件/固件原生限制如 `<3h` 短睡原厂不输出分期、熄屏高频 IMU 等如实保留为系统边界，仅对已有分钟级心率/动作/HRV 证据在服务端做可溯源透明校准）；若迁移至开源原生开发板或具备更高底层权限的穿戴设备，整套边缘管线与算法闭环可以做到更加完善。
> - **定位声明：** 本项目是一次以**个人健康数据自主可控（Data Ownership）与系统工程学习研究**为目的的尝试性开发，仅供个人学习与非商业研究交流。
>
> *English Summary:* **Strictly non-destructive and 100% reversible.** Zero firmware flashing, patching, or hardware/bootloader exploits are used—everything runs on top of the stock Mi Band 11 firmware (`4.100.161`) using only data accessible from the factory OS. Re-installing and pairing with the official Mi Fitness app completely restores the band to factory state. This repository is an experimental engineering project built for **personal health data ownership and systems learning**; on open hardware or higher-privilege wearables, the same telemetry-to-agent pipeline can go even further.

## Core Architecture & Capabilities

- **Wearable Protocol & OS Boundary Engineering (穿戴协议解析与底层边界验证):** Verified Xiaomi V2 `SPORTS` binary parsing (`WorkoutSummaryParser`, `WorkoutDetailsParser`, `WorkoutGpsParser`) via Gadgetbridge and mapped Vela `.rpk` background sensor whitelist constraints on Mi Band 11 (`M2616B1`), pairing native BLE Heart Rate Broadcast (`0x180D/0x2A37`) with an offline ESP32-C3 10Hz GNSS pod architecture for high-frequency outdoor telemetry.
- **Edge Telemetry Daemon, Physiological Calibration & Load Modeling (边缘遥测、生理校准与负荷建模):** Deployed `miband-ble-daemon` (with automatic Phone ⇄ NAS lease failover) / Android SPPv2 headless bridge, SQLite storage (`football.db` / `health_raw.db`), `.gpx` inbox watcher, `SleepDetails v6` beat-to-beat IBI (`0x01`, 40ms optical slippage SQI + clock alignment) + 1 Hz motion (`0x00`) spectral/RSA extraction (`v6_highfreq.py`), `TYPE_SPORTS` 1 Hz `Details v9` + Kalman-RTS & cadence-coupled ZUPT GPS denoising (`xiaomi_sports.py`), Sleep v2.1 HMM + Viterbi calibration with sustained pre-wake phone-screen wakeup trimming & late-evidence auto-recalibration (`sleep_calibrator.py`), dual-tier adaptive `SmartSpo2Scheduler` with zero-drain physiological vigilance (`smart_spo2.py`), and an 84-day zero-init EWMA ACWR / Plews `LnRMSSD` (7d SWC/CV) / 14-day Sleep Regularity Index (`SRI`) readiness engine on NAS (`:8788`), verified by **201/201 passing `pytest` suites** and dual-benchmark offline cross-validation on **PhysioNet Walch 2019 (N=31 / 220.4h) + PhysioNet SLPDB sleep-apnea PSG (N=18 recordings / 16 patients / 85.0h / 368k R-peaks)**.
- **Out-of-Hospital Digital Twin, 3-Tool MCP Server & Governed Memory Closed-Loop (院外数字孪生、极简 3 工具 MCP 与可回滚长期记忆闭环):** Ships a zero-dependency **MCP JSON-RPC 2.0 server (`miband-mcp v2.3.0`, 3 orthogonal tools: `miband.query` / `miband.memory` / `miband.intervene` + native `health://guide/interpretation` resource to prevent LLM attention pollution)**, tenant/scope-isolated **MR-Mem TrueSpan v4.1.1 (`:8882`)** + **Statebar-MCP (`:8765`)** bridges with **Human-in-the-Loop Action Record certification (`DRAFT → EDITED → APPROVED → COMMITTED`) & physical `/v1/memory/purge` rollback/amendment**, and a 6-layer safety-guarded proactive health intervention engine (1-command reproducible demo in `scripts/demo_agent_closed_loop.py`).

---

> **当前主版本 `v2.5.1`（2026-12-24）**：在去云端直连、3 工具治理型 MCP 闭环、8 年三端无损主库合拢与全场景专业运动科学算法栈之上，正式完成 **睡眠分期算法 v2.1 与醒前持续亮屏前裁 / 晚到证据幂等自动重算（40ms 光学滑移 SQI / 跨文件时钟对齐 / 去趋势心率 / 迷走与静止硬门控 / 168ms 到达竞态免疫 / 回笼觉续睡解锁）**、**双档自适应血氧调度 + 零耗电 4 信号早期生病预警（`smart_spo2.py` + POSIX 重入 `flock` 原子锁 + 手机端单调时钟/有序拆链防泄漏）**、**深专注 `0x1A`（`deep_focus`）解析**、**多用户 HMAC RBAC 临床账本 Web UI 与原生 `health://guide/interpretation` MCP 指南**以及 **Ruff 债务基线 / 模块 LOC 反熵棘轮**（完整演进见 [DEV_LOG.md](DEV_LOG.md)）。

---

## 界面展示（212×520 跑道屏高保真预览）

### 1. 「个人中枢」晨雾瓷白交互表盘（顶部实时电量弧 + 心/氧/步 3 项胶囊 + 距睡计时）

![个人中枢晨雾瓷白交互表盘](docs/screenshots/hero-watchface.png)

### 2. 表盘内置「个人健康」交互中枢（含喝水 ×8、5 秒撤销、饮食运动量明细与额外小睡钻取）

![表盘内置个人健康交互中枢](docs/screenshots/health-hub.png)

### 3. 晨雾瓷白 Vela 快应用套件（全浅色无 Dark Mode · 150ms 静默退回 · 3 轴步态拉伸与每日壶铃）

![晨雾瓷白 Vela 快应用套件](docs/screenshots/quickapps-companion.png)

> 注：以上展示图由 [scripts/render_showcase.py](scripts/render_showcase.py) 直接基于表盘真实 4× 超采样底图（`wf_assets/bg_*.png`）与精确 LVGL 坐标 1:1 像素级渲染生成（已采用脱敏示例数据）。

---

## 核心特性（截至 v2.5.1）

- **睡眠分期算法 v2.1 与双档自适应血氧/生病预警（`v2.5.0` 新增）**：
  - **睡眠分期 v2.1 与醒前亮屏前裁/晚到证据重算（`v6_highfreq.py` + `sleep_calibrator.py`，`b113a57` / `a2b2ac6`）**：针对小米手环 11 实测 40ms 粗量化与腕部光学滑移噪声，重构 3 阶段留一法伪差清洗 + 逐分钟光学质量 `sqi`、跨文件 `±2s` 长包优先块去重与连续块时钟对齐（含末块中位比例兜底）、当晚前 25% 呼吸规律度绑定静止+迷走硬门控、限斜率（`±2.5 bpm/h`）Theil-Sen / 双向限速去趋势心率、SQI 折权 `SD1/SD2`、10–45m 渐进 REM 门控、>3.5h 后程 Process-S 衰减与摘表/亮屏/1Hz 前向唤醒护栏；进一步补齐**醒前持续卧床刷手机前裁**（`≥10m` 持续亮屏 + `≤3m` 短闪合并 + 连续 `≥25m` 静息低心率防漏 `SCREEN_OFF` 护栏 + 回缩重算 HRV）与**晚到 `phone_screen_*` / `v6.bin` 幂等自动重算**（原地刷新同日生物周期且保留 `key` 不重置喝水计数、严守 `manual_calibrated` 与原 `client_record_id`）；经作者自组织的 4 轮内部隔离上下文自审（非第三方背书）与 305.4h 双 PSG 离线盲测（含 40ms + 滑移退化）后，实盘深度睡眠虚高由 `40.8%` 收敛至 `19.2%`，醒后持续卧床玩手机由误判 `05:38醒` 精准裁回 `04:32醒`。
  - **双档自适应血氧调度与零耗电早期生病预警（`smart_spo2.py` + `daemon.py`，`2a6ebca`）**：在不增加日常耗电的前提下，常规态采用 **日常省电档（清醒静坐 3h / 睡眠 2.5h，日耗 `<1%`）**；每 15 分钟零耗电联合评估 4 项生理信号（夜间睡眠心率 `≥+5.5 bpm`、夜间 HRV 跌破 `SWC_low` 且 `z≤-0.8`、睡眠窗内 v6 IBI 夜间呼吸率 `≥+2.0 次/分`、近 18h Brage 非运动静息/睡眠心率残差），满足 `≥2` 项或确认低血氧时自动升档至 **高警戒/生病档（睡眠 45m / 清醒 60m）**，并在次日完整健康睡眠后提前平滑降回省电档；单次静息 `≤94%` 触发唯一一次 15 分钟确认复测（防死循环、过滤运动伪影、兼容 `stuck_all_day_guard`），支持 `GET /api/mobile/spo2/status` 与 `POST /api/mobile/spo2/mode` 一键手动切换 `sick/normal/auto`，底层采用重入安全 POSIX `flock` + 字段级原子落盘消除并发覆盖。
  - **Android `中枢 v1.5.16` 血氧防泄漏加固（`fc6d495`）**：本地 240s 自动关闭全面切换单调时钟 `elapsedRealtime()` + `spo2Lock` 同步，仅在 `setSpo2Mode(0)` 成功后清零 deadline；断连重连巡检读到 `mode=2` 一律强关 `mode=0`；停服/销毁时把 `setSpo2Mode(0)` + 150ms RFCOMM 刷新放进 `runConnectionLoop` 的 `finally` 且严格先于关 socket，配合 Doze `PARTIAL_WAKE_LOCK` 与 `MiWearProto` proto3 默认 `0` 解码彻底根治粘滞红光耗电。

- **全场景进阶专业运动遥测与三端主库合拢（`v2.4.0` 新增，详见 [PRO_SPORTS_ALGORITHMS.md](docs/PRO_SPORTS_ALGORITHMS.md) & [PRO_SPORTS_TELEMETRY_ROADMAP.md](docs/PRO_SPORTS_TELEMETRY_ROADMAP.md)）**：
  - **三端 8 年历史主库无损去重合并（`vault_merger.py`）**：保留原始导出包只读归档，自动清洗 iCloud 残缺空天与跨端搬运副本，将佳明 Connect/FR935、Apple Watch 与实时小米手环 11 合拢进唯一主库 `health_raw.db`，并用 `archive_*` 护栏确保历史归档零误推 Health Connect；
  - **Garmin `.FIT`/25 Hz IMU 解码与摆臂去噪（`garmin_fit.py` / `imu_denoiser.py`）**：零依赖解码 1 Hz 轨迹/海拔/心率/步频与 25 Hz CIQ `SensorLogger` 加速度，并在实测基准中证实上臂 6 轴刚体杠杆臂补偿（`lever_arm_compensate()`）可将起跑/冲刺 RMSE 压至 `0.37 m/s²`（追平腰部真值）；
  - **8 大主流专业运动科学算法与审计方法学升级（`pro_sports.py` / `xiaomi_sports.py` / `football_store.py` / `intervention_agent.py`）**：覆盖跑步/越野/徒步/骑行/力量/球类的 **Minetti (2002) GAP/NGP/VAM**、**Friel `Pa:Hr` 有氧解耦与步态漂移**、**ACSM+Swain 亚极量 $\text{VO}_2\max$ & Uth 基线**、**Daniels VDOT 与 5K–全马预测**、**MMP 与临界速度 CS/$D'$**、**Di Prampero 通用代谢功率 & Martin (1998) 骑行功率/Coggan NP**、**Coggan PMC（CTL 42d / ATL 7d / TSB）+ Foster 单调性/应变**、**Seiler 3 区间 TID & Treff 极化指数**，并完成 **默认 10 Hz 兼容 Kalman-RTS 轨迹平滑、1 Hz 手环心率自动融 GPX、84 天零初始化内外分离 ACWR 与 3 档情景分离 Brage 心率-动作残差**；
  - **手机一键双路闭环（`中枢 v1.5.15`）**：支持 SAF 自动目录监控、文件导入与系统「分享 → 中枢」直入 `.FIT`/`.GPX`，NAS 侧与 ±10 分钟手环 11 自动合并去重后立刻触发 Google Health Connect 原地更新，零重复记账。

- **基于生理遥测证据的睡眠校准引擎与双端数据留存加固（`v2.2.0` 新增）**：
  - **原厂隐藏高频信号开采与 MAD 清洗（`miband_sync/v6_highfreq.py`）**：零额外耗电解码 `SleepDetails v6` 扩展块中原生记录的 **`type=0x01` 逐拍心拍间期 IBI（10 ms 精度）** 与 **`type=0x00` 1 Hz 2-bit 腕动流（含单分钟最大连续活跃秒数 `maxBoutSec`，比分钟表高 60× 分辨率）**；采用 `[350, 1600] ms` 生理边界 + 21 拍滑窗 **MAD 伪差剔除**与严格相邻拍差分门控，纯 Python 计算频域 `LF/HF`、`HF_norm`、Poincaré `SD1/SD2` 及 RSA/EDR 衍生呼吸率与规律度。
  - **1 Hz 驱动去滞回、HMM Viterbi 睡眠校准与一键可回滚（`miband_sync/sleep_calibrator.py` + `raw_store.py`）**：用 1 Hz `maxBoutSec` 精准区分「3–4 秒翻身微动」与「≥15 秒持续清醒」，并结合 Borbély 超日节律先验的 **HMM Viterbi 全局 4 阶段解码**；每次校准自动将原会话与原分期快照落库 `sleep_calibration_history`，支持 `calibrate-sleep --revert <id>` / `POST /api/mobile/sleep/revert` 随时无损回退，绝不单向破坏覆盖。
  - **运动科学恢复度与统计门控昼夜节律指标（`miband_sync/intervention_agent.py`）**：接入 Plews & Buchheit **`LnRMSSD` 7 日滚动均值 / 最小有意义变化 `SWC`（`±0.5 SD`）/ 变异系数 `CV`（交感饱和早期预警）** 及 Phillips/Windred **14 天睡眠规律指数 `SRI`（0–100，含 `consecutivePairs >= 6` 统计学有效门控，低样本自动标 `preliminary`）**，直通 `miband.query` 与 `/api/agent/status`。
  - **重叠防回滚与 Health Connect 原位替换（`raw_store.py` + `mobile_bridge.py`）**：已校准会话与分期加装时间区间重叠保护，免疫后续手环旧截断包回滚或产生幽灵重复行；同时持久化保留原 `client_record_id`，配合手机端 `中枢 v1.4.12` 先删后插机制实现 Google Health 零重复原位重绘完整睡眠分层图，并补齐手机本地 30 天 `.bin` 留存与断网待传保险箱（`BandLocalRawVault`）。
- **AI Agent & MR-Mem 长期记忆治理闭环（`v2.1.0` 上线，`v2.2.0` 收束为 3 工具）**：
  - **零依赖极简 3 工具 MCP Server（`miband_sync/mcp_server.py`）**：标准 JSON-RPC 2.0 (`2024-11-05`) 协议，刻意收束为 **`miband.query`（只读观测）**、**`miband.memory`（记忆召回与鉴权/回滚治理）**、**`miband.intervene`（6 重护栏主动干预）** 3 个正交工具，消除多工具 Schema 对 Agent 的注意力污染。
  - **防记忆污染准入与物理回滚治理（`miband_sync/memory_governance.py`）**：默认开启 `MRMEM_REQUIRE_APPROVAL=true` 禁止裸写原始体征——必须先由 7 源算法生成结构化「每日行动记录」草稿（`DRAFT`），经主人独立令牌（`MRMEM_APPROVER_TOKEN`，Agent 无法自批）审阅/编辑/认定后按修订版本号（`session_id=miband11-action-<date>-r<rev>`）写入 MR-Mem；如事后发现算法误判，可一键触发 MR-Mem `POST /v1/memory/purge` 物理级联清除回滚（fail-closed 防假成功）或原子修订为 `r+1` 覆盖。
  - **租户/作用域隔离记忆桥（`miband_sync/memory_bridge.py`）**：按 `user_id=health:owner` / `scope=health:wearable` 幂等对接 MR-Mem TrueSpan v4.1.1（`/v1/memory/{add,search,purge}`）与 Statebar-MCP（`/v1/{observe,snapshot,state}`），绝不污染日常会话记忆。
  - **纵深护栏主动干预引擎（`miband_sync/intervention_agent.py`）**：检测 HRV 骤降、静息心率飙升、睡眠债、高压久坐、血氧低谷与 ACWR 负荷失衡；召回历史有效习惯后由结构化 LLM（或离线确定性策略）合成建议，经睡眠/开会/离家驾车/冷却/日预算/非诊断 6 重硬护栏裁决后下发腕端提醒，并将干预回执写回长期记忆形成闭环。
- **手机主站 SPPv2 蓝牙直连（零小米云端、已退役 Gadgetbridge）**：
  - 复用本地提取的 16 字节 AuthKey（无需重置手环），由 `android-bridge/` 零外部依赖 Kotlin 协议栈经 **BT Classic SPP RFCOMM Channel 5** 完成 `SPPv2 (0xA5A5 + CRC-16)` + `HKDF-SHA256 + AES-128-CCM/CTR` 加密直连，配合 Android `CompanionDeviceManager (CDM)` 与 `connectedDevice|location` 前台服务保活；NAS 端 `miband-ble-daemon` 运行在**自动 Phone ⇄ NAS 主站租约热备模式**（`--phone-failover-timeout 1200`：手机在线时静默 `STANDBY` 零抢链，手机断连或静默超 20 分钟自动接管，回归 15 秒内主动让权）。
  - 手机只做**极简无头透传**（`raw-bin` 上传、RPK 指令代理、`heartbeat` 指令拉取、手机通知转发、RPK/表盘无线 OTA、运动开始自动触发 Connected-GPS 经纬度回推），所有业务计算与数据真相 100% 留在 NAS。
- **完整二进制逆向解析与 Health Connect `schemaVersion: 2`**：
  - 完整解析小米手环 11 **`SleepDetails v6`**（兼容真实固件 `hdr_len == 17` 扩展头、纳秒时间戳遥测、10 分钟级睡眠 **HRV RMSSD** 与分段）、`DailySummary v5`、`DailyDetails v4`（修正 `is_worn` 误判 0、`g2/g6` 4 态识别与全天 HRV 压力）、手动点测/高心率警报及 **`TYPE_SPORTS`（`xiaomi_sports.py`）** 系统运动记录。
  - 通过 `/api/mobile/health/export` (`schemaVersion: 2`) 幂等双写至 **Google Health Connect**（步数与手环 1:1 差额对齐、15 分钟完整心率桶防截断、静息心率、血氧、睡眠分期、睡眠 HRV RMSSD、自然日喝水支持 `-1` 撤回、7 天宏量饮食、身体档案、运动与正念呼吸）。
- **7 源融合全天行为时间轴与睡眠生物日闭环**：
  - 融合手环分钟级步数/心率/压力、睡眠分段、手机局域网在家/外出（零定位权限 Home-LAN 监测）、车载蓝牙驾车识别、PC 60s 活跃心跳、饮食/补剂与运动记录，经实机标定输出全天分段行为画像（睡眠、深耕办公、外出通勤、驾车、运动、午睡补觉等）。
  - **`band-health-rpk` + `sync_water_state_cycle`**：彻底打通补剂、喝水 ×8 与饮食三账全部按**主睡眠生物日**刷新（修复 `v0.5.12` 变量遮蔽导致 `wf_data.txt` 静默失写，并在主睡切换后经手机桥静默拉起表盘刷新）。
- **办公护航 + 息屏安全番茄钟 + 3 轴 20Hz 物理标定拉伸**：
  - `DeskCoach` 融合手环 4 态、PC 键鼠空闲度、外出/离线/午睡静默门控与 WorkBench `NOW` 心流保护，杜绝午睡与离席期间的反复久坐误震；自动拉起的久坐拉伸页支持 2 分钟无操作自动退回表盘。
  - 经双轮 16 秒真机标定的 3 轴 20Hz 动态重力基线（`g0 ≈ 9.30`）+ 向心均值门控，隔离原地绕肩与室内/端杯走路，并内置每日壶铃峰谷计次。
- **跨厂商 8 年纵向生理资产沉淀与成员物理隔离档案（详见 [docs/LONGITUDINAL_PHYSIOLOGY_CASE_STUDY.md](docs/LONGITUDINAL_PHYSIOLOGY_CASE_STUDY.md)）**：
  - 实证复盘 2018–2026 年跨三代穿戴设备（Garmin → Apple Watch → 小米手环 11）的脱敏纵向体征曲线，系统揭示封闭厂商云的四大结构性缺陷（静默云端同步残缺、睡眠定时黑盒硬截断、跨厂商指标锁死与跨时区时钟畸变、多运动语义误分类），论证以低成本手环 + NAS 私有化管线掌握长期原始数据主权的必要性。
  - 提供零依赖流式 Apple Health 导入脚本（自动按 `HKTimeZone` 逐晚还原当地作息 + 多传感器睡眠去噪 + 中心填充率/折返率踢球自动识别）、Google `Timeline.json` 一键入库与只读物理隔离家庭健康看板（`/family`，SQLite `mode=ro` 零交叉污染）。
- **双档自适应血氧自愈与深度省电治理**：
  - 双档上下文联动 `SmartSpo2Scheduler` + `smart_spo2.py`（日常省电 3h/2.5h、零耗电生理预警自动升档 60m/45m、单次低血氧 15m 防死循环确认复测、手动 `sick/normal/auto` 接口），配合 `windowHistory` 封顶自愈围栏与 `中枢 v1.5.16` 单调时钟本地关窗/有序拆链，兼顾生病期密集追踪与日常零红光泄漏。
  - 增量分页安全 ACK（突破手环 10 文件分页硬上限）+ 持久化 `sweep/healthSync` 时钟 + `<1,750 B` RPK 硬预算压缩器，日常纯佩戴续航可达原厂级（`~0.12–0.22%/h`）。

---

## AI & Agent 主动干预闭环（`miband-mcp v2.3.0` · 一键可复现）

<p align="center">
  <img src="docs/screenshots/closed-loop-demo.gif" width="840" alt="零硬件一键复现 MCP JSON-RPC 2.0 主动干预闭环：睡眠护栏拦截、EWMA 异常检测、记忆驱动腕端提醒、冷却防打扰与 MR-Mem 召回">
</p>
<p align="center"><sub>由 <code>python scripts/demo_agent_closed_loop.py</code> 实测流程生成：100% 本地 MCP JSON-RPC 2.0 闭环演示睡眠拦截 → EWMA 异常检测 → 记忆驱动提醒 → 冷却去重 → MR-Mem 溯源召回。</sub></p>

```mermaid
flowchart LR
    Band["Mi Band 11 (SPPv2)"] -->|"HRV / HR / Sleep / Stress"| DB["NAS SQLite (health_raw.db)"]
    DB -->|"28d EWMA & Anomaly Detector"| MCP["miband-mcp v2.3.0 (3 Orthogonal Tools)"]
    MCP -->|"Scoped Add & Search"| MRMem["MR-Mem TrueSpan v4.1.1"]
    MCP -->|"Observe & Snapshot"| Statebar["Statebar-MCP"]
    MRMem -->|"Long-Term Recall"| Agent["LLM / Policy Reasoner"]
    Statebar -->|"Live Context"| Agent
    Agent --> Guard["6-Layer Safety Guardrails"]
    Guard -->|"desk_alert -> mobile_outbox"| Band
    Guard -->|"Episodic Receipt Writeback"| MRMem
```

> **零外部 API Key 一键跑通完整演示**（详见 [docs/AI_AGENT_CLOSED_LOOP.md](docs/AI_AGENT_CLOSED_LOOP.md)）：
> ```bash
> python scripts/demo_agent_closed_loop.py
> ```
> 脚本自动构建 14 天基线 + 1 天 HRV 骤降/高压力测试库、启动本地 TrueSpan v4.1.1 与 Statebar 协议桩、通过真实 MCP JSON-RPC 2.0 连续验证 **睡眠护栏拦截 → 清醒久坐结合长期记忆下发腕端干预 → 冷却护栏防打扰 → 回写长期记忆并成功召回** 全闭环。

---

## 系统架构（v2.5.0 手机主站 + 多设备合拢 + 睡眠 v2.1 + 自适应血氧与 AI 闭环）

```text
┌─────────────────────────────────────────────────────────────────────────┐
│                    Xiaomi Smart Band 11 (固件 4.100.161)                 │
│  • 「个人中枢」Lua+LVGL 交互表盘（电量弧 / 心氧步 / 距睡 / 轻压力）          │
│  • 4 套内置 Vela 快应用：个人健康 / WorkBench / 专注起身 / 足球状态        │
│  • 原生通知亮屏 + 原生应用折叠入「更多」+ 后台全天 HRV 压力 + 系统运动       │
└────────────────────────────────────▲────────────────────────────────────┘
                                     │ BT Classic SPP RFCOMM Ch5
                                     │ SPPv2 (0xA5A5 + CRC16) · HKDF + AES-CCM/CTR
┌────────────────────────────────────▼────────────────────────────────────┐
│  Android 手机无头桥（android-bridge/ · 中枢 v1.5.16 · CDM + 前台保活）    │
│  • 20m 分页增量拉取 .bin（本地 30d 保险箱 + 采集期防重跳过）→ raw-bin    │
│  • Garmin .FIT/.GPX 自动目录扫描 & 系统分享直入 → NAS 合拢 + 双推 HC     │
│  • RPK 实时透传 / 3m 心跳 / 单调时钟 240s 血氧自关 + 重连强关 + 有序拆链 │
│  • WorkManager 每 30m 幂等双写 Google Health Connect (含睡眠原位重绘)    │
└────────────────────────────────────▲────────────────────────────────────┘
                                     │ LAN / Tailscale HTTPS/HTTP（统一网关鉴权）
┌────────────────────────────────────▼────────────────────────────────────┐
│          家庭 NAS 单一真相源（web-console :8788 / SQLite）                │
│  • raw_bin/*.bin 永久归档 + health_raw.db（v6 HRV / v5 / v4 / Sports / 呼吸）│
│  • sleep_calibrator v2.1（40ms 光学 SQI / 时钟对齐 / 迷走硬门控 / 可回滚） │
│  • 8 源全天行为时间轴 + 睡眠生物日（补剂/饮水/饮食）+ WorkBench 桥接        │
│  • DeskCoach 办公护航 + smart_spo2 双档自适应血氧与零耗电生病预警 (:8788)  │
│  • miband-mcp v2.3.0 (3 正交工具 + 解读资源) + MR-Mem 准入回滚 + 6 重护栏  │
│  • 自动热备：miband-ble-daemon.service（20m 自动主站接力，平时静默 STANDBY）│
└─────────────────────────────────────────────────────────────────────────┘
```

---

## 开发路线图（Roadmap）

### 已完成（Phase 1 → Phase 2E）
- [x] **Phase 1（本地去云端建链与表盘/快应用闭环，v1.0–v1.6）**：逆向 BT Classic SPP Ch5 加密协议、实现 `SleepDetails v6` / `DailySummary v5` / `DailyDetails v4` 解码与纯 Python WatchFace V2 + OTA 通道，上线「个人中枢」表盘与 4 套晨雾瓷白快应用、`DeskCoach` 办公护航、智能静息血氧开窗及两轮深度省电优化。
- [x] **Phase 2A（Health Connect `schemaVersion: 2` + NAS Mobile Bridge API）**：上线 `/api/mobile/health/export`（含睡眠 10 分钟级 HRV RMSSD、15 分钟完整心率桶、手环 1:1 步数对齐、自然日喝水撤回、7 天宏量饮食、身体档案、运动与正念呼吸），实现手机端无头幂等双写。
- [x] **Phase 2B（手机中枢 SPPv2 接管、原生呼吸逆向 & Gadgetbridge 退役，v2.0.0）**：零依赖 Kotlin `android-bridge/` 在 Android 15 实机通连，完成 `raw-bin` 同步、RPK 透传、手机通知转发、无线 RPK/表盘 OTA、运动 Connected-GPS 经纬度回推、原生「呼吸」正念二进制拆包入库（`00_06_00_v2` 密集心率流提取 + `00_09_00_v2` 警报隔离，连续两日实机验证）、7 源全天行为时间轴、`band-health-rpk` 睡眠生物日归零修复及血氧 `mode=2` 粘滞自愈。
- [x] **Phase 2D（AI Agent + MCP + MR-Mem 准入治理闭环 & 架构清债，v2.1.0）**：上线零依赖 `miband-mcp` JSON-RPC 2.0 服务端、MR-Mem TrueSpan v4.1.1 / Statebar-MCP 幂等隔离桥、行动记录准入闸门与独立令牌物理 `/v1/memory/purge` 回滚治理（`memory_governance.py`）、28 天 EWMA 多信号异常检测、6 重纵深安全护栏主动健康干预引擎及一键闭环演示脚本；同步完成全仓工程清债（`http_utils.py`、`web_console.py` + `web_assets/` 模板外置、消除静默吞异常、抽离 `rpk-shared/interconnect.js`）及书房办公内确定性 `desk_break` 微活动切分。
- [x] **Phase 2E（Health Connect 加固、MCP 3 工具收束、双基准临床 PSG 验证、1 Hz 步频耦合 GPS 去噪与 Phone ⇄ NAS 自动接力，v2.2.0）**：修复睡眠分期反向覆盖与单点 HRV 覆盖、升级手机伴生端 `中枢 v1.4.12 → v1.4.14`（权限过滤隔离写、`BandLocalRawVault` 本地 `.bin` 保险箱、状态机优先根治 Connected-GPS 60 秒断流与 `PAUSE` 真关 GPS、**重连 `GET_SPO2` 主动巡检自愈**）；将 `miband-mcp` 收束为 **`miband.query` / `miband.memory` / `miband.intervene` 3 个正交工具**；拆包 `SleepDetails v6` 逐拍 IBI（`0x01`）与 1 Hz 腕动（`0x00`）升级 **HMM + Viterbi 睡眠校准** 并接入 Plews `LnRMSSD`（7 日 SWC/CV）与 14 天 `SRI`；拆包 `TYPE_SPORTS` 1 Hz `Details v9`（含暂停/恢复分段）并落地 **ZUPT 零步频锚定 + 步频耦合速度门控 GPS 去噪** 与 `DailySummary v5` 24-bit 站立小时修复；落地 **Phone ⇄ NAS 自动 20 分钟主站租约接力**（NAS `miband-ble-daemon` 实盘进入静默 `STANDBY` 零抢链），全套单测 **`111 passed`**；完成 **双基准临床 PSG 离线 LOSO 交叉验证（49 例 / 305.4h）**：**PhysioNet Walch 2019（N=31 / 220.4h）** 实证 1 Hz 2-bit 腕动零量化损失（4 阶段 $\kappa=0.399$ / 3 阶段 $75.7\%$ / 2 阶段 $92.0\%$）并修正原启发式清醒过平滑；**PhysioNet SLPDB（18 例 / 16 患者临床呼吸暂停 PSG / 85.0h / 36.8 万心拍）** 实证 10 ms `0x01` IBI 特征保真度 `r=0.996–1.000` 零损失、加入 `v6_highfreq.py` 频域/RSA 让纯心率分期 $\kappa$ 翻倍（`+99.8%` 4 阶段 / `+108.8%` 3 阶段），并在健康与病理双队列独立复现 `tw=0.25–0.50` 为最优抗过平滑带（详见 [docs/PSG_VALIDATION_REPORT.md](docs/PSG_VALIDATION_REPORT.md)）。

- [x] **Phase 2F（睡眠分期 v2.1、双档自适应血氧与零耗电生病预警、运动 v3 双表合拢加固，v2.5.0）**：完成 `SleepDetails v6` 40ms 光学滑移 SQI 清洗与跨文件时钟对齐、去趋势心率与迷走/静止硬门控（经内部多轮隔离上下文自审、305.4h 双 PSG 盲测与 12 场真实夜间睡眠无损重算）；上线 `smart_spo2.py` 双档自适应血氧调度（日常 3h/2.5h、零耗电四信号生理预警自动升档 60m/45m、单次低血氧 15m 确认复测、手动 `sick/normal/auto` 接口与重入 POSIX `flock` 并发防覆盖）；升级 `中枢 v1.5.16` 单调时钟本地血氧自关、断连重连强关与有序拆链防泄漏；全套单测 **`187 passed`**。

### 进行中（Phase 2C：实测标定与稳定性长测）
- [ ] **手机桥 48–72 小时纯日常净续航验收**：在 `v2.5.0` 双档自适应血氧与 `中枢 v1.5.16` 单调时钟防泄漏上线稳定后，记录满电无 OTA 状态下的 48h 电量曲线，核实手机直连场景下的稳定耗电率（目标 `≤ 0.25%/h`）。
- [ ] **Connected-GPS 户外实跑与全运动项核验**：在户外健走/跑步/足球场景复测 `中枢 v1.5.16` 手机按需 GPS 经纬度回推、`PAUSE` 真关 GPS 与 NAS 两层去噪效果，并积累 14–30 晚数据做个人自监督校准。

### 下一阶段规划（Phase 3：外设硬件与长期演进）
- [ ] **便携 10Hz GNSS + 脚部 IMU 足球数据采集模块**（详见 [docs/FOOTBALL_POD_HARDWARE_SPEC.md](docs/FOOTBALL_POD_HARDWARE_SPEC.md)）：突破手环无独立 GNSS、无陀螺仪回调、手腕测不出射门/触球冲击的硬件天花板，以 BLE 方式回传给手机桥与 NAS 足球复盘看板。
- [ ] **MR-Mem 生产专属健康凭证与伴随式周报 Agent**：为 NAS 生产实例签发独立 `health:owner` 最小权限 Token，自动按周汇总 `health_raw.db` + 14 天 `SRI` + MR-Mem 干预成效评估。

---

## 当前卡点与改进方案（Bottlenecks & Improvement Plan）

| 类别 | 当前真实卡点 | 实证现象 / 根因 | 已落地缓解措施 | 下一步可执行改进方案 |
| :--- | :--- | :--- | :--- | :--- |
| **固件限制** | 血氧 `SET_SPO2` 无法设采样间隔，偶发 `mode=2` 粘滞高耗电 | 固件 `4.100.161` 硬忽略 `interval` 且拒收 `mode=1`；若关窗 `SET_SPO2(0)` 期间蓝牙断连，手环会一直保持 `mode=2` 红光常开（实测半天多耗 ~10%+ 电量） | 已上线双档自适应 `smart_spo2.py` + `SmartSpo2Scheduler`（日常 3h/2.5h、预警/生病 60m/45m、15m 低血氧确认复测与封顶 `windowHistory` 防卡死守卫）+ `中枢 v1.5.16` **单调时钟本地自关 + Doze WakeLock + 重连 `GET_SPO2` 一律强关 `mode=0` + 停服有序拆链** | 在迭代稳定后的 48–72h 净续航基线中验证日常 `<1%/天` 血氧开销与生病自动升档实盘表现 |
| **睡眠算法边界** | 原厂固件 `<3h` 短睡不输出分期，且偶发震动/翻身后微觉醒滞回过长 | 固件 `4.100.161` 对 `<180m` 短睡（`hdr=c0...`）省略 `TYPE17` 分期，并常在短促震动后把 18–33m 零步低心率静卧标成 `AWAKE` | 已上线 `sleep_calibrator.py`（1 Hz 去滞回 + 经 Walch/SLPDB 双基准 PSG 标定的 HMM Viterbi `tw=0.50` + 一键无损回滚 `--revert` + Health Connect 原位替换） | 积累 14–30 晚自由佩戴 `0x01 IBI + 0x00 1Hz` 夜间数据，在 PSG 转移骨架上微调个人自监督发射层缩放 |
| **续航观测** | 手机主站接管后的长周期纯日常耗电基线尚未封板 | 手机接管首日叠加了多次 OTA、血氧 `mode=2` 卡死与午睡期久坐误提醒，尚缺干净的 48h 净基线 | 已上线血氧重连自愈、`DeskCoach` 离席/午睡门控与主睡眠生物日周期同步 | 连续记录 48–72h 无 OTA 电量轨迹；若手机桥频繁重连耗电高于 NAS，合并 `heartbeat` 与 `raw-bin` 唤醒窗口 |
| **单手腕硬件边界** | 无法独立记录户外精准轨迹、球场热图与陀螺仪姿态 | 实机标定确认小米手环 11 标准版无独立 GNSS；Vela 仅开放 20Hz 3 轴加速度计（陀螺仪 0 样本、计步报 `code=203`），且无 90 分钟熄屏运动保活 | 已落地 `中枢 v1.5.16` 状态机优先 Connected-GPS（`PAUSE` 真关 GPS + 健走慢跑保真）+ 1 Hz `Details v9` 步频耦合 ZUPT 去噪；3 轴 20Hz 标定拉伸/壶铃 | 户外长程复测跑步/踢球轨迹；高阶足球数据按 [FOOTBALL_POD_HARDWARE_SPEC.md](docs/FOOTBALL_POD_HARDWARE_SPEC.md) 走独立 10Hz GNSS + 脚部 IMU 外设 |
| **通信载荷上限** | 手环 `@system.interconnect` 单包硬上限约 2 KB | 超过 ~2,048 B 的 JSON 载荷会被固件静默丢弃（无报错回调），极易导致表盘停更 | 新增 `compact_summary_for_rpk()` 硬压在 `< 1,750 B`（实测 ~1.3 KB）并加单测门禁 | 若未来扩展周趋势/多任务卡片，拆分为 `get_summary` + `get_detail(page)` 按需分页协议，永不塞进单包 |
| **行为时间轴精度** | 极短午睡、摘表静置与室内低步数走动仍可能出现边界抖动 | 历史部分 `DailyDetails v4` 曾因 `is_worn` 误判 0 污染置信度；且未佩戴手机出门时缺少在家/外出事件 | 已修复 `is_worn`、站立 24-bit 位图、事件去重与运动-外出融合，引入 Home-LAN / 车载蓝牙 / `pc_presence_history` | 收集 1–2 周真实标签（起床/办公/午睡/通勤/运动）做混淆矩阵复核，微调时间轴段合并阈值 |
| **单主站限制（已自动接力闭环）** | RFCOMM Channel 5 同一时间仅允许单主站直连 | 手机桥与 NAS 守护进程双开会互相抢链导致高频断连 | 已落地 **Phone ⇄ NAS 自动主站租约仲裁**（`evaluate_master_lease`，默认 20m 超时）：手机在线期间 NAS 静默 `STANDBY` 零抢链，断连/超时自动接管，手机回归 15s 内主动让权 | 在日常关机/离家场景长测自动接管与回归平滑交接耗时 |

---

## 仓库目录结构

```text
miband11-personal-terminal/
├── miband-sync/                  # Python 后端：MiWear SPPv2 协议栈、v6/v4/Sports 解析、行为时间轴、DeskCoach、表盘编译器
│   ├── miband_sync/
│   │   ├── xiaomi_proto.py       # 零依赖 Protobuf2 编解码（Auth/System/Health/Notification/WatchFace/RPK/DataUpload/GPS）
│   │   ├── xiaomi_v2.py          # BT Classic SPP Ch5 链路、增量分页安全 ACK、原生通知、应用显隐、压力与血氧控制
│   │   ├── xiaomi_health.py      # SleepDetails v1..v6 (hdr_len=17 & 10m HRV) / DailySummary v5 / DailyDetails v4 (is_worn) / 原生呼吸正念与警报
│   │   ├── xiaomi_sports.py      # 系统运动记录（TYPE_SPORTS）二进制解析与 Health Connect 映射
│   │   ├── v6_highfreq.py        # SleepDetails v6 逐拍 IBI (0x01) 频域 LF/HF + RSA 衍生呼吸率与 1Hz 2-bit 腕动 (0x00) 提取引擎
│   │   ├── sleep_calibrator.py   # 融合逐拍 IBI 频域/RSA + 1Hz 腕动的 HMM Viterbi 睡眠 4 阶段解码、去滞回与 Cohen's kappa 评估
│   │   ├── mobile_bridge.py      # 手机桥 API（Health Connect v2 导出与睡眠原位替换、raw-bin 上传、RPK 代理、outbox 指令、7 源行为时间轴）
│   │   ├── mcp_server.py         # 零依赖 MCP JSON-RPC 2.0 服务端（miband-mcp v2.3.0，暴露 3 个正交工具：miband.query / memory / intervene + 内置解读指引资源，兼容旧别名）
│   │   ├── memory_bridge.py      # MR-Mem TrueSpan v4.1.1 (/add,/search,/purge) + Statebar-MCP 幂等隔离桥接
│   │   ├── memory_governance.py  # 行动记录提案、独立令牌鉴权认定、物理级联回滚与原子修订（r+1）治理引擎
│   │   ├── intervention_agent.py # 28d EWMA 异常检测、长期记忆召回、6 重纵深安全护栏与 LLM/策略主动干预闭环引擎
│   │   ├── raw_store.py          # SQLite 原始库、睡眠校准重叠防覆盖护栏、4 态活动分类器、HRV 压力分级、运动/正念表
│   │   ├── aggregator.py         # 睡眠多源去重、主睡/午睡分类、防稀释 deepSleepPct、sleepEpisodes 与幂等 Webhook
│   │   ├── daemon.py             # 变化驱动自动推送状态机、重入 POSIX flock 原子落盘、Phone⇄NAS 主站租约仲裁、双档 SmartSpo2Scheduler、RPK 命令分发
│   │   ├── smart_spo2.py         # 双档自适应血氧调度、零额外耗电 4 信号生病预警（睡眠心率/HRV/v6 夜间呼吸率/Brage 残差）、15m 低血氧确认复测与手动模式 API
│   │   ├── desk_coach.py         # 久坐心流保护、午睡/离家/离线静默、高压提前放松提醒、息屏番茄钟与专注评分
│   │   ├── watchface_builder.py  # 纯 Python WatchFace V2 (0x5AA53412) 编译器 + 「个人中枢」Lua 源码
│   │   ├── band_bridge.py        # 睡眠生物日（补剂/饮水/饮食）联动、2KB RPK 硬压缩器、距睡/距餐计时
│   │   ├── workbench_bridge.py   # WorkBench 只读聚合 + 手腕精简拍板提炼
│   │   ├── http_utils.py         # 零依赖公共 HTTP 传输层（统一客户端 JSON 请求与服务端 Handler 基类/常量时间鉴权）
│   │   ├── family_vault.py       # 严格物理隔离只读家庭成员健康档案读取器（SQLite mode=ro，生命阶段基线切换）
│   │   ├── geo_calibration.py    # 8 年 GPS 轨迹标定引擎（WGS84/GCJ02、OSRM、Gemini+OSM 驻点标定、矿区多边形、Google Timeline 导入与踢球几何识别）
│   │   ├── web_console.py        # 统一 NAS 就绪度看板 + 轨迹地图 + 家庭隔离看板 + Mobile Bridge + AI Agent HTTP 主服务（:8788，零内联 HTML）
│   │   ├── web_assets/           # 外置前端静态模板（readiness_console.html / tracks_map.html / family_dashboard.html）
│   │   ├── football_web.py       # 向后兼容门面（re-export web_console，保证历史 systemd / 测试零破坏）
│   │   ├── football_store.py     # 足球状态 SQLite、GPX 5 维解析、GCJ-02 纠偏与球场平行校准
│   │   └── wf_assets/            # 4× 超采样晨雾瓷白表盘 PNG 底图与预览图
│   ├── scripts/                  # render_wf_assets.py · import_apple_health.py（流式多传感器睡眠清洗 + 自动 HKTimeZone + 踢球识别）
│   ├── tools/                    # Windows PC 60s 活跃心跳脚本与计划任务安装脚本
│   ├── deploy/                   # systemd 用户服务模板（ble-daemon 备链 / web-console 主服务）
│   ├── compose.yaml              # Docker 编排（HTTP serve + SMB inbox 兜底导入）
│   └── tests/                    # 198 个 pytest 单元测试（协议/Sleep v2.1 40ms 光学 SQI 与时钟对齐/双档自适应血氧与模拟 POSIX flock 重入/呼吸正念/1Hz Sports 与 Kalman-RTS ZUPT/LnRMSSD SWC/SRI/Phone⇄NAS 主站接力/电量通知关联打点/3 工具 MCP/Agent 治理/多用户 HMAC 鉴权与 1Hz 轨迹/三端主库合并/Garmin FIT 与 25Hz IMU/专业运动科学算法）
├── android-bridge/               # 零依赖 Kotlin SPPv2 手机无头桥（RFCOMM 探针、加密握手、RPK/OTA/通知/Connected-GPS/重连 GET_SPO2 巡检 + 协议单测）
├── rpk-shared/                   # 4 套快应用公共通信库（interconnect.js：统一连接状态机、JSON 解帧、发送封装与 150ms autoClose）
├── band-health-rpk/              # 内置 Vela 快应用「个人健康」（主睡眠周期饮水与补给刷新 / 额外小睡钻取 / 150ms 自动回退）
├── band-workbench-rpk/           # 内置 Vela 快应用「WorkBench」（游标防重放 / 待我拍板 / NOW / 150ms 自动回退）
├── band-focus-rpk/               # 内置 Vela 快应用「专注起身」（3 轴 20Hz 室内步态校准 / 公平分步评分 / 2m 未操作自动退出）
├── band-football-rpk/            # 内置 Vela 快应用「足球状态」（50Hz IMU 15m 折返波形 / 赛后复盘）
├── scripts/
│   ├── demo_agent_closed_loop.py # 1 命令零凭证可复现端到端闭环演示（Telemetry -> MCP -> MR-Mem -> Guardrail -> Band -> Writeback）
│   ├── eval_walch_psg.py         # PhysioNet Walch (2019) N=31 临床 PSG 离线 31 折 LOSO 验证与 1 Hz 2-bit 零量化损失消融脚本
│   ├── eval_slpdb_psg.py         # PhysioNet SLPDB (18 例/16 患者临床呼吸暂停 PSG) 10ms `0x01` IBI 频域增益与碎片化压力测试脚本
│   └── render_showcase.py        # 1:1 像素级手环 11 展示图渲染脚本
├── docs/
│   ├── screenshots/              # README 高保真展示图
│   ├── LONGITUDINAL_PHYSIOLOGY_CASE_STUDY.md # 8 年跨三代设备脱敏纵向体征案例：论证连续生理监测与本地数据私有化的必要性
│   ├── REAL_WORLD_MERGE_AND_CALIBRATION_CASES.md # 真实三端合并对账、睡眠校准、ZUPT/摆臂去噪与跨仓 Commit 溯源案例集（脱敏版）
│   ├── PRO_SPORTS_ALGORITHMS.md  # 全场景专业运动科学算法参考（GAP/NGP/VAM、Pa:Hr、VO2max、VDOT、CS、骑行功率、PMC/Foster、Seiler TID/PI）
│   ├── PRO_SPORTS_TELEMETRY_ROADMAP.md # 进阶与专业运动数据体系四阶段演进方案（含多部位摆臂去噪下限实测结论）
│   ├── PSG_VALIDATION_REPORT.md  # 双基准临床 PSG 离线交叉验证报告（Walch N=31 + SLPDB N=18 呼吸暂停 / 305.4h）
│   ├── AI_AGENT_CLOSED_LOOP.md   # MCP 工具契约、MR-Mem 作用域隔离、6 重安全护栏与端到端闭环实测记录
│   ├── ANDROID_BRIDGE_SPEC.md    # Stage 2A & 2B 手机桥接、Health Connect v2、自适应血氧与 `.FIT`/`.GPX` 双推规范（至 v1.5.16）
│   ├── BATTERY_OPTIMIZATION_REPORT.md  # 多轮续航审计、血氧 mode=2 粘滞排障与省电优化报告
│   └── FOOTBALL_POD_HARDWARE_SPEC.md   # Phase 3 便携 10Hz GNSS + 100Hz 6轴通用专业运动 Pod 硬件规格书
├── DEV_LOG.md                    # 从零接管到 v2.5.1 全 23 阶段开发日志、时间线索引、实机踩坑复盘与改进路线
└── LICENSE                       # MIT 开源许可证
```

---

## 快速开始

### 1. 安装与运行单元测试（`miband-sync`）

```bash
cd miband-sync
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pytest -q
```

### 2. 配置环境变量

```bash
cp miband-sync/.env.example miband-sync/.env
# 填入你的 MIBAND_BLE_MAC（如 AA:BB:CC:DD:EE:FF）与本地 MIBAND_BLE_AUTHKEY_FILE 路径
# 切勿将 .env 或 authkey 文件提交到 Git！
```

### 3. 运行形态与部署边界

| 组件 | 运行形态 | 职责边界 |
| :--- | :--- | :--- |
| **`android-bridge`**（主站） | Android 15 手机前台服务 (`connectedDevice\|location`) + CDM | 持有手环 BT Classic SPP Ch5 主链；负责 `raw-bin` 同步、RPK 透传、手机通知转发、无线 OTA、按需 Connected-GPS 及 Health Connect 双写 |
| **`web-console`**（主服务，兼容别名 `football-web`） | NAS 宿主机 `systemd --user`（`:8788`） | 承载全部 `/api/mobile/*`、`/api/agent/*`、7 源行为时间轴、睡眠生物日、DeskCoach、血氧自愈调度、就绪度看板与 PC 心跳 `/api/pc-presence` |
| **`ble-daemon`**（自动热备） | NAS 宿主机 `systemd --user` | 默认启用 `--phone-failover-timeout 1200`（20 分钟租约仲裁）：手机桥在线期间静默保持 `STANDBY` 零抢链，手机断连或静默超 20 分钟自动拉起接管，手机回归 15 秒内主动让权 |
| **`pc-presence`** | Windows 本机计划任务 | 每 60s 上报键鼠空闲、锁屏与前台进程名，驱动心流保护、久坐计时与专注评分 |

```bash
# 启动 NAS 统一就绪度 / 手机桥 / AI Agent 服务（默认 :8788，兼容旧别名 football-web）
miband-sync web-console --host 127.0.0.1 --port 8788

# （备用）当手机桥关闭、需用 NAS 蓝牙直连刷表盘/快应用时：
miband-sync build-watchface --id 167299129 --name "个人中枢" --install --activate
miband-sync install-rpk path/to/com.jason.healthband.rpk
```

---

## 验证矩阵（单测覆盖 vs 实机验证边界）

> 本项目仅针对 **Xiaomi Smart Band 11 (`miwear.watch.q66cn`, 固件 `4.100.161`)** 做过实机校准，并非通用穿戴协议框架；所有单测（当前 `main` 全量 **`201 passed`**）、内部隔离上下文 AI 自审流程与 PhysioNet 离线脚本均为作者自组织工程验证，**不构成外部第三方机构或临床背书**（任何外部复核者可直接按仓库脚本独立复现）。

| 验证层级 | 证据来源 | 覆盖内容 |
| :--- | :--- | :--- |
| **自动化单测（201 pytest + Kotlin/ESM 套件）** | `miband-sync/tests/`（`pytest -q`，201 passed）+ `android-bridge/` 跨语言协议测试 + `rpk-shared/` ESM 断言 | SPPv2 帧拼包/断帧/CRC 重同步、跨语言 HKDF/AES-CCM/CTR/`GET_SPO2` 黄金向量、`SleepDetails v6` v2.1（40ms 光学滑移 SQI / 跨文件时钟对齐 / 1Hz `0x00` 腕动解码）、`DailySummary v5`、`DailyDetails v4`、原生「呼吸」提取、`TYPE_SPORTS` 1 Hz `Details v9` + `0x1A deep_focus` + 10 Hz 兼容 Kalman-RTS/ZUPT GPS 去噪与 1 Hz 手环心率融 GPX、`sleep_calibrator.py` v2.1（含醒前持续亮屏前裁、168ms 到达竞态、晚到 `v6.bin` 单次幂等重算、防漏 `SCREEN_OFF` 护栏与回笼觉续睡解锁）、`smart_spo2.py` 双档自适应血氧/零耗电生病预警/15m 复测/重入 POSIX `flock` 模拟、`LnRMSSD`/14d `SRI`、84 天零初始化内外分离 ACWR 与 3 档情景分离 Brage 残差、Phone ⇄ NAS 自动主站租约、Health Connect v2、8 源全天时间轴、`DeskCoach`、WatchFace V2 编译门禁、`miband-mcp v2.3.0` 3 工具与物理回滚治理、多用户 HMAC 鉴权与 1 Hz 轨迹接口、Google 时间轴/Apple Health 导入、只读家庭隔离看板、三端无损主库合拢（`vault_merger.py`）、Garmin `.FIT`/25 Hz IMU 与上臂刚体摆臂去噪、`pro_sports.py` 全套专业运动科学算法及反熵棘轮（`test_density_ratchets.py`） |
| **临床 PSG 双基准离线验证（49 例 / 305.4h，严格区分传感上限与出厂零训练引擎）** | PhysioNet **Walch 2019**（N=31 / 220.4h）+ PhysioNet **SLPDB 呼吸暂停 PSG**（18 例 / 16 患者 / 85.0h / 36.8 万心拍） | ① **离线 LOSO 训练探针（`GBDT+PV`，未部署进 NAS）**：实证手环 `1Hz 2-bit` 腕动（Walch `κ₄=0.399` 持平 50Hz）与 `10ms IBI`（SLPDB `κ₄=0.315`，在 LOSO 波动内持平 4ms ECG 且相对粗 0.2Hz 心率翻倍）本身几乎无量化信息损失，并锁定 `tw=0.25–0.50` 为抗过平滑甜点；② **为何出厂不直接套实验室权重**：跨设备/跨时长协变量偏移会把真实 354m 分段睡眠压崩成 `Deep=6m/REM=0m`，因此出厂只迁移域不变转移矩阵与 `tw=0.50`；③ **实盘零训练 `sleep_calibrator.py` v2.1 单模态盲测**：因两公开数据集各自缺失另一半传感器，Walch（缺 IBI）得 `κ₄=0.135 / κ₂=0.346`（睡/醒 `>90%`），SLPDB（缺腕动、40ms 量化）纯睡眠内部 `L/D/R κ=0.167`（较 v1 提升 3×、`DEEP↔REM` 错判 `0` 分钟）；在双模态齐全的真实手环 11 上稳定解决原厂 `<3h` 零分期与 `113m→6m` 假清醒滞回 |
| **实机验证（Mi Band 11 + Android 15 + NAS + PC）** | 物理小米手环 11 (`4.100.161`) + vivo X Fold5 (Android 15 / OriginOS 5) + 家庭 NAS | 手机 SPPv2（自 `中枢 v1.4.13` 起稳定直连并退役 Gadgetbridge，现运行 `v1.5.16`）；手机通知亮屏转发、无头 RPK/表盘无线 OTA（实刷内置「个人健康」快应用）、原生「呼吸」正念连续两日入库导出、**12-16 睡眠去滞回（清醒 `113m→6m`）与 12-17 1 Hz 边界精修 + HMM 重建（`01:57→05:57 / 240m`，13 点 HRV `46ms`）实机同步 Google Health**、**12-17 户外健走 Connected-GPS 实跑取证（拆包 40 KB `01_16_00_v9.bin` 两段 1,595 秒 1 Hz 遥测对齐入库 `sport_workout_samples`、状态机优先根治 60s 断流与 `PAUSE` 关 GPS、`25m/8kmh` + ZUPT 重锚两层消融将峰值毛刺 `10.86→8.00 km/h` 且消除运动/外出叠片）**、NAS `miband-ble-daemon` 实盘自动进入 `STANDBY` 热备零抢链、主睡眠切换自动归零补给/饮水、`GET_SPO2` 现场排障关闭粘滞 `mode=2`、**NAS 实机 `miband-mcp v2.3.0`（3 工具）stdio 与 `/api/agent/{status,evaluate}` 联调** |

---

## 延伸阅读

- **[docs/LONGITUDINAL_PHYSIOLOGY_CASE_STUDY.md](docs/LONGITUDINAL_PHYSIOLOGY_CASE_STUDY.md)** — 8 年跨三代穿戴设备脱敏纵向体征案例：用实证数据揭示厂商云四大结构性缺陷与小米手环 11 私有化管线的必要性
- **[docs/REAL_WORLD_MERGE_AND_CALIBRATION_CASES.md](docs/REAL_WORLD_MERGE_AND_CALIBRATION_CASES.md)** — 真实后台三端无损合并对账、实盘睡眠去滞回/HMM 校准、Connected-GPS ZUPT 消融、多部位摆臂去噪与跨仓 Commit 溯源案例集（已严格脱敏）
- **[docs/PRO_SPORTS_ALGORITHMS.md](docs/PRO_SPORTS_ALGORITHMS.md)** — 全场景进阶专业运动科学算法参考手册（Minetti GAP/NGP/VAM、`Pa:Hr` 有氧解耦、亚极量 $\text{VO}_2\max$、VDOT、临界速度、骑行功率/NP、Coggan PMC + Foster 单调性/应变、Seiler TID/PI 与 API 契约）
- **[docs/PRO_SPORTS_TELEMETRY_ROADMAP.md](docs/PRO_SPORTS_TELEMETRY_ROADMAP.md)** — 进阶与专业运动数据体系四阶段演进方案与多部位摆臂去噪下限实测结论
- **[docs/PSG_VALIDATION_REPORT.md](docs/PSG_VALIDATION_REPORT.md)** — 双基准临床 PSG 离线交叉验证报告（PhysioNet Walch N=31 + SLPDB 18 例呼吸暂停 / 305.4h、1 Hz 2-bit 与 10 ms IBI 零量化损失消融与过平滑审计）
- **[docs/AI_AGENT_CLOSED_LOOP.md](docs/AI_AGENT_CLOSED_LOOP.md)** — AI Agent + MCP Server + MR-Mem TrueSpan v4.1.1 长期记忆与 6 重护栏主动干预闭环详解与一键演示
- **[DEV_LOG.md](DEV_LOG.md)** — 从零接管至 `v2.5.1` 全 23 阶段开发日志、时间线索引、硬核踩坑全景复盘、当前卡点与改进方案
- **[docs/ANDROID_BRIDGE_SPEC.md](docs/ANDROID_BRIDGE_SPEC.md)** — Stage 2A & 2B 手机无头桥协议、Health Connect `schemaVersion: 2`、自适应血氧 API 与 `.FIT`/`.GPX` 双推规范（至 `v1.5.16`）
- **[docs/BATTERY_OPTIMIZATION_REPORT.md](docs/BATTERY_OPTIMIZATION_REPORT.md)** — 多轮实机续航审计、血氧 `mode=2` 粘滞异常耗电排障与省电优化报告
- **[docs/FOOTBALL_POD_HARDWARE_SPEC.md](docs/FOOTBALL_POD_HARDWARE_SPEC.md)** — Phase 3 便携 10Hz GNSS + 100Hz 6轴通用专业运动 Pod 硬件规格书

---

## 安全与使用须知

1. **AuthKey 凭证变更与恢复说明**：在手环端执行「恢复出厂设置」或重装官方「小米运动健康」执行「解除绑定」**并不会永久锁死设备**，只会令当前本地保存的 16 字节 AuthKey 失效。重新用官方 App 配对提取新 AuthKey 并更新配置（恢复出厂时再重刷自定义 `.rpk` 与 `.face`）即可完整恢复。
2. **隐私与脱敏声明**：本公开仓库中的所有 MAC 地址、局域网 IP、用户标识、设备 ID 与示例健康数据均已脱敏替换为占位符，真实凭证仅通过本地 `.env` / 受限权限密钥文件注入。
3. **协议致谢**：蓝牙加密握手、Protobuf 字段号与活动数据分片机制参考了开源项目 [Gadgetbridge](https://codeberg.org/Freeyourgadget/Gadgetbridge) 及社区 WatchFace V2 格式研究；本项目代码为纯 Python / Kotlin / Vela JS 独立实现，仅用于个人设备数据自主管理与学习研究。

---

## License

本项目采用 **[MIT License](LICENSE)** 开源发布。版权所有 © 2026 Jasonatafricanow — 自由使用、修改与分发，保留版权与许可声明即可，软件按「现状（AS IS）」提供，不附带任何明示或暗示担保。

---

*如果这个无云手环与本地健康管线项目帮到了你，欢迎点个 ⭐ 让更多折腾党看到。*
