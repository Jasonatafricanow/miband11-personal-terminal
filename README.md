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
│   │   ├── xiaomi_v2.py          # BT Classic SPP RFCOMM Ch5 + SPPv2 帧编解码 + OTA 安装器
│   │   ├── xiaomi_health.py      # SleepDetails v1..v6 (含 Band 11 v6) / DailySummary v5 / Details v4 解析
│   │   ├── watchface_builder.py  # 纯 Python WatchFace V2 (0x5AA53412) 编译器 + 个人中枢 v4.2 Lua 源码
│   │   ├── band_bridge.py        # 个人健康 4 模块精简聚合 + 补剂去重 + 打卡 Webhook 转发
│   │   ├── workbench_bridge.py   # WorkBench 只读 SQLite 聚合 + 手腕精简拍板提炼引擎
│   │   ├── cli.py                # 统一 CLI（ble-daemon / install-rpk / build-watchface / import-db）
│   │   └── wf_assets/            # 4× 超采样晨雾瓷白表盘 PNG 底图与预览图
│   ├── scripts/render_wf_assets.py
│   └── tests/                    # 19 个完整单元测试
├── band-health-rpk/              # Vela 快应用「个人健康 v0.3.4」（饮食 / 菜谱 / 补剂 / 睡眠）
├── band-workbench-rpk/           # Vela 快应用「WorkBench v0.1.7」（待我拍板 / NOW / 高优待办）
├── scripts/render_showcase.py    # 1:1 像素级手环 11 展示图渲染脚本
├── docs/screenshots/             # README 高保真展示图
└── DEV_LOG.md                    # 从零接管到 v4.2 的完整开发日志与 16 个硬核踩坑复盘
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

### 3. 启动 NAS 守护进程与免手机 OTA

```bash
# 持续后台静默采集睡眠/体征 + 变化检测自动推送表盘
miband-sync ble-daemon --health-interval 300

# 编译并直接通过蓝牙 SPP OTA 安装「个人中枢」表盘到小米手环 11
miband-sync build-watchface --id 167299115 --name "个人中枢" --install --activate

# 直接通过蓝牙 SPP OTA 安装自定义 Vela 快应用 (.rpk)
miband-sync install-rpk path/to/com.jason.healthband.debug.0.3.4.rpk
```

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
