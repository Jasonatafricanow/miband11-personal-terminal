# miband11-personal-terminal

[English](README.md) | **简体中文** | [LLM 阅读导览](llms.txt)

[![GitHub Release](https://img.shields.io/github/v/release/Jasonatafricanow/miband11-personal-terminal?style=flat-square&color=0284C7)](https://github.com/Jasonatafricanow/miband11-personal-terminal/releases)
[![Official MCP Registry](https://img.shields.io/badge/MCP%20Registry-Official-0A66C2?style=flat-square)](https://registry.modelcontextprotocol.io/v0.1/servers/io.github.Jasonatafricanow%2Fmiband-mcp/versions/latest)
[![M8ven Score](https://m8ven.ai/badge/mcp/jasonatafricanow/miband11-personal-terminal)](https://m8ven.ai/mcp/jasonatafricanow/miband11-personal-terminal?s=readme)
[![CI](https://img.shields.io/github/actions/workflow/status/Jasonatafricanow/miband11-personal-terminal/ci.yml?branch=main&style=flat-square&label=CI)](https://github.com/Jasonatafricanow/miband11-personal-terminal/actions/workflows/ci.yml)
[![Tests](https://img.shields.io/badge/tests-201%20passed%20%28miband--sync%2Ftests%2F%29-059669?style=flat-square)](miband-sync/tests/)
[![Device](https://img.shields.io/badge/Mi%20Band%2011-Stock%20FW%204.100.161-334155?style=flat-square)](#验证边界与坦诚限制)
[![License: MIT](https://img.shields.io/badge/license-MIT-059669?style=flat-square)](LICENSE)

<!-- mcp-name: io.github.Jasonatafricanow/miband-mcp -->

**零刷机、100% 可逆，把 200 元级原厂小米手环 11 变成去云端、高度模块化的本地优先个人终端——直连蓝牙（`SPPv2`）、挖掘隐藏高频睡眠与呼吸遥测、零额外耗电生病预警血氧调度、自定义 Lua 交互表盘 + 4 套腕端快应用，以及跑在自家 NAS 上的 3 工具治理型 MCP 服务端。**

![个人中枢晨雾瓷白交互表盘](docs/screenshots/hero-watchface.png)
<sub><em>基于原厂小米手环 11 固件运行的「个人中枢」Lua/LVGL 交互表盘与腕端套件（212×520，由真实 4× 超采样素材 1:1 像素级渲染，数据已脱敏）。</em></sub>

> [!IMPORTANT]
> - **零破坏、100% 可逆**：不刷机、不改固件、不越狱，全部能力建立在小米手环 11 原厂固件（`4.100.161`）的可逆边界之上。重新安装并配对官方「小米运动健康」App 即可恢复出厂状态。
> - **每个模块都可独立运行**：无需任何外部私有 App，外部用户开箱即可用本仓全开源的 **NAS 蓝牙直连（`miband-ble-daemon` + `web-console` + `miband-mcp` + 表盘/快应用）** 跑通无云闭环，或单独复用 `android-bridge/` Kotlin 协议库、睡眠校准器、血氧调度器与运动科学引擎。
> - **伴生手机端（[`HomeHub-Android`](https://github.com/Jasonatafricanow/HomeHub-Android)）**：串联整个个人终端生态的原生 Android 中枢客户端（`v1.5.21`）与统一网关 `nas-gateway` 现已在 [Jasonatafricanow/HomeHub-Android](https://github.com/Jasonatafricanow/HomeHub-Android) 正式开源；其零依赖 Kotlin SPPv2 协议库（`android-bridge/`）亦在本仓同步维护。
> - **离线测试套件与快速校验**：**`201` 项离线 Python 单元与集成测试** 位于 **[`miband-sync/tests/`](miband-sync/tests/)**（`cd miband-sync && pytest -q`），另含 [`android-bridge/`](android-bridge/) Kotlin 黄金向量、[`rpk-shared/kettlebell.test.mjs`](rpk-shared/kettlebell.test.mjs) 协议校验，以及零硬件一键闭环脚本 `python scripts/demo_agent_closed_loop.py`。

---

## 解决哪些真实痛点？

原厂穿戴 App 把原始传感器锁死在云端、`<3 h` 短睡直接零分期、偶发翻身拉出 `18–33 分钟` 假清醒滞回、血氧 `mode=2` 断连粘滞狂掉电，且不向本地 AI Agent 开放安全接口。

| 原厂穿戴方案痛点 | 本项目方案（`v2.5.1`） | 可复现实测结果 |
| :--- | :--- | :--- |
| **厂商云端锁死、8 年跨设备历史割裂** | 蓝牙直连（`SPPv2`）→ NAS 原始 `.bin` 归档 + SQLite（`health_raw.db`），内置 Garmin / Apple Watch / 小米手环 11 三端无损合并器 | 8 年历史无损合拢（`2,108` 天、`1,726` 次睡眠、`475` 次运动，零云依赖） |
| **`<3 h` 短睡无分期，微觉醒与卧床刷手机拉偏睡眠边界** | 零额外耗电拆包 `SleepDetails v6` 隐藏 **1 Hz 2-bit 腕动** + **逐拍 IBI**（`sleep_calibrator.py` v2.1：40 ms 光学滑移 SQI、醒前持续亮屏前裁、晚到证据自动重算、一键 `--revert` 回滚） | 补齐 `<3 h` 空白短睡（`150m → 195m`）、削平假清醒滞回（`113m → 6m`）、深睡虚高由 `40.8% → 19.2%`、卧床刷手机精准裁回（`05:38 → 04:32`） |
| **血氧常开掉电（`mode=2`）或漏掉早期生病信号** | 双档自适应 `SmartSpo2Scheduler`（`smart_spo2.py`）：日常省电档（清醒 `3 h` / 睡眠 `2.5 h`）+ **零耗电 4 信号生病自动升档**（`60 m / 45 m`）+ 低血氧 15 分钟确认复测 | 日常血氧开销 `< 1%/天`；复用夜间 IBI 零额外 LED 耗电反推呼吸率（MAE `~0.8 次/分`） |
| **缺乏面向 AI 健康 Agent 的安全本地接口** | 零依赖 **3 工具 MCP 服务端（`miband-mcp`）**：独立审批令牌准入、物理 `/v1/memory/purge` 回滚与 6 重后置安全护栏 | 1 条命令离线跑通闭环：睡眠拦截 → 记忆驱动腕端提醒 → 冷却防打扰 → 长期记忆回写 |
| **腕端 UI 封闭、户外运动分析薄弱** | 纯 Python WatchFace V2 编译器 + 4 套内置 Vela 快应用 + Kalman-RTS/ZUPT GPS 去噪 + 专业运动科学引擎（`pro_sports.py`） | `< 1,750 B` 通信硬预算门禁；**`201`** 项离线 Python 单测 + Kotlin/ESM 协议测试 |

---

## 1 条命令跑通完整 AI 干预闭环（零硬件、零 API Key）

<p align="center">
  <img src="docs/screenshots/closed-loop-demo.gif" width="840" alt="零硬件一键复现 MCP JSON-RPC 2.0 主动干预闭环：睡眠护栏拦截、EWMA 异常检测、记忆驱动腕端提醒、冷却防打扰与 MR-Mem 召回">
</p>
<p align="center"><sub>由 <code>python scripts/demo_agent_closed_loop.py</code> 实测生成：100% 本地 MCP JSON-RPC 2.0 闭环演示睡眠拦截 → EWMA 异常检测 → 记忆驱动提醒 → 冷却去重 → MR-Mem 溯源召回。</sub></p>

```bash
git clone https://github.com/Jasonatafricanow/miband11-personal-terminal.git
cd miband11-personal-terminal
python scripts/demo_agent_closed_loop.py
```

脚本自动合成 14 天基线 + HRV 骤降高压日、拉起本地 MR-Mem TrueSpan 与 Statebar-MCP 协议桩，通过真实 **MCP JSON-RPC 2.0** 验证：**睡眠护栏拦截 → 清醒久坐结合历史记忆下发腕端提醒 → 冷却去重 → 长期记忆回写与召回**（同时验证 `agentSelfApproveBlocked=True`）。

运行完整离线 Python 单元测试（`201 passed`）：

```bash
cd miband-sync
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pytest -q
```

---

## 模块化架构（每一层均可独立复用）

```mermaid
flowchart LR
    Band["小米手环 11（原厂固件 4.100.161）<br/>自定义 Lua 交互表盘 + 4 套内置快应用"]
    Band <-->|"NAS 蓝牙直连（全开源独立运行）<br/>或 Android SPPv2 桥（android-bridge/）"| NAS["家庭 NAS 单一真相源<br/>web-console (:8788) · ble-daemon · SQLite<br/>睡眠 v2.1 · 自适应血氧 · 办公护航 · 运动栈"]
    NAS -->|"3 个正交工具（JSON-RPC 2.0）"| MCP["miband-mcp<br/>query / memory / intervene"]
    MCP <-->|"租户隔离记忆与物理 /purge 回滚"| Mem["MR-Mem TrueSpan + Statebar-MCP"]
    MCP -->|"6 重后置安全护栏"| Band
```

### 核心可独立复用模块

1. **去云端蓝牙传输层（`miband-sync/` + `android-bridge/`）**：基于 BT Classic SPP Ch5（`SPPv2`，`HKDF-SHA256 + AES-128-CCM/CTR`）复用本地 16 字节 AuthKey 直连手环（无需重置）。Linux/NAS 上直接跑 `miband-ble-daemon` 即可独立闭环；接入 [`HomeHub-Android`](https://github.com/Jasonatafricanow/HomeHub-Android) 时自动进入 **Phone ⇄ NAS 主站租约热备**（手机在线静默让权，断连超 20 分钟自动接管）。
2. **睡眠校准 v2.1 与双临床 PSG 审计（`v6_highfreq.py`, `sleep_calibrator.py`）**：零额外耗电提取 `SleepDetails v6` 隐藏 1 Hz 腕动（`0x00`）与逐拍 IBI（`0x01`），配 40 ms 光学滑移 SQI 清洗、跨文件时钟对齐、醒前持续亮屏前裁、晚到证据幂等重算与一键无损回滚（`--revert`）。严格区分 **305.4 h 双 PSG 硬件信号天花板**（离线 LOSO `GBDT+PV`，证明 1 Hz 腕动与 10 ms IBI 零量化损失）与实际部署的 **零训练生理引擎 v2.1**（避免实验室 8h 权重迁移到自由生活短睡的协变量偏移），详见 [docs/PSG_VALIDATION_REPORT.md](docs/PSG_VALIDATION_REPORT.md)。
3. **双档自适应血氧与零耗电生病预警（`smart_spo2.py`, `daemon.py`）**：常规保持省电档（`3 h / 2.5 h`，`< 1%/天`），每 15 分钟零额外耗电联合监测 4 项生理信号（夜间心率、HRV `LnRMSSD`、v6 呼吸率、Brage 静息心率残差），命中 `≥ 2` 项或低血氧确认时自动升档至警戒/生病档（`60 m / 45 m`），重入安全 POSIX `flock` 原子防覆盖。
4. **3 工具治理型 MCP 与主动干预引擎（`mcp_server.py`, `memory_governance.py`, `intervention_agent.py`）**：刻意收束为 `miband.query` / `miband.memory` / `miband.intervene` + `health://guide/interpretation` 原生资源防注意力污染；主人独立令牌准入（`DRAFT → APPROVED → COMMITTED`）+ fail-closed `/v1/memory/purge` 物理回滚 + 6 重不可绕过安全护栏（睡眠、开会、离家驾车、冷却、日预算、非诊断）。
5. **8 年三端无损主库、专业运动科学栈与腕端套件**：无损合拢 Garmin `.FIT`/25 Hz IMU、Apple Health、Google Timeline 与小米手环 11（`vault_merger.py`, `pro_sports.py`, `xiaomi_sports.py`），内置 GAP/NGP、`Pa:Hr` 解耦、VDOT、CS、Coggan PMC、84 天零初始化 ACWR、Kalman-RTS/ZUPT 去噪、Pure-Python WatchFace V2 编译器、4 套晨雾瓷白快应用与只读家庭隔离看板（`/family`）。

---

## 腕端交互界面（212×520 跑道屏）

| 表盘内置「个人健康」中枢（喝水 ×8、5 秒撤销、饮食与小睡） | 晨雾瓷白 Vela 快应用套件（全浅色 · 150 ms 静默回退） |
| :---: | :---: |
| ![个人健康交互中枢](docs/screenshots/health-hub.png) | ![晨雾瓷白快应用套件](docs/screenshots/quickapps-companion.png) |

---

## 验证边界与坦诚限制

| 维度 | 已验证事实 | 明确边界与局限 |
| :--- | :--- | :--- |
| **自动化测试** | **`201 passed`**（`miband-sync/tests/`）+ Kotlin `android-bridge/` 黄金向量 + `rpk-shared/` ESM 校验 | 作者自维护 CI 与多轮内部隔离上下文自审，**非外部第三方机构审计** |
| **临床 PSG 基准** | 公开可复现脚本覆盖 **49 例临床 PSG / 305.4 h**（[Walch](scripts/eval_walch_psg.py) + [SLPDB](scripts/eval_slpdb_psg.py)） | 公开库缺少“腕动 + 逐拍 IBI”同源通道；零训练 `sleep_calibrator.py` 不替代临床 PSG |
| **硬件覆盖** | 小米手环 11（`4.100.161`）+ Linux NAS + Android 15 每日实机运行 | 针对 `4.100.161` 与单用户纵向标定；原厂后续 OTA 可能变更未公开二进制布局 |
| **物理上限** | 无内置 GNSS/陀螺仪（按需手机 GPS 或规划 10 Hz 外设 Pod）；双端关窗 + 重连强关治理血氧 `mode=2` 粘滞；`< 1,750 B` 载荷门禁 | `v2.5.1` 手机主站 48–72 h 无 OTA 净续航基线排期验收中；手机伴生客户端已独立开源于 [`HomeHub-Android`](https://github.com/Jasonatafricanow/HomeHub-Android) |

---

## 目录索引与硬核工程报告

- `miband-sync/` — Python 后端（SPPv2 守护进程与自动接力、睡眠 v2.1、`smart_spo2.py` 自适应血氧、3 工具 `miband-mcp` 与记忆治理、8 年三端合并、`pro_sports.py`、WatchFace V2 编译器、NAS Web 看板 `:8788`、`201` 项 pytest 单测）
- `android-bridge/` — 零依赖纯 Kotlin SPPv2 协议库（可直接嵌入任意 Android 客户端）
- `band-{health,workbench,focus,football}-rpk/` & `rpk-shared/` — 4 套内置 Vela 快应用与公共通信库
- `scripts/` — `demo_agent_closed_loop.py` · `eval_walch_psg.py` · `eval_slpdb_psg.py` · `render_showcase.py`
- **深入工程文档（`docs/`）**：
  - [docs/PSG_VALIDATION_REPORT.md](docs/PSG_VALIDATION_REPORT.md) — 双临床 PSG 离线交叉验证报告（Walch N=31 + SLPDB N=18 / 305.4 h）
  - [docs/AI_AGENT_CLOSED_LOOP.md](docs/AI_AGENT_CLOSED_LOOP.md) — `miband-mcp` 3 工具契约、MR-Mem 准入/物理回滚与 6 重安全护栏
  - [docs/BATTERY_OPTIMIZATION_REPORT.md](docs/BATTERY_OPTIMIZATION_REPORT.md) — 多轮续航审计、血氧 `mode=2` 粘滞排障与双档自适应调度
  - [docs/PRO_SPORTS_ALGORITHMS.md](docs/PRO_SPORTS_ALGORITHMS.md) & [docs/PRO_SPORTS_TELEMETRY_ROADMAP.md](docs/PRO_SPORTS_TELEMETRY_ROADMAP.md) — 全场景专业运动算法与路线图
  - [docs/LONGITUDINAL_PHYSIOLOGY_CASE_STUDY.md](docs/LONGITUDINAL_PHYSIOLOGY_CASE_STUDY.md) & [docs/REAL_WORLD_MERGE_AND_CALIBRATION_CASES.md](docs/REAL_WORLD_MERGE_AND_CALIBRATION_CASES.md) — 8 年跨三代设备纵向复盘与脱敏实测案例
  - [docs/ANDROID_BRIDGE_SPEC.md](docs/ANDROID_BRIDGE_SPEC.md) & [docs/FOOTBALL_POD_HARDWARE_SPEC.md](docs/FOOTBALL_POD_HARDWARE_SPEC.md) — 手机桥/Health Connect v2 规范与 Phase 3 外设 Pod 规格书
  - [DEV_LOG.md](DEV_LOG.md) — 从零接管到 `v2.5.1` 全 23 阶段完整开发日志与踩坑复盘

---

## 安全、致谢与协议

- **AuthKey 恢复**：在官方 App 中解绑或重置不会变砖，只会重新生成 16 字节 AuthKey。
- **隐私脱敏**：本仓全部 MAC、局域网 IP、设备 ID 与示例体征均为脱敏占位数据，真实凭证严格留在本地 `.env` 与受限密钥文件中。
- **致谢**：蓝牙分帧与 Protobuf 字段定义受益于 [Gadgetbridge](https://codeberg.org/Freeyourgadget/Gadgetbridge) 与社区 WatchFace V2 研究。
- 本项目基于 [MIT License](LICENSE) 开源。
