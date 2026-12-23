# miband-sync (`v2.5.1`)

小米手环 11（`miwear.watch.q66cn`，固件 `4.100.161`）的**去云端边缘健康遥测、睡眠分期 v2.1、双档自适应血氧与专业运动科学后端底座**（`201 passed` pytest 单元测试）：

- **主力通道（手机 SPPv2 无头直连，`HomeHub-Android v1.5.16+`）**：手机经 BT Classic SPP RFCOMM Ch5 直连手环，向 NAS `miband-sync web-console (:8788)` 上报 `raw-bin`、RPK 代理、心跳与 `.FIT`/`.GPX`，所有算法与持久化 100% 留在 NAS，手机侧同步双写 Google Health Connect (`schemaVersion: 2`)；
- **自动热备通道（NAS `miband-ble-daemon`）**：默认启用 20 分钟 Phone ⇄ NAS 主站租约仲裁，手机在线期间静默 `STANDBY` 零抢链，断连超时自动接管；
- **核心引擎**：`v6_highfreq.py` + `sleep_calibrator.py`（睡眠分期 v2.1：40ms 光学滑移 SQI / 时钟对齐 / 迷走与静止硬门控 / 醒前持续亮屏前裁与晚到 `phone_screen`/`v6.bin` 自动重算 / 一键回滚）、`smart_spo2.py` + `daemon.py`（双档自适应血氧与零耗电 4 信号生病预警 / 15m 确认复测 / 手动 `GET/POST /api/mobile/spo2/{status,mode}` / 重入 POSIX `flock` 原子锁）、`pro_sports.py` + `xiaomi_sports.py`（含 `0x1A deep_focus`）+ `vault_merger.py`、`miband-mcp v2.3.0` 3 工具 MCP Server 与 6 重护栏主动干预引擎；
- **历史兼容兜底**：仍保留早期 Gadgetbridge DB 导入与 SMB/Webhook 入口（详见下文及根目录 [README.zh-CN.md](../README.zh-CN.md)）。

两条通道共用同一份高粒度原始库（`health_raw.db`）和同一套幂等聚合/推送链路，自动写入你现有的 `nutrition-tracker-mcp`（`POST http://127.0.0.1:3456/api/health-webhook`，`memberId=owner`）。

> **AuthKey 凭证说明**：在手环端恢复出厂设置或在小米运动健康中点「解除绑定」**不会永久锁死设备**，但会使当前本地保存的 32 位 AuthKey 失效。技术上随时可恢复——只需重新用官方 App 配对并重新提取新 AuthKey 替换 `authkey.txt` 即可；平时避免误触主要是省去重新折腾一遍提取流程的麻烦。

---

## 1. 数据分层

1. **原始高粒度库（`health_raw.db`）**：
   - `sleep_sessions`：每次睡眠（含午睡）的入床、入睡、醒来时间戳及深/浅/REM/清醒分钟数；
   - `sleep_stages`：时间片级睡眠分期明细；
   - `activity_minutes`：分钟级步数、心率（自动过滤 `255`/`0` 哨兵值）、血氧 SpO2、压力、活动热量；
   - `daily_summaries`：每日静息心率、HR/SpO2/压力均值与极值、恢复时长、活力值；
   - `manual_samples`：手动测量记录；
   - `webhook_pushes`：已推送记录（按日指标内容哈希去重，未变更不重发，日内步数/午睡变化自动生成新 `sourceEventId` 安全更新）。
2. **自动写入现有健康插件（`nutrition-tracker-mcp`）**：
   - 推送字段：`sleepHours`、`deepSleepPct`、`rhrBpm`、`steps`、`activeKcal`；
   - `source="miband11"`，`sourceEventId="miband11:YYYY-MM-DD:<hash12>"`（与 `engine.js` 的 payloadHash 幂等校验完全对齐）。

---

## 2. Phase 1 快速上手（兜底通道 + 实机 DB 验证）

### A. 手机端（vivo X Fold5）操作与 Handoff 收尾
1. **清理两个遗留项**：
   - 打开 Gadgetbridge → `设置 → 发现和配对选项` → 关闭「发现未支持的设备」；
   - 删掉手机根目录排查残留文件 `/sdcard/window_dump.xml`。
2. **开启 Gadgetbridge 自动导出**：
   - Gadgetbridge 侧边栏 → `设置 → 自动导出（Auto-Export）`；
   - 开启「自动导出数据库」，导出目录选 `/sdcard/Download/Gadgetbridge/`，周期设为每天（或每 6 小时），点一次「立即运行自动导出」生成首份 `Gadgetbridge.db`。
3. **同步到 NAS 收件箱**（二选一）：
   - **SMB / 飞牛同步（推荐）**：将手机导出目录单向同步到 NAS `/opt/personal-apps/data/miband/inbox/`；
   - **HTTP Webhook**：`POST http://<NAS>:8778/v1/ingest/db`（带 `Authorization: Bearer <MIBAND_INGEST_TOKEN>`）。

### B. 本机或 NAS 端直接试跑（先 `--dry-run` 预览）
```bash
# 本地预览解析结果与即将发给 nutrition-tracker-mcp 的 payload（不实际发请求）
miband-sync --data-dir ./data import-db ./Gadgetbridge.db --dry-run

# 确认数据准确后正式推送
miband-sync --data-dir ./data push-nutrition
```

### C. NAS Docker 部署
1. 将本目录同步到 NAS `/opt/personal-apps/miband-sync/`；
2. 复制 `.env.example` 为 `.env`，把 `/opt/data/nutrition-tracker-mcp/.env` 里的 `HEALTH_WEBHOOK_TOKEN` 填进去，并生成一个随机 `MIBAND_INGEST_TOKEN`；
3. 在 NAS 飞牛 Docker 面板或管理员终端运行：
   ```bash
   cd /opt/personal-apps/miband-sync
   mkdir -p /opt/personal-apps/data/miband/inbox
   docker compose up -d --build
   ```

---

## 3. Phase 2：开启 NAS 书房蓝牙直连（`hci0`）

你的 `my-nas` 已实测具备 Intel 7265 蓝牙硬件（`/sys/class/bluetooth/hci0`，未屏蔽），仅需补装 `bluez` 并做一次只读探测：

```bash
# 1) 在 NAS 管理员终端安装并启动 BlueZ
sudo apt update && sudo apt install -y bluez
sudo systemctl enable --now bluetooth
bluetoothctl show

# 2) 先临时断开手机端 Gadgetbridge 连接（避免占用手环唯一 BLE 通道），
#    在书房离 NAS <1m 处执行纯只读探测（绝不发写入/解绑命令）：
docker exec -it miband-sync miband-sync ble-probe --adapter hci0 --mac-suffix EE:FF --inspect-gatt
```

探测输出会给出手环 11 在书房的真实信号强度（RSSI）以及 `0000fe95` / `0000fdab` / `00000051~0000005f` GATT 特征布局，用来完成最终的实时只读拉取标定。
