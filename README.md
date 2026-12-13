# Mi Band 11 Personal Terminal（小米手环 11 去云端个人终端）

> 彻底摆脱官方「小米运动健康（Mi Fitness）」强制账号绑定与云端依赖，把 **Xiaomi Smart Band 11（`miwear.watch.q66cn` / 固件 `4.100.161`）** 改造成直连家庭 NAS 的 **去云端个人健康与任务中枢终端**。

---

## 界面展示（212×520 跑道屏高保真预览）

### 1. 「个人中枢 v4.2」晨雾瓷白交互表盘（Lua + LVGL + 4× 超采样底图）

![个人中枢 v4.2 晨雾瓷白交互表盘](docs/screenshots/hero-watchface.png)

### 2. 表盘内置「个人健康」三页签交互中枢

![表盘内置个人健康三页签交互中枢](docs/screenshots/health-hub.png)

### 3. 双定制 Vela 快应用（支持变化触发 0.45s 自动同步并退回表盘）

![双定制 Vela 快应用](docs/screenshots/quickapps-companion.png)

> 注：以上展示图由 [scripts/render_showcase.py](scripts/render_showcase.py) 直接基于表盘真实 4× 超采样底图（`wf_assets/bg_*.png`）与精确 LVGL 坐标 1:1 像素级渲染生成（已采用脱敏示例数据）。

---

## 核心特性

- **零小米云端、纯本地加密直连**：
  - 使用本地提取的 32 位 AuthKey，通过 **BT Classic SPP RFCOMM Channel 5** 完成 `SPPv2 (0xA5A5 + CRC-16)` 与 `HKDF-SHA256 + AES-128-CCM/CTR` 加密握手，NAS 常驻守护进程 `<0.7s` 无感重连。
- **小米手环 11 `SleepDetails v6` 原生二进制解析**：
  - 完整逆向并实现手环 11 的 **`SleepDetails v6`**（3 字节位图头 + 24B 扩展头 + `fb fa fc ff` 流式包过滤）与 `DailySummary v5` / `DailyDetails v4` 解析，静默采集夜间睡眠、午睡、25 段睡眠分期、静息心率、血氧与逐分钟活动数据，先原始 `.bin` 归档 + SQLite 落库，再幂等推送下游 Webhook（默认 `ack_on_device=False` 绝不误清手环队列）。
- **免手机直推 OTA 通道**：
  - 纯 Python 实现 `XiaomiDataUploadService`（`type=22` + `CHANNEL_DATA=2` 12KB 分片与 CRC-32），NAS 直接将自研 `.rpk` 快应用和 `.face` 表盘刷入小米手环 11，完全脱离手机和官方 App。
- **纯 Python WatchFace V2（`0x5AA53412`）编译器**：
  - 无需官方 IDE，一行命令将 Lua + LVGL 脚本、4× 超采样瓷白 PNG 底图与实时健康/任务种子打包成手环 11 可运行表盘；支持无空格中文视觉宽度换行 `wrap_utf8`、上下圆弧满屏利用、表盘内直接补剂打卡 / WorkBench 腕上拍板 / 设 NOW 置顶。
- **变化驱动自动同步（0.45s 静默回退表盘）**：
  - NAS 守护进程每 60s 对健康与任务数据做内容哈希比对（持久化 + 3 分钟冷却），仅在数据真正变化时发 `RPK_LAUNCH` 唤醒快应用并下发 `autoClose: true`，快应用写完 `wf_data.txt` 并冲刷表盘离线操作队列后 `450ms` 自动 `app.terminate()` 退回表盘；手动打开快应用绝不自动关闭。

---

## 系统架构

```text
┌─────────────────────────────────────────────────────────────────────────┐
│                    Xiaomi Smart Band 11 (固件 4.100.161)                 │
│                                                                         │
│  ┌──────────────────────────┐     读写 /data/quickapp/files/com.jason.* │
│  │ 表盘「个人中枢 v4.2」       │◄───────────────────────────────────────┐ │
│  │ Lua + LVGL + 4x瓷白PNG   │  wf_data.txt / wf_pending_*.txt        │ │
│  │ (dataman 实时心率/步数/电) │  wf_*_local.txt (每4秒自动刷新)         │ │
│  └──────────────────────────┘                                        │ │
│                                  ┌───────────────────────────────┐   │ │
│                                  │ 快应用「个人健康 v0.3.4」        │◄──┤ │
│                                  │ 快应用「WorkBench v0.1.7」     │◄──┘ │
│                                  │ (@system.interconnect +       │     │
│                                  │  收到 autoClose 0.45s 自动退回)│     │
│                                  └──────────────▲────────────────┘     │
└─────────────────────────────────────────────────┼──────────────────────┘
                                                  │ BT Classic SPP RFCOMM Ch5
                                                  │ SPPv2 (0xA5A5 + CRC16)
                                                  │ HKDF + AES-128-CCM/CTR
┌─────────────────────────────────────────────────▼──────────────────────┐
│                   家庭 NAS 守护进程 (miband-ble-daemon)                  │
│                                                                         │
│  • 静默拉取健康/睡眠原始包 (每300s, ack_on_device=False)                 │
│    └─► raw_bin/*.bin (SleepDetails v6 / DailySummary v5 / Details v4)  │
│        └─► health_raw.db ──► 幂等推送健康数据 Webhook                    │
│  • 变化检测自动推送 (每60s 哈希比对 + 3min 冷却 + autoClose 静默回退)     │
│  • 实时处理快应用命令 (log_dose / get_summary / wb_today / wb_action /   │
│    wb_decision) 与免手机 OTA 安装 (.rpk / .face)                        │
└─────────────────────────────────────────────────────────────────────────┘
```

