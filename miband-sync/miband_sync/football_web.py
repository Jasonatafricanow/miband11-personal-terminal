"""Lightweight Porcelain Light Mode NAS Web Console for Mi Band 11 Football Readiness."""

from __future__ import annotations

import json
import logging
import os
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .config import Config
from .desk_coach import DeskCoach, load_pc_presence, save_pc_presence
from .football_bridge import build_football_dashboard_data, get_football_store
from .football_store import analyze_gpx_bytes, build_quick_match_from_band_hr, generate_demo_gpx_bytes
from .intervention_agent import (
    detect_physiological_anomalies,
    load_intervention_ledger,
    run_proactive_health_cycle,
)
from .memory_bridge import (
    MrMemClient,
    StatebarClient,
    sync_days_to_mrmem,
    sync_days_to_statebar,
)
from .mobile_bridge import (
    append_mobile_timeline_events,
    build_day_activity_timeline,
    export_health_connect_delta,
    ingest_mobile_raw_bins,
    proxy_mobile_rpk_command,
    read_mobile_artifact_json,
    record_mobile_command_result,
    record_mobile_heartbeat_and_poll_outbox,
)
from .raw_store import HealthRawStore

logger = logging.getLogger("miband_sync.football_web")

HTML_PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>足球状态 · 小米手环 11 × NAS 个人版</title>
<style>
  :root {
    --bg: #eef4f1; --panel: #ffffff; --panel2: #f7faf8; --line: #d4e2da;
    --ink: #0f172a; --muted: #475569; --soft: #64748b;
    --em: #059669; --em-bg: #dcfce7; --em-dark: #047857;
    --amber: #d97706; --amber-bg: #fef3c7; --orange: #ea580c; --red: #dc2626;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; font-family: -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif;
    background: var(--bg); color: var(--ink); min-height: 100vh;
  }
  .wrap { max-width: 1040px; margin: 0 auto; padding: 20px 16px 56px; }
  .top { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 16px; }
  .brand { display: flex; align-items: center; gap: 10px; }
  .brand h1 { margin: 0; font-size: 22px; }
  .pill { padding: 4px 10px; border-radius: 999px; font-size: 12px; font-weight: 700; background: var(--em-bg); color: var(--em-dark); }
  .pill.warn { background: var(--amber-bg); color: #b45309; }
  .tabs { display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 16px; }
  .tab {
    border: 1px solid var(--line); background: var(--panel); color: var(--muted);
    padding: 9px 15px; border-radius: 12px; cursor: pointer; font-weight: 700; font-size: 14px;
  }
  .tab.active { background: var(--em); color: #fff; border-color: var(--em); }
  .pane { display: none; }
  .pane.active { display: block; }
  .grid-2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(310px, 1fr)); gap: 14px; }
  .grid-3 { display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 12px; }
  .card {
    background: var(--panel); border: 1px solid var(--line); border-radius: 18px;
    padding: 18px; margin-bottom: 14px; box-shadow: 0 2px 10px rgba(15,23,42,.03);
  }
  .card h3 { margin: 0 0 12px; font-size: 16px; display: flex; justify-content: space-between; align-items: center; gap: 8px; }
  .hero-num { font-size: 48px; font-weight: 800; color: var(--em); line-height: 1.05; }
  .diag {
    background: #f0fdf4; border-left: 4px solid var(--em); border-radius: 10px;
    padding: 11px 13px; font-size: 14px; line-height: 1.6; color: #1e293b;
  }
  .notice {
    background: #fffbeb; border: 1px solid #fde68a; border-radius: 12px;
    padding: 10px 13px; font-size: 13px; color: #92400e; margin-bottom: 12px;
  }
  .kpi { background: var(--panel2); border: 1px solid var(--line); border-radius: 14px; padding: 12px 14px; }
  .kpi-k { font-size: 12px; color: var(--soft); }
  .kpi-v { font-size: 24px; font-weight: 800; margin: 3px 0 2px; color: var(--ink); }
  .kpi-s { font-size: 12px; color: var(--em-dark); font-weight: 600; }
  .btn {
    border: none; border-radius: 12px; padding: 10px 16px; font-weight: 700; font-size: 14px;
    cursor: pointer; background: var(--em); color: #fff;
  }
  .btn.sec { background: #e2ece7; color: #1e293b; }
  .btn.sm { padding: 5px 10px; font-size: 12px; border-radius: 8px; }
  .btn.red { background: #fee2e2; color: #b91c1c; }
  input, select {
    border: 1px solid #cbd5e1; border-radius: 10px; padding: 8px 10px; font-size: 14px;
    background: #fff; color: var(--ink); width: 100%;
  }
  .form-row { display: grid; grid-template-columns: repeat(auto-fit, minmax(120px, 1fr)); gap: 10px; margin-bottom: 10px; }
  label { display: block; font-size: 12px; color: var(--muted); margin-bottom: 4px; font-weight: 600; }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { padding: 8px 8px; border-bottom: 1px solid #e6efea; text-align: left; }
  th { color: var(--soft); font-weight: 600; }
  .bar-row { display: flex; align-items: center; gap: 10px; margin: 7px 0; font-size: 13px; }
  .bar-bg { flex: 1; height: 10px; background: #e6efea; border-radius: 99px; overflow: hidden; }
  .bar-fg { height: 100%; background: linear-gradient(90deg, #10b981, #059669); border-radius: 99px; }
  .muted { color: var(--muted); font-size: 13px; }
  .kv-line { display: flex; justify-content: space-between; padding: 7px 0; border-bottom: 1px solid #eef4f1; font-size: 14px; }
  canvas, svg, img { max-width: 100%; display: block; }
  .msg { font-size: 13px; font-weight: 700; color: var(--em-dark); margin-left: 8px; }
  .ath-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(165px, 1fr)); gap: 10px; margin-bottom: 14px; }
  .ath-card {
    background: linear-gradient(180deg, #ffffff, #f6fbf8); border: 1px solid #cce3d6;
    border-radius: 15px; padding: 12px 14px;
  }
  .ath-k { font-size: 12px; color: var(--soft); font-weight: 700; }
  .ath-v { font-size: 26px; font-weight: 800; color: var(--em-dark); margin: 3px 0 2px; line-height: 1.15; }
  .ath-s { font-size: 11px; color: var(--muted); }
  .sat-wrap {
    background: var(--panel2); border: 1px solid var(--line); border-radius: 16px;
    padding: 14px; margin-bottom: 14px;
  }
  .sat-bar { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; margin-bottom: 10px; }
  .seg {
    border: 1px solid #cbd5e1; background: #fff; color: var(--muted);
    padding: 5px 10px; border-radius: 9px; font-size: 12px; font-weight: 700; cursor: pointer;
  }
  .seg.on { background: var(--em); color: #fff; border-color: var(--em); }
  .sat-grid { display: grid; grid-template-columns: minmax(280px, 1.45fr) minmax(240px, 1fr); gap: 14px; align-items: start; }
  @media (max-width: 760px) { .sat-grid { grid-template-columns: 1fr; } }
  #sat-canvas {
    width: 100%; border-radius: 14px; border: 2px solid #059669;
    cursor: grab; touch-action: none; background: #14533a;
  }
  #sat-canvas:active { cursor: grabbing; }
  .ctrl-box { background: #fff; border: 1px solid var(--line); border-radius: 14px; padding: 12px; }
  .ctrl-title { font-size: 13px; font-weight: 800; color: var(--ink); margin-bottom: 8px; }
  .dpad { display: grid; grid-template-columns: repeat(3, 1fr); gap: 5px; max-width: 190px; margin: 6px auto 10px; }
  .dpad button { padding: 7px 0; font-size: 13px; }
  .mini-in { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-bottom: 8px; }
  .mini-in input { padding: 6px 8px; font-size: 13px; }
</style>
</head>
<body>
<div class="wrap">
  <div class="top">
    <div class="brand">
      <h1>⚽ 足球状态 · NAS 个人版</h1>
      <span class="pill" id="upd-pill">同步中…</span>
    </div>
    <button class="btn sec sm" onclick="loadData()">刷新数据</button>
  </div>

  <div class="tabs">
    <button class="tab active" data-tab="pre">1. 赛前状态 & 15m 波形</button>
    <button class="tab" data-tab="match">2. 赛后复盘 & 导入</button>
    <button class="tab" data-tab="load">3. 负荷与恢复趋势</button>
    <button class="tab" data-tab="share">4. 浅色微信分享卡</button>
  </div>

  <!-- TAB 1: PRE-MATCH -->
  <section id="pane-pre" class="pane active">
    <div class="grid-2">
      <div class="card">
        <h3>今日启动准备度 <span class="pill" id="pre-prog">--</span></h3>
        <div style="display:flex;align-items:baseline;gap:14px;margin-bottom:10px;">
          <div class="hero-num" id="pre-ready">--</div>
          <div>
            <div style="font-size:18px;font-weight:800;" id="pre-status">--</div>
            <div class="muted" id="pre-delta"></div>
          </div>
        </div>
        <div style="display:flex;align-items:center;gap:8px;margin-bottom:12px;">
          <span class="pill warn" id="rec-tag">--</span>
          <span class="muted" id="rec-sub"></span>
        </div>
        <div class="diag" id="pre-diag"></div>
      </div>

      <div class="card">
        <h3>最近一次手环 50Hz IMU 波形 <span class="pill" id="wave-meta">待实测</span></h3>
        <svg id="wave-svg" viewBox="0 0 480 155" style="width:100%;background:#f7faf8;border:1px solid #e2ece7;border-radius:12px;"></svg>
        <div class="muted" style="margin-top:8px;">在小米手环 11 点开「足球状态 → 15m 状态测试」跑完后，波形自动回传 NAS 显示在此。</div>
      </div>
    </div>

    <div class="card">
      <h3>手环 15m 实测历史（满 5 次解锁准备度基线）</h3>
      <div id="tests-table"></div>
    </div>
  </section>

  <!-- TAB 2: MATCH REVIEW & IMPORT -->
  <section id="pane-match" class="pane">
    <div class="grid-2">
      <div class="card">
        <h3>⚡ 补录一场球（自动抓手环分钟心率）</h3>
        <div class="form-row">
          <div><label>日期</label><input type="date" id="qm-date" /></div>
          <div><label>开球时间</label><input type="time" id="qm-start" value="14:00" /></div>
          <div><label>时长(分钟)</label><input type="number" id="qm-dur" value="90" min="15" max="240" /></div>
        </div>
        <div class="form-row">
          <div><label>场次名称</label><input type="text" id="qm-title" placeholder="例如：周六下午 8v8" /></div>
          <div><label>主观疲劳 RPE (1-10)</label><input type="number" id="qm-rpe" value="7" min="1" max="10" /></div>
        </div>
        <button class="btn" onclick="submitQuickMatch()">自动读取手环心率并入库</button>
        <span class="msg" id="qm-msg"></span>
      </div>

      <div class="card">
        <h3>📤 导入真实球赛 GPX 轨迹</h3>
        <div class="form-row">
          <div><label>选择 .gpx 文件（Garmin / Apple Watch / Keep）</label><input type="file" id="gpx-file" accept=".gpx" /></div>
        </div>
        <div class="form-row">
          <div><label>可选场次名称</label><input type="text" id="gpx-title" placeholder="留空则按日期文件名生成" /></div>
        </div>
        <div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;">
          <button class="btn" onclick="uploadGpx()">上传解析并同步到手环</button>
          <button class="btn sec" onclick="importDemoGpx()">🧪 生成演示 GPX（测卫星校准）</button>
        </div>
        <span class="msg" id="gpx-msg"></span>
        <div class="muted" style="margin-top:8px;">也可直接把 <code>.gpx</code> 丢进 NAS 目录 <code id="inbox-path"></code> 自动解析。</div>
      </div>
    </div>

    <div class="card" id="match-detail-card">
      <h3>
        <span id="m-title">赛后复盘</span>
        <div style="display:flex;gap:8px;align-items:center;">
          <select id="match-select" style="width:auto;padding:5px 10px;" onchange="renderSelectedMatch()"></select>
          <button class="btn red sm" id="del-match-btn" onclick="deleteSelectedMatch()">删除</button>
        </div>
      </h3>
      <div class="diag" id="m-summary" style="margin-bottom:12px;"></div>
      <div id="m-degs"></div>

      <!-- 运动能力核心 5 维 -->
      <div style="font-weight:800;font-size:14px;margin-bottom:8px;color:#0f172a;">🏃 核心运动能力表现</div>
      <div class="ath-grid" id="m-athletic"></div>

      <!-- 卫星图定位与平行套用矫正 -->
      <div class="sat-wrap" id="sat-section" style="display:none;">
        <div class="sat-bar">
          <span style="font-weight:800;font-size:14px;color:#0f172a;margin-right:4px;">🛰️ 卫星图球场估算 & 平行套用矫正</span>
          <button class="seg on" id="tile-gaode" onclick="setTileSource('gaode')">高德卫星 (GCJ-02纠偏)</button>
          <button class="seg" id="tile-esri" onclick="setTileSource('esri')">Esri卫星 (WGS-84)</button>
          <button class="seg" id="tile-plain" onclick="setTileSource('plain')">纯绿茵</button>
          <span class="pill" id="sat-cov-pill">覆盖率 --</span>
        </div>
        <div class="sat-grid">
          <div>
            <canvas id="sat-canvas" width="560" height="390"></canvas>
            <div class="muted" style="margin-top:6px;" id="sat-hint">💡 直接在图上拖动即可平行平移，对齐中国卫星图中的真实球场白线；绿线=跑动轨迹，白框=估算球场边界。</div>
          </div>
          <div class="ctrl-box">
            <div class="ctrl-title">1. 拖动 / 平行矫正模式</div>
            <div style="display:flex;gap:6px;margin-bottom:8px;">
              <button class="seg on" id="drag-parallel" onclick="setDragMode('parallel')">平行平移整体 (纠漂移)</button>
              <button class="seg" id="drag-pitch" onclick="setDragMode('pitch')">微调球场边界框</button>
            </div>
            <div style="display:flex;gap:6px;align-items:center;margin-bottom:6px;font-size:12px;color:#475569;">
              <span>微调步进:</span>
              <button class="seg on" id="step-1" onclick="setStep(1)">1m</button>
              <button class="seg" id="step-5" onclick="setStep(5)">5m</button>
              <span id="cal-offset-lbl" style="margin-left:auto;font-weight:700;color:#047857;">东0m 北0m</span>
            </div>
            <div class="dpad">
              <div></div>
              <button class="btn sec sm" onclick="nudge(0, 1)">↑ 北</button>
              <div></div>
              <button class="btn sec sm" onclick="nudge(-1, 0)">← 西</button>
              <button class="btn sec sm" onclick="resetCalibration()">归零</button>
              <button class="btn sec sm" onclick="nudge(1, 0)">东 →</button>
              <div></div>
              <button class="btn sec sm" onclick="nudge(0, -1)">↓ 南</button>
              <div></div>
            </div>

            <div class="ctrl-title">2. 球场规格与旋转角度</div>
            <div style="display:flex;flex-wrap:wrap;gap:5px;margin-bottom:8px;">
              <button class="btn sec sm" onclick="applyPitchPreset(40,25)">5人 40×25</button>
              <button class="btn sec sm" onclick="applyPitchPreset(62,42)">7/8人 62×42</button>
              <button class="btn sec sm" onclick="applyPitchPreset(100,64)">11人 100×64</button>
            </div>
            <div class="mini-in">
              <div><label>球场长(m)</label><input type="number" id="cal-len" step="1" min="25" max="125" oninput="onPitchInputChange()" /></div>
              <div><label>球场宽(m)</label><input type="number" id="cal-wid" step="1" min="15" max="90" oninput="onPitchInputChange()" /></div>
            </div>
            <div style="display:flex;gap:5px;align-items:center;margin-bottom:10px;">
              <button class="btn sec sm" onclick="rotatePitch(-15)">-15°</button>
              <button class="btn sec sm" onclick="rotatePitch(-2)">↺ -2°</button>
              <span id="cal-rot-lbl" style="flex:1;text-align:center;font-size:12px;font-weight:700;">0°</span>
              <button class="btn sec sm" onclick="rotatePitch(2)">↻ +2°</button>
              <button class="btn sec sm" onclick="rotatePitch(15)">+15°</button>
            </div>
            <button class="btn" style="width:100%;" onclick="saveCalibration()">💾 保存矫正并记住此球场</button>
            <div class="msg" id="cal-msg" style="margin:6px 0 0;display:block;"></div>
          </div>
        </div>
      </div>

      <div class="grid-3" id="m-layers" style="margin-bottom:14px;"></div>
      <div class="grid-2">
        <div>
          <div style="font-weight:700;font-size:14px;margin-bottom:8px;">脱敏球场热力图（用于分享卡，不含真实经纬度）</div>
          <canvas id="pitch-canvas" width="480" height="305" style="width:100%;border-radius:14px;border:1px solid #cbd5e1;"></canvas>
        </div>
        <div>
          <div style="font-weight:700;font-size:14px;margin-bottom:8px;">心率区间分布</div>
          <div id="m-zones"></div>
        </div>
      </div>
    </div>
  </section>

  <!-- TAB 3: LOAD & RECOVERY -->
  <section id="pane-load" class="pane">
    <div class="grid-2">
      <div class="card">
        <h3>近期负荷 vs 28 天常态</h3>
        <div style="display:flex;align-items:baseline;gap:12px;margin-bottom:8px;">
          <div class="hero-num" id="ld-ratio">--</div>
          <div style="font-size:18px;font-weight:800;" id="ld-label">--</div>
        </div>
        <div class="diag" id="ld-expl"></div>
      </div>
      <div class="card">
        <h3>近 28 天比赛负荷趋势</h3>
        <svg id="ld-svg" viewBox="0 0 480 185" style="width:100%;background:#f7faf8;border:1px solid #e2ece7;border-radius:12px;"></svg>
      </div>
    </div>
    <div class="card">
      <h3>小米手环 11 近 14 天睡眠与静息心率（实录 health_raw.db）</h3>
      <div id="rec-table"></div>
    </div>
  </section>

  <!-- TAB 4: LIGHT SHARE CARD -->
  <section id="pane-share" class="pane">
    <div class="grid-2">
      <div class="card">
        <h3>定制微信群分享卡（晨雾瓷白浅色版）</h3>
        <div style="margin-bottom:10px;">
          <label>选择分享文案（可自定义修改）</label>
          <input type="text" id="share-tagline" value="今日燃尽拉满 · 覆盖全场，主打一个参与感" oninput="renderShareCard()" />
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:14px;" id="share-presets"></div>
        <button class="btn" onclick="downloadShareCard()">下载 1080×1440 高清 PNG</button>
        <div class="muted" style="margin-top:8px;">📱 手机浏览器打开本页时，直接**长按右侧图片**即可保存到相册或发微信群！</div>
      </div>
      <div class="card" style="text-align:center;">
        <h3>分享卡预览（长按保存）</h3>
        <canvas id="share-canvas" width="1080" height="1440" style="display:none;"></canvas>
        <img id="share-img" alt="分享卡" style="max-width:340px;width:100%;margin:0 auto;border-radius:16px;border:1px solid #cbd5e1;" />
      </div>
    </div>
  </section>
</div>

<script>
let DATA = null;

document.querySelectorAll('.tab').forEach(b => {
  b.onclick = () => {
    document.querySelectorAll('.tab').forEach(x => x.classList.remove('active'));
    document.querySelectorAll('.pane').forEach(x => x.classList.remove('active'));
    b.classList.add('active');
    document.getElementById('pane-' + b.dataset.tab).classList.add('active');
    if (b.dataset.tab === 'share') renderShareCard();
  };
});

async function loadData() {
  const res = await fetch('/api/data');
  DATA = await res.json();
  document.getElementById('upd-pill').textContent = '已同步 · ' + DATA.updatedAt;
  document.getElementById('qm-date').value = DATA.today;
  document.getElementById('inbox-path').textContent = DATA.inboxDir;
  renderPre();
  renderMatchPicker();
  renderLoad();
  renderShareCard();
}

function renderPre() {
  const p = DATA.pre;
  document.getElementById('pre-ready').textContent = p.readyStr;
  document.getElementById('pre-prog').textContent = p.progress;
  document.getElementById('pre-status').textContent = p.status;
  document.getElementById('pre-delta').textContent = p.deltaPct !== null ? `相对个人近10次中位数 ${p.deltaPct >= 0 ? '+' : ''}${p.deltaPct}%` : '冷启动期间仅展示物理实测值';
  document.getElementById('rec-tag').textContent = p.recTag;
  document.getElementById('rec-sub').textContent = p.recSub;
  document.getElementById('pre-diag').textContent = p.diag;

  // Waveform of latest test
  const svg = document.getElementById('wave-svg');
  const latest = DATA.tests && DATA.tests[0];
  const r1 = (latest && latest.trace && latest.trace.r1) || [];
  const r2 = (latest && latest.trace && latest.trace.r2) || [];
  if (r1.length || r2.length) {
    document.getElementById('wave-meta').textContent = `${latest.date} · ${latest.r1Dur}s / ${latest.r2Dur}s`;
    const all = [...r1, 0, 0, ...r2];
    const maxV = Math.max(...all, 2.0);
    const pts1 = r1.map((v, i) => `${(16 + (i / Math.max(1, all.length - 1)) * 448).toFixed(1)},${(138 - (v / maxV) * 116).toFixed(1)}`).join(' ');
    const off = r1.length + 2;
    const pts2 = r2.map((v, i) => `${(16 + ((off + i) / Math.max(1, all.length - 1)) * 448).toFixed(1)},${(138 - (v / maxV) * 116).toFixed(1)}`).join(' ');
    svg.innerHTML = `<polyline fill="none" stroke="#059669" stroke-width="2.5" points="${pts1}"/>`
      + `<polyline fill="none" stroke="#d97706" stroke-width="2.5" points="${pts2}"/>`
      + `<text x="18" y="18" fill="#059669" font-size="11" font-weight="bold">第1轮 (${latest.r1PeakG}g)</text>`
      + `<text x="120" y="18" fill="#d97706" font-size="11" font-weight="bold">第2轮 (${latest.r2PeakG}g)</text>`;
  } else {
    document.getElementById('wave-meta').textContent = '待手环实测';
    svg.innerHTML = `<text x="240" y="82" fill="#64748b" font-size="13" text-anchor="middle">在手环「足球状态」完成 1 次 15m 测试后即显示真实 50Hz IMU 波形</text>`;
  }

  // Table
  const tb = document.getElementById('tests-table');
  if (!DATA.tests || !DATA.tests.length) {
    tb.innerHTML = '<div class="muted">暂无实测记录。打开手环「足球状态 → 15m 状态测试」即可录第一条。</div>';
    return;
  }
  tb.innerHTML = '<table><tr><th>时间</th><th>第1轮</th><th>第2轮</th><th>保持率</th><th>峰值</th><th>转向</th><th></th></tr>'
    + DATA.tests.map(t => `<tr><td>${t.date}</td><td><b>${t.r1Dur}s</b></td><td><b>${t.r2Dur}s</b></td><td style="color:#059669;font-weight:700;">${t.retentionPct}%</td><td>${Math.max(t.r1PeakG, t.r2PeakG).toFixed(2)}g</td><td>${t.r1Turn&&t.r2Turn?'2/2':(t.r1Turn||t.r2Turn?'1/2':'仅计时')}</td><td><button class="btn red sm" onclick="deleteTest(${t.id})">删</button></td></tr>`).join('')
    + '</table>';
}

function getSelectedMatch() {
  if (!DATA || !DATA.matches || !DATA.matches.length) return null;
  const sel = document.getElementById('match-select');
  const idx = parseInt(sel.value || '0', 10);
  return DATA.matches[idx] || DATA.matches[0];
}

function renderMatchPicker() {
  const sel = document.getElementById('match-select');
  const delBtn = document.getElementById('del-match-btn');
  if (!DATA.matches || !DATA.matches.length) {
    sel.innerHTML = '<option value="0">暂无真实球赛</option>';
    delBtn.style.display = 'none';
    document.getElementById('m-title').textContent = '赛后复盘（等待首场球赛）';
    document.getElementById('m-summary').textContent = '点击上方「补录一场球」可自动抓取你的小米手环分钟心率，或上传 .gpx / 点击「生成演示 GPX」体验卫星图球场估算与平行纠偏！';
    document.getElementById('m-degs').innerHTML = '';
    document.getElementById('m-athletic').innerHTML = '';
    document.getElementById('sat-section').style.display = 'none';
    document.getElementById('m-layers').innerHTML = '';
    document.getElementById('m-zones').innerHTML = '';
    drawPitch(document.getElementById('pitch-canvas'), []);
    return;
  }
  delBtn.style.display = 'inline-block';
  sel.innerHTML = DATA.matches.map((m, i) => `<option value="${i}">${m.date} · ${m.title}</option>`).join('');
  renderSelectedMatch();
}

// ---------------- Satellite Map & Parallel Calibration Engine ----------------
const TILE_CACHE = {};
let CAL = null;
let DRAG_MODE = 'parallel';
let STEP_M = 1;
let DRAGGING = false;
let DRAG_LAST = null;

function setDragMode(mode) {
  DRAG_MODE = mode;
  document.getElementById('drag-parallel').classList.toggle('on', mode === 'parallel');
  document.getElementById('drag-pitch').classList.toggle('on', mode === 'pitch');
}

function setStep(s) {
  STEP_M = s;
  document.getElementById('step-1').classList.toggle('on', s === 1);
  document.getElementById('step-5').classList.toggle('on', s === 5);
}

function setTileSource(src) {
  if (!CAL) return;
  CAL.tile_source = src;
  ['gaode', 'esri', 'plain'].forEach(k => document.getElementById('tile-' + k).classList.toggle('on', k === src));
  drawSatellitePitch();
}

function applyPitchPreset(L, W) {
  if (!CAL) return;
  CAL.pitch_len_m = L;
  CAL.pitch_wid_m = W;
  document.getElementById('cal-len').value = L;
  document.getElementById('cal-wid').value = W;
  recalcLiveCoverageAndRedraw();
}

function onPitchInputChange() {
  if (!CAL) return;
  const L = parseFloat(document.getElementById('cal-len').value || '62');
  const W = parseFloat(document.getElementById('cal-wid').value || '42');
  CAL.pitch_len_m = Math.max(25, Math.min(125, isNaN(L) ? 62 : L));
  CAL.pitch_wid_m = Math.max(15, Math.min(90, isNaN(W) ? 42 : W));
  recalcLiveCoverageAndRedraw();
}

function rotatePitch(deltaDeg) {
  if (!CAL) return;
  let r = (CAL.pitch_rot_deg + deltaDeg) % 180;
  if (r > 90) r -= 180;
  if (r <= -90) r += 180;
  CAL.pitch_rot_deg = Math.round(r * 10) / 10;
  recalcLiveCoverageAndRedraw();
}

function nudge(de, dn) {
  if (!CAL) return;
  if (DRAG_MODE === 'parallel') {
    CAL.offset_east_m = Math.round((CAL.offset_east_m + de * STEP_M) * 10) / 10;
    CAL.offset_north_m = Math.round((CAL.offset_north_m + dn * STEP_M) * 10) / 10;
  } else {
    CAL.pitch_dx_m = Math.round((CAL.pitch_dx_m + de * STEP_M) * 10) / 10;
    CAL.pitch_dy_m = Math.round((CAL.pitch_dy_m + dn * STEP_M) * 10) / 10;
  }
  recalcLiveCoverageAndRedraw();
}

function resetCalibration() {
  if (!CAL) return;
  CAL.offset_east_m = 0;
  CAL.offset_north_m = 0;
  CAL.pitch_dx_m = CAL._orig_dx;
  CAL.pitch_dy_m = CAL._orig_dy;
  CAL.pitch_len_m = CAL._orig_len;
  CAL.pitch_wid_m = CAL._orig_wid;
  CAL.pitch_rot_deg = CAL._orig_rot;
  document.getElementById('cal-len').value = CAL.pitch_len_m;
  document.getElementById('cal-wid').value = CAL.pitch_wid_m;
  recalcLiveCoverageAndRedraw();
}

function computeClientCoverage() {
  if (!CAL || !CAL.track_xy || !CAL.track_xy.length) return { pct: 0, area: 0 };
  const cols = 15, rows = 10;
  const visited = Array.from({length: rows}, () => Array(cols).fill(false));
  const rad = CAL.pitch_rot_deg * Math.PI / 180;
  const ca = Math.cos(rad), sa = Math.sin(rad);
  const hl = CAL.pitch_len_m / 2, hw = CAL.pitch_wid_m / 2;
  let prev = null;
  for (const pt of CAL.track_xy) {
    const rx = pt[0] - CAL.pitch_dx_m, ry = pt[1] - CAL.pitch_dy_m;
    const u = rx * ca + ry * sa, v = -rx * sa + ry * ca;
    if (prev) {
      const du = u - prev[0], dv = v - prev[1], seg = Math.hypot(du, dv);
      if (seg > 0 && seg <= 18) {
        const steps = Math.max(1, Math.floor(seg / 2.5));
        for (let s = 1; s <= steps; s++) {
          const iu = prev[0] + du * s / steps, iv = prev[1] + dv * s / steps;
          if (iu >= -hl && iu <= hl && iv >= -hw && iv <= hw) {
            const cx = Math.max(0, Math.min(cols - 1, Math.floor((iu + hl) / CAL.pitch_len_m * cols)));
            const cy = Math.max(0, Math.min(rows - 1, Math.floor((hw - iv) / CAL.pitch_wid_m * rows)));
            visited[cy][cx] = true;
          }
        }
      }
    }
    if (u >= -hl && u <= hl && v >= -hw && v <= hw) {
      const cx = Math.max(0, Math.min(cols - 1, Math.floor((u + hl) / CAL.pitch_len_m * cols)));
      const cy = Math.max(0, Math.min(rows - 1, Math.floor((hw - v) / CAL.pitch_wid_m * rows)));
      visited[cy][cx] = true;
    }
    prev = [u, v];
  }
  let cnt = 0;
  for (let r = 0; r < rows; r++) for (let c = 0; c < cols; c++) if (visited[r][c]) cnt++;
  const pct = Math.round(cnt / (cols * rows) * 1000) / 10;
  const area = Math.round((pct / 100) * CAL.pitch_len_m * CAL.pitch_wid_m);
  return { pct, area };
}

function recalcLiveCoverageAndRedraw() {
  if (!CAL) return;
  document.getElementById('cal-offset-lbl').textContent = `平行 东${CAL.offset_east_m >= 0 ? '+' : ''}${CAL.offset_east_m}m 北${CAL.offset_north_m >= 0 ? '+' : ''}${CAL.offset_north_m}m`;
  document.getElementById('cal-rot-lbl').textContent = `${CAL.pitch_rot_deg}°`;
  const cov = computeClientCoverage();
  document.getElementById('sat-cov-pill').textContent = `覆盖 ${cov.pct}% · ${cov.area}m² (${Math.round(CAL.pitch_len_m)}×${Math.round(CAL.pitch_wid_m)}m)`;
  drawSatellitePitch();
}

function getTileImg(url) {
  if (TILE_CACHE[url]) return TILE_CACHE[url];
  const img = new Image();
  img.referrerPolicy = 'no-referrer';
  img.onload = () => drawSatellitePitch();
  img.src = url;
  TILE_CACHE[url] = img;
  return img;
}

function drawSatellitePitch() {
  const canvas = document.getElementById('sat-canvas');
  if (!canvas || !CAL) return;
  const ctx = canvas.getContext('2d');
  const W = canvas.width, H = canvas.height;
  const zoom = 18;
  const scale = 1.45;
  const baseLat = CAL.tile_source === 'gaode' ? CAL.gcj_lat : CAL.center_lat;
  const baseLon = CAL.tile_source === 'gaode' ? CAL.gcj_lon : CAL.center_lon;
  const latRad = baseLat * Math.PI / 180;
  const mppTile = 156543.03392 * Math.cos(latRad) / Math.pow(2, zoom);
  const mppView = mppTile / scale;
  CAL._mppView = mppView;

  ctx.fillStyle = '#14533a';
  ctx.fillRect(0, 0, W, H);

  if (CAL.tile_source !== 'plain') {
    const n = Math.pow(2, zoom);
    const cxWorld = (baseLon + 180) / 360 * 256 * n;
    const cyWorld = (1 - Math.log(Math.tan(latRad) + 1 / Math.cos(latRad)) / Math.PI) / 2 * 256 * n;
    const tilePx = 256 * scale;
    const tx0 = Math.floor((cxWorld - (W / 2) / scale) / 256);
    const tx1 = Math.floor((cxWorld + (W / 2) / scale) / 256);
    const ty0 = Math.floor((cyWorld - (H / 2) / scale) / 256);
    const ty1 = Math.floor((cyWorld + (H / 2) / scale) / 256);
    for (let tx = tx0; tx <= tx1; tx++) {
      for (let ty = ty0; ty <= ty1; ty++) {
        const url = CAL.tile_source === 'gaode'
          ? `https://webst0${((tx + ty) & 3) + 1}.is.autonavi.com/appmaptile?style=6&x=${tx}&y=${ty}&z=${zoom}`
          : `https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/${zoom}/${ty}/${tx}`;
        const img = getTileImg(url);
        const dx = W / 2 + (tx * 256 - cxWorld) * scale;
        const dy = H / 2 + (ty * 256 - cyWorld) * scale;
        if (img.complete && img.naturalWidth > 0) {
          ctx.drawImage(img, dx, dy, tilePx + 0.5, tilePx + 0.5);
        } else {
          ctx.strokeStyle = 'rgba(255,255,255,0.12)';
          ctx.strokeRect(dx, dy, tilePx, tilePx);
        }
      }
    }
    ctx.fillStyle = 'rgba(15, 23, 42, 0.14)';
    ctx.fillRect(0, 0, W, H);
  } else {
    for (let i = 0; i < 12; i++) {
      if (i % 2 === 0) { ctx.fillStyle = '#186346'; ctx.fillRect(i * W / 12, 0, W / 12, H); }
    }
  }

  // Draw GPS movement trajectory & speed heat dots (shifted by parallel offset)
  const pts = CAL.track_xy || [];
  if (pts.length > 1) {
    ctx.beginPath();
    pts.forEach((p, idx) => {
      const px = W / 2 + (p[0] + CAL.offset_east_m) / mppView;
      const py = H / 2 - (p[1] + CAL.offset_north_m) / mppView;
      if (idx === 0) ctx.moveTo(px, py); else ctx.lineTo(px, py);
    });
    ctx.strokeStyle = 'rgba(52, 211, 153, 0.55)';
    ctx.lineWidth = 2;
    ctx.stroke();

    for (const p of pts) {
      const px = W / 2 + (p[0] + CAL.offset_east_m) / mppView;
      const py = H / 2 - (p[1] + CAL.offset_north_m) / mppView;
      const spd = p[2] || 0;
      ctx.fillStyle = spd >= 5.5 ? 'rgba(239, 68, 68, 0.85)' : (spd >= 4.17 ? 'rgba(245, 158, 11, 0.78)' : 'rgba(16, 185, 129, 0.42)');
      ctx.beginPath();
      ctx.arc(px, py, spd >= 5.5 ? 3.5 : 2.3, 0, Math.PI * 2);
      ctx.fill();
    }
  }

  // Draw estimated / calibrated pitch rectangle on top of satellite field
  const pcx = W / 2 + (CAL.offset_east_m + CAL.pitch_dx_m) / mppView;
  const pcy = H / 2 - (CAL.offset_north_m + CAL.pitch_dy_m) / mppView;
  const pwPx = CAL.pitch_len_m / mppView;
  const phPx = CAL.pitch_wid_m / mppView;
  ctx.save();
  ctx.translate(pcx, pcy);
  ctx.rotate(-CAL.pitch_rot_deg * Math.PI / 180);
  ctx.strokeStyle = '#ffffff';
  ctx.lineWidth = 2.4;
  ctx.strokeRect(-pwPx / 2, -phPx / 2, pwPx, phPx);
  // Halfway line & center circle
  ctx.beginPath(); ctx.moveTo(0, -phPx / 2); ctx.lineTo(0, phPx / 2); ctx.stroke();
  ctx.beginPath(); ctx.arc(0, 0, Math.min(pwPx, phPx) * 0.15, 0, Math.PI * 2); ctx.stroke();
  // Penalty areas
  const boxL = pwPx * 0.16, boxW = phPx * 0.56;
  ctx.strokeRect(-pwPx / 2, -boxW / 2, boxL, boxW);
  ctx.strokeRect(pwPx / 2 - boxL, -boxW / 2, boxL, boxW);
  ctx.restore();

  // Scale bar & coordinate badge
  ctx.fillStyle = 'rgba(15, 23, 42, 0.72)';
  ctx.fillRect(10, H - 30, 290, 22);
  ctx.fillStyle = '#ecfdf5';
  ctx.font = 'bold 11px "Microsoft YaHei", sans-serif';
  ctx.textAlign = 'left';
  const modeTag = CAL.tile_source === 'gaode' ? '高德卫星·GCJ-02' : (CAL.tile_source === 'esri' ? 'Esri卫星·WGS-84' : '纯绿茵');
  ctx.fillText(`${modeTag} | 球场 ${Math.round(CAL.pitch_len_m)}×${Math.round(CAL.pitch_wid_m)}m | 红点=冲刺 黄点=高速`, 18, H - 15);
}

(function initSatDrag() {
  const cv = document.getElementById('sat-canvas');
  const getPt = (e) => {
    const r = cv.getBoundingClientRect();
    const t = e.touches ? e.touches[0] : e;
    return { x: (t.clientX - r.left) * (cv.width / r.width), y: (t.clientY - r.top) * (cv.height / r.height) };
  };
  const onDown = (e) => { if (!CAL) return; DRAGGING = true; DRAG_LAST = getPt(e); e.preventDefault(); };
  const onMove = (e) => {
    if (!DRAGGING || !CAL || !DRAG_LAST) return;
    const p = getPt(e);
    const dxm = (p.x - DRAG_LAST.x) * (CAL._mppView || 0.35);
    const dym = -(p.y - DRAG_LAST.y) * (CAL._mppView || 0.35);
    DRAG_LAST = p;
    if (DRAG_MODE === 'parallel') {
      CAL.offset_east_m = Math.round((CAL.offset_east_m + dxm) * 10) / 10;
      CAL.offset_north_m = Math.round((CAL.offset_north_m + dym) * 10) / 10;
    } else {
      CAL.pitch_dx_m = Math.round((CAL.pitch_dx_m + dxm) * 10) / 10;
      CAL.pitch_dy_m = Math.round((CAL.pitch_dy_m + dym) * 10) / 10;
    }
    recalcLiveCoverageAndRedraw();
    e.preventDefault();
  };
  const onUp = () => { DRAGGING = false; DRAG_LAST = null; };
  cv.addEventListener('mousedown', onDown);
  window.addEventListener('mousemove', onMove);
  window.addEventListener('mouseup', onUp);
  cv.addEventListener('touchstart', onDown, { passive: false });
  window.addEventListener('touchmove', onMove, { passive: false });
  window.addEventListener('touchend', onUp);
})();

async function saveCalibration() {
  const m = getSelectedMatch();
  if (!m || !CAL) return;
  const msg = document.getElementById('cal-msg');
  msg.textContent = '正在重算覆盖率并保存…';
  const res = await fetch('/api/calibrate-pitch', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      id: m.id,
      offset_east_m: CAL.offset_east_m,
      offset_north_m: CAL.offset_north_m,
      pitch_dx_m: CAL.pitch_dx_m,
      pitch_dy_m: CAL.pitch_dy_m,
      pitch_len_m: CAL.pitch_len_m,
      pitch_wid_m: CAL.pitch_wid_m,
      pitch_rot_deg: CAL.pitch_rot_deg,
      tile_source: CAL.tile_source
    })
  });
  const out = await res.json();
  msg.textContent = out.ok ? `✅ 已保存！覆盖率 ${out.match.coverage_pct}%（同球场下次自动套用）` : ('❌ ' + out.error);
  if (out.ok) await loadData();
}

async function importDemoGpx() {
  const msg = document.getElementById('gpx-msg');
  msg.textContent = '正在生成中国球场演示 GPX…';
  const res = await fetch('/api/demo-gpx', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}' });
  const out = await res.json();
  msg.textContent = out.ok ? `✅ 演示场已入库（极速 ${out.match.max_spd_kmh}km/h，覆盖 ${out.match.coverage_pct}%）` : ('❌ ' + out.error);
  if (out.ok) await loadData();
}

function renderSelectedMatch() {
  const m = getSelectedMatch();
  if (!m) return;
  document.getElementById('m-title').textContent = `⚽ ${m.title} (${m.conf_level})`;
  document.getElementById('m-summary').textContent = m.summary;
  document.getElementById('m-degs').innerHTML = (m.degradations && m.degradations.length)
    ? `<div class="notice">🛡️ ${m.degradations.join('；')}</div>` : '';

  const geo = m.geo || {};
  const pitchSize = geo.pitch_len_m ? `${Math.round(geo.pitch_len_m)}×${Math.round(geo.pitch_wid_m)}m 球场` : '需 GPX 轨迹';

  // 核心运动能力 5 维
  const athCards = [
    ['最大速度', m.max_spd_kmh !== null && m.max_spd_kmh !== undefined ? `${m.max_spd_kmh} km/h` : '--', m.sprints !== null ? `冲刺 ${m.sprints} 次 (>19.8km/h)` : '手环心率模式无极速'],
    ['启动加速度', m.peak_accel_mps2 !== null && m.peak_accel_mps2 !== undefined ? `${m.peak_accel_mps2} m/s²` : '--', m.launch_accel_mps2 ? `低速起步均 ${m.launch_accel_mps2} m/s² · 急加 ${m.accels ?? 0} 次` : '需 GPX 轨迹测启动'],
    ['球场覆盖范围', m.coverage_pct !== null && m.coverage_pct !== undefined ? `${m.coverage_pct}%` : '--', m.covered_area_m2 ? `覆盖 ${m.covered_area_m2} m² · ${pitchSize}` : pitchSize],
    ['跑动距离', m.dist_km !== null && m.dist_km !== undefined ? `${m.dist_km} km` : '无 GPS', m.hsr_m !== null ? `高速跑 ${m.hsr_m} m (>15km/h)` : '仅统计手环心率负荷'],
    ['跑动时长', m.moving_min !== null && m.moving_min !== undefined ? `${m.moving_min} 分` : `${Math.round(m.active_min)} 分`, `在场有效 ${Math.round(m.active_min)} 分 · 剔除静止 ${Math.round(m.stripped_idle_min || 0)} 分`],
  ];
  document.getElementById('m-athletic').innerHTML = athCards.map(([k, v, s]) =>
    `<div class="ath-card"><div class="ath-k">${k}</div><div class="ath-v">${v}</div><div class="ath-s">${s}</div></div>`
  ).join('');

  // Satellite map calibration section
  const satSec = document.getElementById('sat-section');
  if (geo && geo.center_lat !== undefined && geo.track_xy && geo.track_xy.length) {
    satSec.style.display = 'block';
    CAL = {
      center_lat: geo.center_lat,
      center_lon: geo.center_lon,
      gcj_lat: geo.gcj_lat ?? geo.center_lat,
      gcj_lon: geo.gcj_lon ?? geo.center_lon,
      offset_east_m: geo.offset_east_m || 0,
      offset_north_m: geo.offset_north_m || 0,
      pitch_dx_m: geo.pitch_dx_m || 0,
      pitch_dy_m: geo.pitch_dy_m || 0,
      pitch_len_m: geo.pitch_len_m || 62,
      pitch_wid_m: geo.pitch_wid_m || 42,
      pitch_rot_deg: geo.pitch_rot_deg || 0,
      tile_source: geo.tile_source || (geo.in_china ? 'gaode' : 'esri'),
      track_xy: geo.track_xy,
      _orig_dx: geo.pitch_dx_m || 0,
      _orig_dy: geo.pitch_dy_m || 0,
      _orig_len: geo.pitch_len_m || 62,
      _orig_wid: geo.pitch_wid_m || 42,
      _orig_rot: geo.pitch_rot_deg || 0,
    };
    document.getElementById('cal-len').value = CAL.pitch_len_m;
    document.getElementById('cal-wid').value = CAL.pitch_wid_m;
    document.getElementById('cal-msg').textContent = geo.preset_applied ? '✨ 已自动套用上次保存的同球场平行矫正！' : '';
    ['gaode', 'esri', 'plain'].forEach(k => document.getElementById('tile-' + k).classList.toggle('on', k === CAL.tile_source));
    recalcLiveCoverageAndRedraw();
  } else {
    satSec.style.display = 'none';
    CAL = null;
  }

  const kv = (rows) => rows.map(([k,v]) => `<div class="kv-line"><span class="muted">${k}</span><b>${v}</b></div>`).join('');
  document.getElementById('m-layers').innerHTML = `
    <div class="kpi"><div class="kpi-k">第一层 · 速度与跑动</div>${kv([
      ['最大速度', m.max_spd_kmh !== null ? m.max_spd_kmh + ' km/h' : '--'],
      ['启动峰值 / 均起步', m.peak_accel_mps2 !== null ? `${m.peak_accel_mps2} / ${m.launch_accel_mps2 ?? '--'} m/s²` : '--'],
      ['纯移动 / 在场时长', `${m.moving_min ?? Math.round(m.active_min)} / ${Math.round(m.active_min)} min`],
      ['均/峰心率', (m.avg_hr ?? '--') + ' / ' + (m.max_hr ?? '--') + ' bpm'],
    ])}</div>
    <div class="kpi"><div class="kpi-k">第二层 · 球场专项</div>${kv([
      ['覆盖范围', m.coverage_pct !== null ? `${m.coverage_pct}% (${m.covered_area_m2}m²)` : '--'],
      ['高速跑 (>15km/h)', m.hsr_m !== null ? m.hsr_m + ' m' : '--'],
      ['急加 / 急减', m.accels !== null ? `${m.accels} / ${m.decels}` : '--'],
      ['下半场衰减', m.drop_pct !== null ? `-${m.drop_pct}%` : '--'],
    ])}</div>
    <div class="kpi"><div class="kpi-k">第三层 · 综合评分与负荷</div>${kv([
      ['🔥 燃尽指数', m.burnout + ' / 100'],
      ['心肺负荷', m.cardio_load + ' (' + m.load_method + ')'],
      ['机械负荷', m.mech_load],
      ['综合负荷', m.total_load],
    ])}</div>`;

  drawPitch(document.getElementById('pitch-canvas'), m.heatmap || []);

  const z = m.hr_zones || {};
  const maxZ = Math.max(...Object.values(z), 1);
  document.getElementById('m-zones').innerHTML = Object.keys(z).length
    ? Object.entries(z).map(([k, v]) => `<div class="bar-row"><span style="width:74px;">${k}</span><div class="bar-bg"><div class="bar-fg" style="width:${(100*v/maxZ).toFixed(0)}%"></div></div><span style="width:48px;text-align:right;font-weight:700;">${v}m</span></div>`).join('')
    : '<div class="muted">本场无心率区间数据</div>';

  // Update share tagline presets
  const presets = [
    `极速 ${m.max_spd_kmh ?? '--'}km/h · 覆盖 ${m.coverage_pct ?? '--'}% 球场，今日燃尽 ${m.burnout}`,
    `${m.title} · 跑动 ${m.dist_km ?? '--'}km / 移动 ${m.moving_min ?? Math.round(m.active_min)} 分钟`,
    `启动峰值 ${m.peak_accel_mps2 ?? '--'}m/s² · 赛前状态 ${DATA.pre.readyStr}`
  ];
  document.getElementById('share-tagline').value = presets[0];
  document.getElementById('share-presets').innerHTML = presets.map((t, i) =>
    `<button class="btn sec sm" onclick="document.getElementById('share-tagline').value=this.dataset.t;renderShareCard();" data-t="${t.replace(/"/g,'&quot;')}">文案 ${i+1}</button>`
  ).join('');
  renderShareCard();
}

function drawPitch(canvas, grid) {
  const ctx = canvas.getContext('2d');
  const W = canvas.width, H = canvas.height;
  ctx.fillStyle = '#14533a'; ctx.fillRect(0, 0, W, H);
  for (let i = 0; i < 10; i++) {
    if (i % 2 === 0) { ctx.fillStyle = '#186346'; ctx.fillRect(i * W / 10, 0, W / 10, H); }
  }
  if (grid && grid.length && grid[0].length) {
    const rows = grid.length, cols = grid[0].length;
    const cw = (W - 36) / cols, ch = (H - 36) / rows;
    for (let r = 0; r < rows; r++) {
      for (let c = 0; c < cols; c++) {
        const v = grid[r][c];
        if (v < 0.12) continue;
        const cx = 18 + (c + 0.5) * cw, cy = 18 + (r + 0.5) * ch;
        const grad = ctx.createRadialGradient(cx, cy, 2, cx, cy, Math.max(cw, ch) * 1.15);
        const col = v > 0.72 ? 'rgba(239,68,68,' : (v > 0.42 ? 'rgba(245,158,11,' : 'rgba(52,211,153,');
        grad.addColorStop(0, col + (0.82 * v).toFixed(2) + ')');
        grad.addColorStop(1, col + '0)');
        ctx.fillStyle = grad;
        ctx.beginPath(); ctx.arc(cx, cy, Math.max(cw, ch) * 1.15, 0, Math.PI * 2); ctx.fill();
      }
    }
  } else {
    ctx.fillStyle = 'rgba(236,253,245,0.8)';
    ctx.font = 'bold 15px "Microsoft YaHei", sans-serif';
    ctx.textAlign = 'center';
    ctx.fillText('本场无独立 GPS 轨迹（手环心率模式）', W / 2, H / 2 + 6);
  }
  ctx.strokeStyle = 'rgba(236,253,245,0.75)'; ctx.lineWidth = 2;
  ctx.strokeRect(16, 16, W - 32, H - 32);
  ctx.beginPath(); ctx.moveTo(W/2, 16); ctx.lineTo(W/2, H-16); ctx.stroke();
  ctx.beginPath(); ctx.arc(W/2, H/2, 36, 0, Math.PI*2); ctx.stroke();
  ctx.strokeRect(16, H/2 - 64, 60, 128);
  ctx.strokeRect(W - 76, H/2 - 64, 60, 128);
}

function renderLoad() {
  const lt = DATA.loadTrend;
  document.getElementById('ld-ratio').textContent = lt.ratio.toFixed(2) + 'x';
  document.getElementById('ld-label').textContent = lt.label;
  document.getElementById('ld-expl').textContent = lt.expl;

  const svg = document.getElementById('ld-svg');
  const h = lt.history || [];
  if (!h.length) {
    svg.innerHTML = '<text x="240" y="96" fill="#64748b" font-size="13" text-anchor="middle">录入球赛后自动绘制 28 天负荷柱状图</text>';
  } else {
    const maxL = Math.max(...h.map(x => x.total), 120);
    const bw = Math.min(44, Math.floor(380 / Math.max(1, h.length)));
    const gap = h.length > 1 ? (420 - h.length * bw) / (h.length - 1) : 0;
    svg.innerHTML = h.map((x, i) => {
      const px = 30 + i * (bw + gap);
      const bh = (x.total / maxL) * 126;
      const py = 152 - bh;
      const col = i === h.length - 1 ? '#059669' : '#34d399';
      return `<rect x="${px.toFixed(1)}" y="${py.toFixed(1)}" width="${bw}" height="${bh.toFixed(1)}" rx="6" fill="${col}"/>`
        + `<text x="${(px+bw/2).toFixed(1)}" y="${(py-5).toFixed(1)}" fill="#0f172a" font-size="10" font-weight="bold" text-anchor="middle">${Math.round(x.total)}</text>`
        + `<text x="${(px+bw/2).toFixed(1)}" y="172" fill="#475569" font-size="10" text-anchor="middle">${x.date.slice(5)}</text>`;
    }).join('');
  }

  const rh = (DATA.recovery && DATA.recovery.history) || [];
  document.getElementById('rec-table').innerHTML = rh.length
    ? '<table><tr><th>日期</th><th>睡眠</th><th>深睡占比</th><th>静息心率</th><th>步数</th></tr>'
      + rh.slice().reverse().map(r => `<tr><td>${r.date}</td><td><b>${r.sleepH ?? '--'}h</b></td><td>${r.deepPct ?? '--'}%</td><td>${r.rhr ?? '--'} bpm</td><td>${r.steps ?? '--'}</td></tr>`).join('')
      + '</table>'
    : '<div class="muted">暂无手环恢复历史</div>';
}

function renderShareCard() {
  if (!DATA) return;
  const c = document.getElementById('share-canvas');
  const ctx = c.getContext('2d');
  const W = 1080, H = 1440;
  const m = getSelectedMatch() || {
    title: '周六足球状态', date: DATA.today, active_min: 90, burnout: 85,
    dist_km: null, hsr_m: null, sprints: null, drop_pct: null,
    avg_hr: DATA.recovery.rhr, max_hr: null, accels: null, decels: null,
    conf_level: '个人实录', heatmap: [], summary: DATA.pre.diag
  };

  // Porcelain Light background
  ctx.fillStyle = '#eef4f1'; ctx.fillRect(0, 0, W, H);
  // Subtle top emerald wash
  const g = ctx.createLinearGradient(0, 0, 0, 380);
  g.addColorStop(0, 'rgba(16,185,129,0.12)'); g.addColorStop(1, 'rgba(16,185,129,0)');
  ctx.fillStyle = g; ctx.fillRect(0, 0, W, 380);

  const rr = (x,y,w,h,r,fill,stroke) => {
    ctx.beginPath(); ctx.roundRect(x,y,w,h,r);
    if (fill) { ctx.fillStyle = fill; ctx.fill(); }
    if (stroke) { ctx.strokeStyle = stroke; ctx.lineWidth = 2; ctx.stroke(); }
  };

  // Header
  rr(64, 56, 440, 54, 27, '#dcfce7', '#86efac');
  ctx.fillStyle = '#047857'; ctx.font = 'bold 26px "Microsoft YaHei", sans-serif'; ctx.textAlign = 'left';
  ctx.fillText('PITCH READINESS · 足球复盘', 92, 92);
  ctx.fillStyle = '#0f172a'; ctx.font = 'bold 52px "Microsoft YaHei", sans-serif';
  ctx.fillText(m.title, 64, 178);
  ctx.fillStyle = '#475569'; ctx.font = '26px "Microsoft YaHei", sans-serif';
  ctx.fillText(`${m.date} · 有效 ${Math.round(m.active_min)} 分钟 · ${m.conf_level}`, 64, 226);

  // Hero white card
  rr(64, 268, W - 128, 214, 28, '#ffffff', '#d2e0d9');
  ctx.fillStyle = '#64748b'; ctx.font = '24px "Microsoft YaHei", sans-serif';
  ctx.fillText('今日燃尽指数', 102, 316);
  ctx.fillStyle = '#059669'; ctx.font = 'bold 124px "Microsoft YaHei", sans-serif';
  ctx.fillText(String(m.burnout), 98, 444);

  ctx.fillStyle = '#64748b'; ctx.font = '24px "Microsoft YaHei", sans-serif';
  ctx.fillText('赛前准备度', 392, 316);
  ctx.fillStyle = '#0f172a'; ctx.font = 'bold 50px "Microsoft YaHei", sans-serif';
  ctx.fillText(DATA.pre.readyStr, 392, 384);
  ctx.fillStyle = '#b45309'; ctx.font = 'bold 24px "Microsoft YaHei", sans-serif';
  ctx.fillText(DATA.pre.recTag + (DATA.recovery.sleepH ? ' · 睡' + DATA.recovery.sleepH + 'h' : ''), 392, 434);

  ctx.fillStyle = '#64748b'; ctx.font = '24px "Microsoft YaHei", sans-serif';
  ctx.fillText('近期负荷常态比', 730, 316);
  ctx.fillStyle = '#ea580c'; ctx.font = 'bold 50px "Microsoft YaHei", sans-serif';
  ctx.fillText(DATA.loadTrend.ratio.toFixed(2) + 'x', 730, 384);
  ctx.fillStyle = '#475569'; ctx.font = '24px "Microsoft YaHei", sans-serif';
  ctx.fillText(DATA.loadTrend.label, 730, 434);

  // Pitch box
  const tmp = document.createElement('canvas'); tmp.width = W - 128; tmp.height = 440;
  drawPitch(tmp, m.heatmap || []);
  ctx.save(); ctx.beginPath(); ctx.roundRect(64, 512, W - 128, 440, 28); ctx.clip();
  ctx.drawImage(tmp, 64, 512);
  ctx.restore();
  rr(64, 512, W - 128, 440, 28, null, '#059669');

  // 4 KPI white cards focused on core athletic performance
  const cards = [
    ['最大速度 / 启动峰值', m.max_spd_kmh !== null && m.max_spd_kmh !== undefined ? `${m.max_spd_kmh} km/h` : '手环心率模式', m.peak_accel_mps2 ? `启动峰值 ${m.peak_accel_mps2} m/s² · 急加 ${m.accels ?? 0} 次` : '未佩戴独立 GPS'],
    ['跑动距离 / 跑动时长', m.dist_km !== null && m.dist_km !== undefined ? `${m.dist_km} km` : `在场 ${Math.round(m.active_min)} 分`, `纯跑动 ${m.moving_min ?? Math.round(m.active_min)} 分 · 高速跑 ${m.hsr_m ?? '--'}m`],
    ['球场覆盖范围', m.coverage_pct !== null && m.coverage_pct !== undefined ? `${m.coverage_pct}%` : '无 GPS 热力', m.covered_area_m2 ? `覆盖面积 ${m.covered_area_m2} m² (脱敏相对球场)` : `负荷方法: ${m.load_method || 'TRIMP'}`],
    ['心率与综合负荷', `${m.avg_hr ?? '--'} / ${m.max_hr ?? '--'} bpm`, `综合负荷 ${m.total_load ?? '--'} (心肺${m.cardio_load ?? '--'} 机械${m.mech_load ?? '--'})`],
  ];
  const cw = (W - 128 - 24) / 2;
  cards.forEach(([k, v, s], idx) => {
    const cx = 64 + (idx % 2) * (cw + 24), cy = 982 + Math.floor(idx / 2) * 144;
    rr(cx, cy, cw, 124, 22, '#ffffff', '#d2e0d9');
    ctx.fillStyle = '#64748b'; ctx.font = '24px "Microsoft YaHei", sans-serif'; ctx.fillText(k, cx + 26, cy + 38);
    ctx.fillStyle = '#0f172a'; ctx.font = 'bold 42px "Microsoft YaHei", sans-serif'; ctx.fillText(v, cx + 26, cy + 84);
    ctx.fillStyle = '#059669'; ctx.font = 'bold 22px "Microsoft YaHei", sans-serif'; ctx.fillText(s, cx + 26, cy + 112);
  });

  // Tagline banner
  rr(64, 1282, W - 128, 86, 20, '#059669', null);
  ctx.fillStyle = '#ffffff'; ctx.font = 'bold 30px "Microsoft YaHei", sans-serif';
  const tag = document.getElementById('share-tagline').value || '覆盖全场，主打一个参与感';
  ctx.fillText('「' + tag.slice(0, 30) + '」', 92, 1336);

  ctx.fillStyle = '#64748b'; ctx.font = '22px "Microsoft YaHei", sans-serif';
  ctx.fillText('Mi Band 11 × NAS Football Readiness · 个人历史趋势工具（非医学诊断）', 64, 1412);

  document.getElementById('share-img').src = c.toDataURL('image/png');
}

function downloadShareCard() {
  const a = document.createElement('a');
  a.download = 'football_share_card.png';
  a.href = document.getElementById('share-img').src;
  a.click();
}

async function submitQuickMatch() {
  const msg = document.getElementById('qm-msg');
  msg.textContent = '正在读取手环心率…';
  const body = {
    date: document.getElementById('qm-date').value,
    start: document.getElementById('qm-start').value,
    durationMin: parseInt(document.getElementById('qm-dur').value || '90', 10),
    title: document.getElementById('qm-title').value,
    rpe: parseInt(document.getElementById('qm-rpe').value || '7', 10),
  };
  const res = await fetch('/api/quick-match', {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
  });
  const out = await res.json();
  msg.textContent = out.ok ? `✅ 已入库（均心率 ${out.match.avg_hr ?? '无'}，燃尽 ${out.match.burnout}）` : ('❌ ' + out.error);
  if (out.ok) await loadData();
}

async function uploadGpx() {
  const f = document.getElementById('gpx-file').files[0];
  const msg = document.getElementById('gpx-msg');
  if (!f) { msg.textContent = '请先选择 .gpx 文件'; return; }
  msg.textContent = '正在解析 GPX…';
  const buf = await f.arrayBuffer();
  const res = await fetch('/api/upload-gpx', {
    method: 'POST',
    headers: {
      'X-Filename': encodeURIComponent(f.name),
      'X-Title': encodeURIComponent(document.getElementById('gpx-title').value || '')
    },
    body: buf
  });
  const out = await res.json();
  msg.textContent = out.ok ? `✅ 已解析（${out.match.dist_km}km，燃尽 ${out.match.burnout}）` : ('❌ ' + out.error);
  if (out.ok) await loadData();
}

async function deleteSelectedMatch() {
  const m = getSelectedMatch();
  if (!m || !confirm(`删除「${m.title}」？`)) return;
  await fetch('/api/delete-match', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({id: m.id}) });
  await loadData();
}

async function deleteTest(id) {
  if (!confirm('删除这条 15m 实测记录？')) return;
  await fetch('/api/delete-test', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({id}) });
  await loadData();
}

loadData();
</script>
</body>
</html>
"""


def make_football_handler(config: Config, store: HealthRawStore):
    class Handler(BaseHTTPRequestHandler):
        server_version = "miband-football-web/0.2"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            logger.info("football-web %s " + fmt, self.address_string(), *args)

        def _send_bytes(self, code: int, body: bytes, content_type: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, code: int, obj: Any) -> None:
            self._send_bytes(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def _check_mobile_auth(self) -> bool:
            """Allow trusted loopback (HomeHub nas-gateway:8780) or valid Bearer/X-Presence-Token."""
            client_ip = (self.client_address[0] if self.client_address else "").strip()
            if client_ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
                return True
            expected = (
                os.environ.get("MIBAND_MOBILE_TOKEN")
                or os.environ.get("MIBAND_PRESENCE_TOKEN")
                or ""
            ).strip()
            if not expected:
                return True
            auth = (self.headers.get("Authorization") or "").strip()
            bearer = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
            got = (
                self.headers.get("X-Presence-Token")
                or self.headers.get("X-API-Token")
                or bearer
            ).strip()
            return got == expected

        def do_GET(self) -> None:
            parsed_url = urllib.parse.urlsplit(self.path)
            path = parsed_url.path
            qs = urllib.parse.parse_qs(parsed_url.query)
            if path in ("/", "/football", "/index.html"):
                self._send_bytes(200, HTML_PAGE.encode("utf-8"), "text/html; charset=utf-8")
                return
            if path == "/health":
                self._send_json(200, {"ok": True, "service": "miband-football-web"})
                return
            if path == "/api/data":
                self._send_json(200, build_football_dashboard_data(store, config))
                return
            if path == "/api/desk-status":
                bstate = store.classify_band_activity_state(config.device_id)
                pc = load_pc_presence(config.data_dir)
                coach = DeskCoach(config.data_dir)
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "bandState": bstate,
                        "pcPresence": pc,
                        "coachState": coach.snapshot(),
                    },
                )
                return
            if path == "/api/agent/status":
                if not self._check_mobile_auth():
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return
                day_str = (qs.get("date") or [""])[0].strip() or None
                det = detect_physiological_anomalies(store, config, as_of_date=day_str)
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "detection": det,
                        "mrmem": MrMemClient.from_config(config, timeout=3.0).health(),
                        "statebar": StatebarClient.from_config(config, timeout=3.0).health(),
                        "recentInterventions": load_intervention_ledger(config.data_dir, limit=10),
                    },
                )
                return
            if path == "/api/mobile/health/export":
                if not self._check_mobile_auth():
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return
                since_ms = int((qs.get("since_ms") or ["0"])[0] or "0")
                sl_raw = (qs.get("sleep_since_ms") or [""])[0]
                sleep_since_ms = int(sl_raw) if sl_raw.strip().isdigit() else None
                hrv_raw = (qs.get("hrv_since_ms") or [""])[0]
                hrv_since_ms = int(hrv_raw) if hrv_raw.strip().isdigit() else None
                limit = int((qs.get("limit") or ["1440"])[0] or "1440")
                inc_diet = (qs.get("include_diet") or ["1"])[0] not in ("0", "false", "False")
                self._send_json(
                    200,
                    export_health_connect_delta(
                        store,
                        config,
                        since_ms=since_ms,
                        sleep_since_ms=sleep_since_ms,
                        hrv_since_ms=hrv_since_ms,
                        limit=limit,
                        include_diet=inc_diet,
                    ),
                )
                return
            if path == "/api/mobile/timeline/day":
                if not self._check_mobile_auth():
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return
                day_str = (qs.get("date") or [""])[0].strip()
                self._send_json(200, build_day_activity_timeline(store, config, date_str=day_str))
                return
            if path.startswith("/api/mobile/band/artifact/"):
                if not self._check_mobile_auth():
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return
                fname = urllib.parse.unquote(path[len("/api/mobile/band/artifact/"):])
                res = read_mobile_artifact_json(config, fname)
                self._send_json(200 if res.get("ok") else 404, res)
                return
            self._send_json(404, {"ok": False, "error": "not found"})

        def do_POST(self) -> None:
            path = urllib.parse.urlsplit(self.path).path
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0 or length > 25 * 1024 * 1024:
                self._send_json(400, {"ok": False, "error": "invalid body size"})
                return
            raw = self.rfile.read(length)
            fb = get_football_store(config)

            try:
                if path == "/api/upload-gpx":
                    fname = urllib.parse.unquote(self.headers.get("X-Filename") or "match.gpx")
                    title = urllib.parse.unquote(self.headers.get("X-Title") or "")
                    rec = analyze_gpx_bytes(raw, filename=fname, title=title, tz=config.tzinfo)
                    saved = fb.upsert_match(rec)
                    self._send_json(200, {"ok": True, "match": saved})
                    return

                body = json.loads(raw.decode("utf-8"))
                if path == "/api/pc-presence":
                    expected_tok = os.environ.get("MIBAND_PRESENCE_TOKEN", "").strip()
                    got_tok = (self.headers.get("X-Presence-Token") or self.headers.get("X-API-Token") or "").strip()
                    if expected_tok and got_tok != expected_tok:
                        self._send_json(401, {"ok": False, "error": "unauthorized"})
                        return
                    saved_pc = save_pc_presence(config.data_dir, body)
                    self._send_json(200, {"ok": True, "pcPresence": saved_pc})
                    return

                if path == "/api/quick-match":
                    rec = build_quick_match_from_band_hr(
                        store,
                        device_id=config.device_id,
                        tz=config.tzinfo,
                        date_str=str(body.get("date") or ""),
                        start_hhmm=str(body.get("start") or "14:00"),
                        duration_min=int(body.get("durationMin") or 90),
                        title=str(body.get("title") or ""),
                        rpe=int(body.get("rpe") or 7),
                    )
                    saved = fb.upsert_match(rec)
                    self._send_json(200, {"ok": True, "match": saved})
                    return

                if path == "/api/demo-gpx":
                    demo_bytes = generate_demo_gpx_bytes(tz=config.tzinfo)
                    rec = analyze_gpx_bytes(demo_bytes, filename="demo_pitch.gpx", title="演示球赛 · 卫星校准测试", tz=config.tzinfo)
                    saved = fb.upsert_match(rec)
                    self._send_json(200, {"ok": True, "match": saved})
                    return

                if path == "/api/calibrate-pitch":
                    updated = fb.calibrate_match_pitch(
                        int(body["id"]),
                        offset_east_m=float(body.get("offset_east_m") or 0.0),
                        offset_north_m=float(body.get("offset_north_m") or 0.0),
                        pitch_dx_m=float(body.get("pitch_dx_m") or 0.0),
                        pitch_dy_m=float(body.get("pitch_dy_m") or 0.0),
                        pitch_len_m=float(body.get("pitch_len_m") or 62.0),
                        pitch_wid_m=float(body.get("pitch_wid_m") or 42.0),
                        pitch_rot_deg=float(body.get("pitch_rot_deg") or 0.0),
                        tile_source=str(body.get("tile_source") or "gaode"),
                        pitch_name=str(body.get("pitch_name") or ""),
                        save_preset=bool(body.get("save_preset", True)),
                    )
                    self._send_json(200, {"ok": True, "match": updated})
                    return

                if path == "/api/delete-match":
                    ok = fb.delete_match(int(body["id"]))
                    self._send_json(200, {"ok": ok})
                    return

                if path == "/api/delete-test":
                    ok = fb.delete_sprint_test(int(body["id"]))
                    self._send_json(200, {"ok": ok})
                    return

                if path == "/api/mobile/band/raw-bin":
                    if not self._check_mobile_auth():
                        self._send_json(401, {"ok": False, "error": "unauthorized"})
                        return
                    files = body.get("files") if isinstance(body.get("files"), list) else [body]
                    self._send_json(200, ingest_mobile_raw_bins(store, config, files))
                    return

                if path == "/api/mobile/band/rpk":
                    if not self._check_mobile_auth():
                        self._send_json(401, {"ok": False, "error": "unauthorized"})
                        return
                    res = proxy_mobile_rpk_command(
                        store,
                        config,
                        package_id=str(body.get("packageId") or ""),
                        payload=body.get("payload") if body.get("payload") is not None else {},
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/mobile/band/heartbeat":
                    if not self._check_mobile_auth():
                        self._send_json(401, {"ok": False, "error": "unauthorized"})
                        return
                    self._send_json(200, record_mobile_heartbeat_and_poll_outbox(store, config, body))
                    return

                if path == "/api/mobile/band/cmd-result":
                    if not self._check_mobile_auth():
                        self._send_json(401, {"ok": False, "error": "unauthorized"})
                        return
                    self._send_json(200, record_mobile_command_result(config, body))
                    return

                if path == "/api/mobile/timeline/events":
                    if not self._check_mobile_auth():
                        self._send_json(401, {"ok": False, "error": "unauthorized"})
                        return
                    evs = body.get("events") if isinstance(body.get("events"), list) else [body]
                    self._send_json(200, append_mobile_timeline_events(config, evs))
                    return

                if path == "/api/agent/evaluate":
                    if not self._check_mobile_auth():
                        self._send_json(401, {"ok": False, "error": "unauthorized"})
                        return
                    res = run_proactive_health_cycle(
                        store,
                        config,
                        as_of_date=str(body.get("date") or "").strip() or None,
                        dry_run=bool(body.get("dryRun", True)),
                        write_memory=bool(body.get("writeMemory", False)),
                        force=bool(body.get("force", False)),
                    )
                    self._send_json(200, res)
                    return

                if path == "/api/agent/sync-memory":
                    if not self._check_mobile_auth():
                        self._send_json(401, {"ok": False, "error": "unauthorized"})
                        return
                    from dataclasses import asdict as _asdict

                    target = str(body.get("target") or "all").strip().lower()
                    since = str(body.get("since") or "").strip() or None
                    dry_run = bool(body.get("dryRun", False))
                    force = bool(body.get("force", False))
                    out: dict[str, Any] = {"ok": True, "target": target, "dryRun": dry_run}
                    if target in ("mrmem", "all"):
                        out["mrmem"] = _asdict(sync_days_to_mrmem(store, config, since=since, force=force, dry_run=dry_run))
                    if target in ("statebar", "all"):
                        out["statebar"] = _asdict(sync_days_to_statebar(store, config, since=since, force=force, dry_run=dry_run))
                    self._send_json(200, out)
                    return

                self._send_json(404, {"ok": False, "error": "not found"})
            except Exception as exc:
                logger.warning("football-web POST %s failed: %s", path, exc)
                self._send_json(400, {"ok": False, "error": str(exc)})

    return Handler


def run_football_web(config: Config, store: HealthRawStore, *, host: str = "0.0.0.0", port: int = 8788) -> None:
    (config.data_dir / "football_inbox").mkdir(parents=True, exist_ok=True)
    srv = ThreadingHTTPServer((host, port), make_football_handler(config, store))
    logger.info("Football Readiness Porcelain Web Console listening on http://%s:%d/", host, port)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
