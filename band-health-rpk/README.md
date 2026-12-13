# band-health-rpk（小米手环 11 自定义健康看板）

基于 Xiaomi Vela JS 快应用框架（`aiot-toolkit@2.0.5`）构建的 **212 × 520** 小米手环 11 专属健康面板，直接对接你 NAS 上的 `nutrition-tracker-mcp` 与 `miband-sync`。

## 4 个定制模块
1. **饮食**：当日碳水日类型、剩余热量、蛋白/碳水/脂肪余量、已记录餐食；
2. **菜谱**：待做菜单、家庭菜谱库、最近做过的菜；
3. **补剂**：启用中的补剂 + 家庭药箱常备项，支持手环端点击一键打卡（经 `@system.interconnect` 回写 `POST /api/dose-webhook`）；
4. **睡眠**：昨晚总睡眠时长、入睡/醒来时间、深睡占比、浅睡/REM、静息心率、趋势体重。

## 构建命令
```bash
npm run build     # 输出 dist/com.jason.healthband.debug.rpk
npm run release   # 输出 release 版 .rpk
```

## 侧载验证步骤（验固件 4.100.161 签名门槛）
1. 将编译生成的 `.rpk` 传到手机（vivo X Fold5）；
2. 在手机文件管理器中用 **Gadgetbridge** 打开该 `.rpk`（或通过 Gadgetbridge 的「应用管理 / 安装 `.rpk`」）；
3. 观察安装回包：
   - 安装成功并能点开 → 固件允许离线侧载自定义 `.rpk`，直接进入美化与实时 NAS 双向联调；
   - 若提示签名拒绝 → 把 Gadgetbridge 日志里的 `Rpk install rejected with status ...` 反馈给我，评估调试签名/安装通道。