---

## 仓库目录结构

```text
miband11-personal-terminal/
├── miband-sync/                  # Python 后端：MiWear SPPv2 协议栈、v6 睡眠解析、OTA、表盘编译器、守护进程
│   ├── miband_sync/
│   │   ├── xiaomi_proto.py       # 零依赖 Protobuf2 编解码（Auth/System/Health/WatchFace/RPK/DataUpload）
│   │   ├── xiaomi_v2.py          # BT Classic SPP RFCOMM Ch5 主链路 + SPPv2 帧编解码/NACK重传 + OTA 安装器
│   │   ├── xiaomi_health.py      # SleepDetails v1..v6 (含 Band 11 v6 魔数/异常包防护) / DailySummary v5 / Details v4
│   │   ├── aggregator.py         # 睡眠多源重叠去重、主睡眠/午睡分类、防稀释 deepSleepPct 与幂等 Webhook 事件
│   │   ├── daemon.py             # 变化驱动自动推送状态机（6s autoClose 围栏、交互命令取消、原子持久化）
│   │   ├── watchface_builder.py  # 纯 Python WatchFace V2 (0x5AA53412) 编译器 + 个人中枢 v4.2 Lua 源码
│   │   ├── band_bridge.py        # 个人健康 4 模块精简聚合 + 补剂去重 + 打卡 Webhook 转发
│   │   ├── workbench_bridge.py   # WorkBench 只读 SQLite 聚合 + 手腕精简拍板提炼引擎
│   │   ├── football_store.py     # 足球状态 SQLite 存储、GPX 运动能力 5 维解析、GCJ-02 纠偏与球场平行校准
│   │   ├── football_bridge.py    # 足球状态快应用摘要与 NAS 看板统一数据桥接
│   │   ├── football_web.py       # 零依赖晨雾瓷白浅色局域网足球看板（:8788，含卫星图校准与 1080×1440 分享卡）
│   │   ├── cli.py                # 统一 CLI（ble-daemon / football-web / install-rpk / build-watchface / import-db）
│   │   └── wf_assets/            # 4× 超采样晨雾瓷白表盘 PNG 底图与预览图
│   ├── deploy/                   # 宿主机 systemd 用户服务与启动脚本模板（ble-daemon / football-web 运行边界）
│   ├── compose.yaml              # Docker 编排（仅跑 HTTP serve + SMB inbox 兜底导入）
│   ├── scripts/render_wf_assets.py
│   └── tests/                    # 35 个单元测试（协议/帧同步/NACK重试/睡眠语义/守护进程状态机/足球GPX与校准/安全边界）
├── band-health-rpk/              # Vela 快应用「个人健康 v0.3.4」（饮食 / 菜谱 / 补剂 / 睡眠）
├── band-workbench-rpk/           # Vela 快应用「WorkBench v0.1.7」（待我拍板 / NOW / 高优待办）
├── band-football-rpk/            # Vela 快应用「足球状态 v0.2.0」（晨雾瓷白浅色 / 50Hz IMU 15m 折返波形 / 赛后复盘）
├── scripts/render_showcase.py    # 1:1 像素级手环 11 展示图渲染脚本
├── docs/screenshots/             # README 高保真展示图
└── DEV_LOG.md                    # 从零接管到 v1.2.0 的完整开发日志与 20 个实机踩坑/硬件卡点复盘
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

本仓库明确拆分两种运行形态，避免给容器过度授蓝牙特权：

| 组件 | 运行形态 | 模板文件 | 职责边界 |
| :--- | :--- | :--- | :--- |
| **`ble-daemon`** | NAS 宿主机 `systemd --user` | [deploy/miband-ble-daemon.service.example](miband-sync/deploy/miband-ble-daemon.service.example) + [deploy/run-daemon.sh.example](miband-sync/deploy/run-daemon.sh.example) | 直连宿主机 `AF_BLUETOOTH` **BT Classic SPP RFCOMM Ch5**（无 BLE→SPP 隐式回退；`LinuxLeAttTransport` 仅保留作只读探测），执行睡眠拉取、变化驱动 0.45s 静默同步与 RPK 命令桥接 |
| **`serve`** | Docker 容器 | [miband-sync/compose.yaml](miband-sync/compose.yaml) | 默认仅绑定 `127.0.0.1:8778`（非 loopback 且未配 `MIBAND_INGEST_TOKEN` 时强制 fail-closed 返回 401），提供 HTTP 查询/导入与 SMB/飞牛同步 `inbox/` 兜底入库 |
| **`football-web`** | NAS 宿主机 `systemd --user` | [deploy/miband-football-web.service.example](miband-sync/deploy/miband-football-web.service.example) | 局域网晨雾瓷白浅色足球看板（`:8788`），展示 50Hz IMU 波形、GPX 5 维运动能力、高德/Esri 卫星图平行校准与 1080×1440 微信分享卡 |

```bash
# 1. 确保 AuthKey 文件仅本人可读（启动时若权限宽于 0600 会记录安全告警）
chmod 600 /opt/personal-apps/data/miband/authkey.txt

