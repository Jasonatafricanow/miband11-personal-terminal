# Mi Band 11 Personal Terminal（小米手环 11 去云端个人终端）

[![License: MIT](https://img.shields.io/badge/License-MIT-059669.svg)](LICENSE)
[![Version](https://img.shields.io/badge/version-v1.6.0%20(sealed)-0284c7.svg)](DEV_LOG.md)
[![Device](https://img.shields.io/badge/device-Mi%20Band%2011%20(4.100.161)-334155.svg)](#验证矩阵单测覆盖-vs-实机验证边界)
[![Tests](https://img.shields.io/badge/pytest-56%20passed-059669.svg)](#验证矩阵单测覆盖-vs-实机验证边界)

> 彻底摆脱官方「小米运动健康（Mi Fitness）」强制账号绑定与云端依赖，把 **Xiaomi Smart Band 11（`miwear.watch.q66cn` / 固件 `4.100.161`）** 改造成直连家庭 NAS 与个人电脑的 **去云端健康、任务与专注护航腕上终端**。
>
> **状态说明（`v1.6.0` 阶段性封版）**：核心通信、健康采集、生物日饮食、智能静息血氧、办公护航与 4 套晨雾瓷白快应用均已全链路真机实测闭环并完成功能冻结，当前进入纯日常佩戴与长期续航观察阶段。

---

## 界面展示（212×520 跑道屏高保真预览）

### 1. 「个人中枢 v4.15」晨雾瓷白交互表盘（顶部实时电量弧 + 心/氧/步 3 项胶囊 + 4× 超采样底图）

![个人中枢晨雾瓷白交互表盘](docs/screenshots/hero-watchface.png)

### 2. 表盘内置「个人健康」交互中枢（含喝水 ×8、5 秒撤销、饮食运动量明细与轻量压力）

![表盘内置个人健康交互中枢](docs/screenshots/health-hub.png)

### 3. 晨雾瓷白 Vela 快应用套件（全浅色无 Dark Mode · 150ms 静默退回 · 3 轴步态拉伸与每日壶铃）

![晨雾瓷白 Vela 快应用套件](docs/screenshots/quickapps-companion.png)

> 注：以上展示图由 [scripts/render_showcase.py](scripts/render_showcase.py) 直接基于表盘真实 4× 超采样底图（`wf_assets/bg_*.png`）与精确 LVGL 坐标 1:1 像素级渲染生成（已采用脱敏示例数据）。

---

## 核心特性（v1.6.0 封版）

- **零小米云端、纯本地加密直连**：
  - 使用本地提取的 32 位 AuthKey，通过 **BT Classic SPP RFCOMM Channel 5** 完成 `SPPv2 (0xA5A5 + CRC-16)` 与 `HKDF-SHA256 + AES-128-CCM/CTR` 加密握手，NAS 常驻守护进程 `<0.7s` 无感重连。
- **高粒度二进制解析与 4 态识别**：
  - 完整逆向小米手环 11 **`SleepDetails v6`**（3 字节位图头 + 24B 扩展头 + `fb fa fc ff` 流式包过滤）、`DailySummary v5` 以及 **`DailyDetails v4` 隐藏字段**（`raw_kind = g2 >> 5`、`raw_intensity = g6 >> 10` + HRV 压力），区分 `SLEEP` / `OFF_WRIST` / `AWAKE_SEDENTARY` / `ACTIVE` 四态（零步数办公久坐绝不误判为睡眠）。
  - 原始 `.bin` 归档 + SQLite 落库 + 幂等推送下游健康 Webhook（默认 `ack_on_device=False` 绝不误清手环队列）。
- **免手机直推 OTA 通道 + 纯 Python WatchFace V2 编译器**：
  - 纯 Python 实现 `XiaomiDataUploadService`（`type=22` + `CHANNEL_DATA=2` 12KB 分片与 CRC-32）与 WatchFace V2（`0x5AA53412`）编译器，一行命令把 Lua + LVGL 表盘与 4 套自研 `.rpk` 直接刷入手环 11。
  - **「个人中枢 v4.15」表盘**：顶部弧光升级为 **0–100% 实时电量进度弧**（`1°=1%` 按精确三角函数弧长裁切，满电翠青 / 中电琥珀 / 低电玫红），腾出首页瓷白胶囊清爽同显 **心率 · 血氧 · 步数**（`心64 · 氧98 · 4820步`，含全量 `dataman` 生理区间校验自动过滤 `0x7FFFFF` 无数据哨兵），底弧展示轻量三档 HRV 压力；内置睡眠生物日跨午夜饮食与全天候距上次进食计时、补剂 5 秒撤销、常驻「喝水 ×8」及 WorkBench 腕上拍板 / 设 NOW 置顶；搭配 `<1.8KB` RPK 硬预算压缩器，杜绝手环 11 `@system.interconnect` 2 KB 静默丢包。
- **跨设备「办公护航 + 专注起身」闭环（`band-focus-rpk v0.2.7`）**：
  - **Windows PC 在线心跳 + `DeskCoach`**：融合手环 4 态、键鼠活跃度、WorkBench `NOW` 心流保护与喝水余量；久坐达标（或高压 ≥75 且久坐 ≥35 分钟）时推送原生 MiWear 亮屏通知（无「在手机上打开」废按钮）并自动拉起「专注起身」。
  - **息屏安全番茄钟 + 真机标定 3 轴 20Hz 步态拉伸与壶铃**：NAS 兜底计时可放心息屏，结束后综合心率平稳度、防犯困、手腕微动、HRV 压力与电脑活跃度给出相对专注评分；2 分钟拉伸支持换节双脉冲震动（`mode: long + short`）、经手环 11 双轮真机标定的 3 轴 20Hz 非响应式牛顿物理判别器（动态重力基线 `g0 ≈ 9.27` + 向心均值门控隔离「绕臂」与「走路」+ 兼容端杯走路的 320–950ms 步频节律核验），并内置 2 分钟每日壶铃峰谷自动计次（12/16/20/24kg）。
- **隐身全天 HRV 压力感知、智能静息血氧开窗与 5× 深度续航优化**：
  - 通过 `DisplayItems (type=2, subtype=29/30)` 将手环原生应用折叠入「更多」（保留小组件能力），同时经 `Health.stress (type=8, subtype=15)` 在后台开启全天 HRV 压力监测，以无独立栏目的轻量色阶融入表盘与番茄钟。
  - **上下文联动「智能静息血氧开窗」（`SmartSpo2Scheduler`）**：实测小米手环 11 固件 `4.100.161` 忽略自定义 `interval` 且不支持 `mode=1`，仅提供 `mode=0(关) / mode=2(静息自动测)`（开启后 ~90–130 秒静息出数）。NAS 守护进程融合手环 4 态与 PC 在线空闲度，仅在**清醒静坐 ≥10 分钟且电脑短暂空闲（默认每 90 分钟）或睡眠中（每 180 分钟）**时下发 `SET_SPO2(2)` 临时开窗 4 分钟，随后自动关闭 `SET_SPO2(0)` 并持久化断连自愈围栏，彻底避免全天红光续航焦虑。
  - 经两轮深度省电优化（`FETCH_TODAY/PAST` 老 `DailyDetails` 增量跳过、持久化 `sweep/healthSync` 时钟防重连唤醒风暴、`@system.storage` 游标防重放、`150ms` `autoClose`、表盘 25s 脏检查、睡眠静默门控与 `VOLATILE_SLEEP_KEYS` 抗压力抖动），日常无 OTA 佩戴实测耗电由 `1.04%/h` 降至 **`~0.12%/h`**（8.3h 仅掉 1%）。

---

## 系统架构

```text
┌─────────────────────────────────────────────────────────────────────────┐
│                    Xiaomi Smart Band 11 (固件 4.100.161)                 │
│                                                                         │
│  ┌──────────────────────────┐     读写 /data/quickapp/files/com.jason.* │
│  │ 表盘「个人中枢 v4.15」      │◄───────────────────────────────────────┐ │
│  │ Lua + LVGL + 4x瓷白PNG   │  wf_data.txt / wf_pending_*.txt        │ │
│  │ 25s 脏检查 + 轻压力弧顶   │  wf_*_local.txt (单定时器5s防误触)     │ │
│  └──────────────────────────┘                                        │ │
│                                  ┌───────────────────────────────┐   │ │
│  • 原生应用折叠入「更多」保小组件  │ 个人健康 v0.5.10 / WB v0.1.10 │◄──┤ │
│  • 后台全天 HRV 压力采集 (隐身)   │ 专注起身 v0.2.8 (番茄/3轴步态/壶铃)│◄──┘ │
│  • MiWear 原生亮屏通知直推        │ 足球状态 v0.2.1 (50Hz IMU)     │     │
│                                  └──────────────▲────────────────┘     │
└─────────────────────────────────────────────────┼──────────────────────┘
                                                  │ BT Classic SPP RFCOMM Ch5
                                                  │ SPPv2 (0xA5A5 + CRC16)
                                                  │ HKDF + AES-128-CCM/CTR
┌─────────────────────────────────────────────────▼──────────────────────┐
│                   家庭 NAS 守护进程 (miband-ble-daemon)                  │
│                                                                         │
│  • 增量静默拉取健康/睡眠/活动包 (每900s, skip_existing_past=True, ~1.85s) │
│    └─► raw_bin/*.bin (SleepDetails v6 / DailySummary v5 / Details v4)  │
│        └─► health_raw.db ──► 4态分类 + 压力分级 + 幂等健康 Webhook       │
│  • 变化检测自动推送 (每120s, 睡眠静默门控 + 150ms autoClose 退回表盘)    │
│  • DeskCoach 引擎 ◄── Windows PC 60s 在线心跳 (:8788/api/pc-presence)   │
│  • 实时处理 4 套快应用命令与免手机 OTA 安装 (.rpk / .face)               │
└─────────────────────────────────────────────────────────────────────────┘
```

---

## 仓库目录结构

```text
miband11-personal-terminal/
├── miband-sync/                  # Python 后端：MiWear SPPv2 协议栈、v6/v4 解析、DeskCoach、表盘编译器、守护进程
│   ├── miband_sync/
│   │   ├── xiaomi_proto.py       # 零依赖 Protobuf2 编解码（Auth/System/Health/Notification/WatchFace/RPK/DataUpload）
│   │   ├── xiaomi_v2.py          # BT Classic SPP RFCOMM Ch5 主链路 + 增量拉取/NACK重传/原生通知/应用显隐/压力配置
│   │   ├── xiaomi_health.py      # SleepDetails v1..v6 / DailySummary v5 / DailyDetails v4 (g2/g6 微动与压力解码)
│   │   ├── raw_store.py          # SQLite 原始库、4 态活动分类器、睡眠静默门控、近 8h HRV 压力分级
│   │   ├── aggregator.py         # 睡眠多源重叠去重、主睡眠/午睡分类、防稀释 deepSleepPct 与幂等 Webhook 事件
│   │   ├── daemon.py             # 变化驱动自动推送状态机（VOLATILE 防抖、睡眠门控、6s autoClose 围栏、跨应用脏标记）
│   │   ├── desk_coach.py         # 多端久坐心流保护、高压提前放松提醒、NAS 息屏番茄钟与多模态相对专注评分
│   │   ├── watchface_builder.py  # 纯 Python WatchFace V2 (0x5AA53412) 编译器 + 个人中枢 v4.15 Lua 源码
│   │   ├── band_bridge.py        # 饮食热量/等价运动量/上次进食、三层自适应睡眠周期、喝水 ×8、压力轻提示桥接
│   │   ├── workbench_bridge.py   # WorkBench 只读 SQLite 聚合 + 手腕精简拍板提炼引擎
│   │   ├── football_store.py     # 足球状态 SQLite 存储、GPX 5 维解析、GCJ-02 纠偏与球场平行校准
│   │   ├── football_bridge.py    # 足球状态快应用摘要与 NAS 看板统一数据桥接
│   │   ├── football_web.py       # 零依赖晨雾瓷白浅色局域网看板（:8788，含足球校准与 /api/pc-presence 心跳入口）
│   │   ├── cli.py                # 统一 CLI（ble-daemon / football-web / install-rpk / build-watchface / import-db）
│   │   └── wf_assets/            # 4× 超采样晨雾瓷白表盘 PNG 底图与预览图
│   ├── tools/                    # Windows PC 轻量 60s 活跃心跳脚本与计划任务安装脚本
│   ├── deploy/                   # 宿主机 systemd 用户服务与启动脚本模板（ble-daemon / football-web 运行边界）
│   ├── compose.yaml              # Docker 编排（仅跑 HTTP serve + SMB inbox 兜底导入）
│   ├── scripts/render_wf_assets.py
│   └── tests/                    # 56 个单元测试（协议/v6&v4解码/4态分类/压力分级与防抖/智能血氧开窗/生物日饮食与2KB压缩/DeskCoach/专注评分/Lua门禁）
├── band-health-rpk/              # Vela 快应用「个人健康 v0.5.10」（全瓷白浅色 / 饮食明细与距上次进食 / 喝水 ×8 / 150ms 自动回退）
├── band-workbench-rpk/           # Vela 快应用「WorkBench v0.1.10」（游标防重放 / 待我拍板 / NOW / 150ms 自动回退）
├── band-focus-rpk/               # Vela 快应用「专注起身 v0.2.8」（全瓷白浅色 / 压力感知番茄钟 / 真机标定3轴20Hz步态核验拉伸 & 壶铃）
├── band-football-rpk/            # Vela 快应用「足球状态 v0.2.1」（全瓷白浅色 / 50Hz IMU 15m 折返波形 / 赛后复盘）
├── scripts/render_showcase.py    # 1:1 像素级手环 11 展示图渲染脚本（v1.6.0 全瓷白 12 屏）
├── docs/
│   ├── screenshots/              # README 高保真展示图（hero-watchface / health-hub / quickapps-companion）
│   └── BATTERY_OPTIMIZATION_REPORT.md  # 12.5h 实机续航审计与两轮省电优化报告（1.04%/h → ~0.12%/h）
├── DEV_LOG.md                    # 从零接管到 v1.6.0 封版的全周期开发日志与 37 个实机踩坑/硬件卡点复盘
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

### 3. 部署边界与启动（Host `systemd` vs Docker `serve`）

本仓库明确拆分运行形态，避免给容器过度授蓝牙特权：

| 组件 | 运行形态 | 模板文件 | 职责边界 |
| :--- | :--- | :--- | :--- |
| **`ble-daemon`** | NAS 宿主机 `systemd --user` | [deploy/miband-ble-daemon.service.example](miband-sync/deploy/miband-ble-daemon.service.example) + [deploy/run-daemon.sh.example](miband-sync/deploy/run-daemon.sh.example) | 直连宿主机 `AF_BLUETOOTH` **BT Classic SPP RFCOMM Ch5**，执行 900s 增量健康拉取、120s 变化驱动 `150ms` 静默同步、`DeskCoach` 原生亮屏提醒、息屏番茄钟与 RPK 命令桥接 |
| **`football-web`** | NAS 宿主机 `systemd --user` | [deploy/miband-football-web.service.example](miband-sync/deploy/miband-football-web.service.example) | 局域网晨雾瓷白浅色看板（`:8788`），提供足球 50Hz IMU/GPX 卫星校准与分享卡，并承接 PC 在线心跳 `POST /api/pc-presence` |
| **`pc-presence`** | Windows 本机计划任务 | [tools/install_pc_heartbeat.ps1](miband-sync/tools/install_pc_heartbeat.ps1) + [tools/pc_presence_heartbeat.py](miband-sync/tools/pc_presence_heartbeat.py) | 静默 `pythonw` 每 60s 上报键鼠空闲秒数、锁屏状态与前台窗口进程名，驱动心流保护与专注评分 |
| **`serve`** | Docker 容器 | [miband-sync/compose.yaml](miband-sync/compose.yaml) | 默认仅绑定 `127.0.0.1:8778`（非 loopback 且未配 `MIBAND_INGEST_TOKEN` 时强制 fail-closed 返回 401），提供 HTTP 查询/导入与 SMB/飞牛同步 `inbox/` 兜底入库 |

```bash
# 1. 确保 AuthKey 文件仅本人可读（启动时若权限宽于 0600 会记录安全告警）
chmod 600 /opt/personal-apps/data/miband/authkey.txt

# 2. 持续后台省电采集 + 变化检测自动推送 + DeskCoach 办公护航
miband-sync ble-daemon --health-interval 1200 --queue-sweep-interval 5400 --auto-push-interval 180 --auto-push-cooldown 300

# 3. 编译并直接通过蓝牙 SPP OTA 安装「个人中枢 v4.15」表盘到小米手环 11
miband-sync build-watchface --id 167299128 --name "个人中枢 v4.15" --install --activate

# 4. 直接通过蓝牙 SPP OTA 安装自定义 Vela 快应用 (.rpk)
miband-sync install-rpk path/to/com.jason.focus.debug.0.2.8.rpk
```

### 4. 编译 Vela 快应用（`.rpk`）

```bash
cd band-health-rpk
npm install
npm run build
```

---

## 验证矩阵（单测覆盖 vs 实机验证边界）

> 本项目仅针对 **Xiaomi Smart Band 11 (`miwear.watch.q66cn`, 固件 `4.100.161`)** 做过实机校准，并非通用穿戴协议框架。

| 验证层级 | 证据来源 | 覆盖内容 |
| :--- | :--- | :--- |
| **自动化单测（49 passed）** | `miband-sync/tests/`（`pytest -q`） | SPPv2 帧拼包/断帧/CRC 重同步、序号回绕、OTA NACK 3 次重传、HKDF/AES-CTR、SleepDetails v4/v6（含伪魔数/损坏过滤与幂等重解析）、无分期午睡防稀释 `deepSleepPct` 与多源去重、`DailyDetails v4` `g2/g6` 4 态分类、近 8h HRV 压力三档分级与 `VOLATILE_SLEEP_KEYS` 抗抖动、MiWear 原生通知编码、`DeskCoach` 心流保护与高压提前提醒、多模态相对专注评分、跨应用喝水脏标记、Lua 顶层 `local < 190` 门禁、三层自适应睡眠周期与喝水 ×8、HTTP fail-closed 鉴权、WatchFace V2 编译、足球 GPX/GCJ-02/平行校准 |
| **实机硬件验证与已知卡点** | 物理小米手环 11 (`4.100.161`) + 家庭 NAS + Windows PC | BT Classic SPP Ch5 加密常连、1.85s 增量同步与 `~0.22%/h` 实测续航（9h 仅掉电 2%）、免手机 OTA 刷入 4 套瓷白 `.rpk` 与 `.face`、双轮 16 秒实机传感器标定（实测 Vela 仅开放 3 轴加速度计 20Hz、静态基线 `~9.27 m/s²`、陀螺仪 `0` 样本、计步报 `code=203`）、原生通知亮屏并直达 `com.jason.focus`、原生图标精简至 6 个且后台开启全天压力；**已实机确认的硬件/生态卡点**：① 小米手环 11 标准版 (`M2616B1`) 无独立 GNSS 芯片；② Gadgetbridge 暂不支持小米 V2 私有 Connected GPS 坐标回推；③ Vela 第三方 `.rpk` 无系统级 90 分钟熄屏运动保活权限，且未开放陀螺仪回调与实时计步传感器；④ `TYPE_SPORTS = 1` 系统运动二进制解析器待补齐（详见 [DEV_LOG.md](DEV_LOG.md)） |

---

## 完整开发日志与续航优化报告

想了解从 **BLE 鉴权失败切换 BT Classic SPP**、**逆向 `SleepDetails v6` / `DailyDetails v4`**、**将日常耗电从 `1.04%/h` 压到 `~0.12%/h`**，到 **两轮 16 秒真机 3 轴 20Hz 步态标定与隐身全天 HRV 压力感知** 的全部细节，请阅读：

- **[DEV_LOG.md](DEV_LOG.md)** — 从零接管至 `v1.5.5` 全 15 阶段迭代、双轮真机传感器标定与 32 个硬核踩坑全景复盘
- **[docs/BATTERY_OPTIMIZATION_REPORT.md](docs/BATTERY_OPTIMIZATION_REPORT.md)** — 12.5h 实机电量时间线、事件账单、两轮省电优化明细与净周期验收计划

---

## 安全与使用须知

1. **AuthKey 凭证变更与恢复说明**：在手环端执行「恢复出厂设置」或重装官方「小米运动健康」执行「解除绑定」**并不会永久锁死设备**，实际影响只是令当前本地保存的 32 位 AuthKey 失效、NAS 暂时断连。技术上完全可恢复——只需再次用官方 App 重新配对并走一遍新 AuthKey 提取流程、更新本地 `authkey.txt`（恢复出厂时再重推一遍自定义 `.rpk` 与 `.face`）即可重新运行；日常尽量避开这两项操作，主要是为了省去反复接触官方 App 和重复提取凭证的流程麻烦。
2. **协议致谢**：蓝牙加密握手、Protobuf 字段号与活动数据分片机制参考了开源项目 [Gadgetbridge](https://codeberg.org/Freeyourgadget/Gadgetbridge) 及社区 WatchFace V2 格式研究，本项目所有代码均为纯 Python / Vela JS 独立实现，仅用于个人设备数据自主管理与学习研究。

---

## License

本项目采用 **[MIT License](LICENSE)** 开源发布。版权所有 © 2026 Jasonatafricanow — 自由使用、修改与分发，保留版权与许可声明即可，软件按「现状（AS IS）」提供，不附带任何明示或暗示担保。