# 2. 持续后台静默采集睡眠/体征 + 变化检测自动推送表盘
miband-sync ble-daemon --health-interval 300

# 3. 编译并直接通过蓝牙 SPP OTA 安装「个人中枢」表盘到小米手环 11
miband-sync build-watchface --id 167299115 --name "个人中枢" --install --activate

# 4. 直接通过蓝牙 SPP OTA 安装自定义 Vela 快应用 (.rpk)
miband-sync install-rpk path/to/com.jason.healthband.debug.0.3.4.rpk
```

---

## 验证矩阵（单测覆盖 vs 实机验证边界）

> 本项目仅针对 **Xiaomi Smart Band 11 (`miwear.watch.q66cn`, 固件 `4.100.161`)** 做过实机校准，并非通用穿戴协议框架。

| 验证层级 | 证据来源 | 覆盖内容 |
| :--- | :--- | :--- |
| **自动化单测（35 passed）** | `miband-sync/tests/`（`pytest -q`） | SPPv2 帧拼包/跨片 `0xA5A5` 断帧/单字节 `0xA5` 偏移/伪包头/CRC 错包重同步、序号 `255→0` 回绕、OTA 并发 ACK/NACK 3 次重传与断连中止、HKDF/AES-CTR、SleepDetails v4/v6（含伪魔数/损坏与零分期汇总过滤/幂等重解析）、无分期与全零分期午睡防稀释 `deepSleepPct` 与多源重叠睡眠去重、Daemon 6s `autoClose` 围栏（含慢查询时钟/预入队手动打开防误关/交互取消/上游断网保护/失败退避/`fsync` 原子写盘）、HTTP 非 loopback fail-closed 鉴权、WatchFace V2 二进制编译、足球 GPX 5 维能力解析 / WGS-84→GCJ-02 / 平行球场校准与 300m 模板复用 / 手环心率补录与 sRPE 降级 / `:8788` Web API |
| **实机硬件验证与已知卡点** | 物理小米手环 11 (`4.100.161`) + 家庭 NAS | BT Classic SPP Ch5 加密握手与常驻重连、真机 `SleepDetails v6` 原始二进制入库与 Webhook 200 推送、免手机 OTA 刷入三套 `.rpk` 与 `.face`、变化触发 `RPK_LAUNCH` + `450ms` 自动退回表盘；**已实机确认的硬件/生态卡点**：① 小米手环 11 标准版 (`M2616B1`) 无独立 GNSS 芯片（虽显示 GNSS 图标但脱机户外实测无法搜星定位）；② Gadgetbridge 暂不支持小米 V2 私有 Connected GPS 坐标回推；③ Vela 第三方 `.rpk` 无系统级 90 分钟熄屏运动保活权限；④ `TYPE_SPORTS = 1` 系统运动二进制解析器待补齐（详见 [DEV_LOG.md](DEV_LOG.md)） |

### 4. 编译 Vela 快应用（`.rpk`）

```bash
cd band-health-rpk
npm install
npm run build
```

---

## 完整开发与踩坑日志

想了解从 **BLE 鉴权失败切换 BT Classic SPP**、**逆向小米手环 11 `SleepDetails v6` 睡眠二进制**、**解决 Vela 快应用 webpack 跨页 `conn=null` 假离线**，到 **表盘沙盒探测与 0.45s 自动同步退回** 的全部 16 个实机踩坑细节，请直接阅读：

- **[DEV_LOG.md](DEV_LOG.md)** — 全周期开发迭代时间线与 16 个硬核踩坑全景复盘

---

## 安全与使用须知

1. **AuthKey 红线**：切勿在手环端执行「恢复出厂设置」，也不要重新安装小米运动健康执行「解除绑定」，否则本地提取的 32 位 AuthKey 会立即作废。
2. **协议致谢**：蓝牙加密握手、Protobuf 字段号与活动数据分片机制参考了开源项目 [Gadgetbridge](https://codeberg.org/Freeyourgadget/Gadgetbridge) 及社区 WatchFace V2 格式研究，本项目所有代码均为纯 Python / Vela JS 独立实现，仅用于个人设备数据自主管理与学习研究。

## License

[MIT](LICENSE)
