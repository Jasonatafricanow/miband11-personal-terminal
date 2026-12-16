import interconnect from "@system.interconnect";
import storage from "@system.storage";
import file from "@system.file";
import app from "@system.app";

const CACHE_KEY = "health_band_summary_v2";
const PENDING_CURSOR_KEY = "wf_pending_dose_cursor_v1";

export const DEFAULT_DATA = {
  updatedAt: "22:49",
  cycle: { key: "date:12-12", anchorLabel: "长睡重置", sleepMin: 0, mode: "date" },
  water: { count: 0, target: 8, remaining: 8 },
  diet: {
    date: "12-12",
    carb: "低碳",
    train: false,
    intakeKcal: 535,
    intakeRunMin: 52,
    intakeBallMin: 62,
    intakeWalkMin: 114,
    remKcal: 1846,
    targetKcal: 2381,
    remP: 178,
    remC: 103,
    remF: 80,
    meals: [
      { slot: "午餐", name: "熟白米饭", g: 170, kcal: 197, runMin: 19, ballMin: 23, walkMin: 42 },
      { slot: "午餐", name: "辣椒炒肉", g: 90, kcal: 215, runMin: 21, ballMin: 25, walkMin: 46 },
      { slot: "午餐", name: "清炒土豆丝", g: 110, kcal: 123, runMin: 12, ballMin: 14, walkMin: 26 }
    ]
  },
  recipes: {
    menus: [],
    cookbook: [
      { id: "kr_1", name: "酸菜炖冻豆腐", kind: "素" },
      { id: "kr_2", name: "芹菜炒香干", kind: "素" },
      { id: "kr_3", name: "牛腩罗宋汤", kind: "汤" },
      { id: "kr_4", name: "清炖鸡汤", kind: "汤" },
      { id: "kr_5", name: "东北酸菜五花肉", kind: "荤" }
    ],
    recent: [
      { name: "老上海双档", date: "12-10" },
      { name: "素鸡炒青椒", date: "12-10" },
      { name: "土豆炖翅根", date: "12-10" }
    ]
  },
  supplements: [
    { id: "creatine", name: "一水肌酸", fullName: "一水肌酸 (Creatine)", dose: "5g", timing: "练后", taken: false, kind: "supp" },
    { id: "whey", name: "乳清蛋白粉", fullName: "分离乳清蛋白粉", dose: "30g", timing: "练后即刻", taken: false, kind: "supp" },
    { id: "omega3", name: "高纯度鱼油", fullName: "高纯度鱼油 (Omega-3)", dose: "2000mg", timing: "随晚餐", taken: false, kind: "supp" },
    { id: "med_b", name: "维生素B族", fullName: "维生素B族（每份0.6克）", dose: "1份", timing: "每日", taken: false, kind: "med" },
    { id: "med_d3", name: "维生素D3", fullName: "维生素D3软胶囊（50 µg／2000 IU）", dose: "1粒", timing: "每日", taken: false, kind: "med" }
  ],
  sleep: {
    date: "12-11",
    hours: 5.4,
    deepPct: null,
    lightH: null,
    remH: null,
    rhr: null,
    spo2: null,
    start: null,
    wake: null,
    weightKg: 73.85
  }
};

function clone(obj) {
  return JSON.parse(JSON.stringify(obj));
}

const _GH = typeof globalThis !== "undefined" ? globalThis : (typeof global !== "undefined" ? global : {});
if (!_GH.__HEALTH_STORE__) {
  _GH.__HEALTH_STORE__ = {
    state: clone(DEFAULT_DATA),
    conn: null,
    connStatus: "离线",
    listeners: [],
    inited: false,
    flushing: false,
    lastDoseAck: "",
    lastFlushDbg: "init"
  };
}
const HS = _GH.__HEALTH_STORE__;

function notify(toast) {
  const snapshot = clone(HS.state);
  for (let i = 0; i < HS.listeners.length; i++) {
    try {
      HS.listeners[i](snapshot, HS.connStatus, toast || "");
    } catch (e) {}
  }
}

export function subscribe(fn) {
  if (HS.listeners.indexOf(fn) === -1) {
    HS.listeners.push(fn);
  }
  fn(clone(HS.state), HS.connStatus, "");
  return () => {
    const idx = HS.listeners.indexOf(fn);
    if (idx !== -1) HS.listeners.splice(idx, 1);
  };
}

export function getData() {
  return HS.state;
}

export function getConnStatus() {
  return HS.connStatus;
}

function cleanField(val) {
  return String(val === null || val === undefined ? "" : val).replace(/[\r\n|]+/g, " ").trim();
}

function calcExMin(kcal, weightKg) {
  const k = Number(kcal) || 0;
  if (k <= 0) return { runMin: 0, ballMin: 0, walkMin: 0 };
  let w = Number(weightKg) || 70;
  if (w < 40) w = 40;
  if (w > 150) w = 150;
  return {
    runMin: Math.max(1, Math.round(k / (8.3 * w / 60))),
    ballMin: Math.max(1, Math.round(k / (7.0 * w / 60))),
    walkMin: Math.max(1, Math.round(k / (3.8 * w / 60)))
  };
}

function hydrateDietExercise(msg) {
  if (!msg || !msg.diet) return msg;
  const d = msg.diet;
  const wkg = (msg.sleep && msg.sleep.weightKg) || 70;
  const tot = calcExMin(d.intakeKcal, wkg);
  if (d.intakeRunMin === undefined || d.intakeRunMin === null) d.intakeRunMin = tot.runMin;
  if (d.intakeBallMin === undefined || d.intakeBallMin === null) d.intakeBallMin = tot.ballMin;
  if (d.intakeWalkMin === undefined || d.intakeWalkMin === null) d.intakeWalkMin = tot.walkMin;
  const lm = calcExMin(d.lastMealKcal, wkg);
  if (d.lastMealRunMin === undefined || d.lastMealRunMin === null) d.lastMealRunMin = lm.runMin;
  if (d.lastMealBallMin === undefined || d.lastMealBallMin === null) d.lastMealBallMin = lm.ballMin;
  if (d.lastMealWalkMin === undefined || d.lastMealWalkMin === null) d.lastMealWalkMin = lm.walkMin;
  const meals = d.meals || [];
  for (let i = 0; i < meals.length; i++) {
    const m = meals[i];
    if (!m) continue;
    const ex = calcExMin(m.kcal, wkg);
    if (m.runMin === undefined || m.runMin === null) m.runMin = ex.runMin;
    if (m.ballMin === undefined || m.ballMin === null) m.ballMin = ex.ballMin;
    if (m.walkMin === undefined || m.walkMin === null) m.walkMin = ex.walkMin;
  }
  return msg;
}

function writeWatchfaceBridge(onDone) {
  let called = false;
  const finishBridge = () => {
    if (called) return;
    called = true;
    if (typeof onDone === "function") onDone();
  };
  try {
    const d = HS.state.diet || {};
    const s = HS.state.sleep || {};
    const cyc = HS.state.cycle || {};
    const wat = HS.state.water || {};
    const supps = HS.state.supplements || [];
    const todo = [];
    let suppDone = 0;
    for (let i = 0; i < supps.length; i++) {
      if (supps[i].taken) suppDone++;
      else todo.push(supps[i].name || "");
    }
    const cb = (HS.state.recipes && HS.state.recipes.cookbook) || [];
    const recs = [];
    for (let i = 0; i < cb.length && i < 6; i++) recs.push(cleanField(cb[i].name || ""));
    const meals = (d.meals || []).slice(0, 12);
    const mealsScope = cleanField(d.mealsScope || "today");
    const wkg = s.weightKg || 70;
    const totEx = calcExMin(d.intakeKcal, wkg);
    const intakeRun = d.intakeRunMin !== null && d.intakeRunMin !== undefined ? d.intakeRunMin : totEx.runMin;
    const intakeBall = d.intakeBallMin !== null && d.intakeBallMin !== undefined ? d.intakeBallMin : totEx.ballMin;
    const intakeWalk = d.intakeWalkMin !== null && d.intakeWalkMin !== undefined ? d.intakeWalkMin : totEx.walkMin;
    const lmKcal = Number(d.lastMealKcal) || 0;
    const lmEx = calcExMin(lmKcal, wkg);
    const lmRun = d.lastMealRunMin !== null && d.lastMealRunMin !== undefined ? d.lastMealRunMin : lmEx.runMin;
    const lmBall = d.lastMealBallMin !== null && d.lastMealBallMin !== undefined ? d.lastMealBallMin : lmEx.ballMin;
    const lmWalk = d.lastMealWalkMin !== null && d.lastMealWalkMin !== undefined ? d.lastMealWalkMin : lmEx.walkMin;
    const lines = [
      "updated=" + cleanField(HS.state.updatedAt || "--:--"),
      "updated_seq=" + String(Date.now()),
      "date=" + cleanField(d.date || ""),
      "cycle_key=" + cleanField(cyc.key || ""),
      "cycle_label=" + cleanField(cyc.anchorLabel || ""),
      "water_count=" + String(Number(wat.count) || 0),
      "water_target=" + String(Number(wat.target) || 8),
      "carb=" + cleanField(d.carb || "常规"),
      "rem_kcal=" + (d.remKcal !== null && d.remKcal !== undefined ? d.remKcal : "--"),
      "intake_kcal=" + (d.intakeKcal !== null && d.intakeKcal !== undefined ? d.intakeKcal : "--"),
      "intake_run_min=" + String(Number(intakeRun) || 0),
      "intake_ball_min=" + String(Number(intakeBall) || 0),
      "intake_walk_min=" + String(Number(intakeWalk) || 0),
      "target_kcal=" + (d.targetKcal !== null && d.targetKcal !== undefined ? d.targetKcal : "--"),
      "rem_p=" + (d.remP !== null && d.remP !== undefined ? d.remP : "--"),
      "rem_c=" + (d.remC !== null && d.remC !== undefined ? d.remC : "--"),
      "rem_f=" + (d.remF !== null && d.remF !== undefined ? d.remF : "--"),
      "target_p=" + (d.targetP !== null && d.targetP !== undefined ? d.targetP : "--"),
      "target_c=" + (d.targetC !== null && d.targetC !== undefined ? d.targetC : "--"),
      "target_f=" + (d.targetF !== null && d.targetF !== undefined ? d.targetF : "--"),
      "meals_scope=" + mealsScope,
      "last_meal_date=" + cleanField(d.lastMealDate || ""),
      "last_meal_time=" + cleanField(d.lastMealTime || ""),
      "last_meal_slot=" + cleanField(d.lastMealSlot || ""),
      "last_meal_ago=" + cleanField(d.lastMealAgo || ""),
      "last_meal_ts=" + String(Number(d.lastMealTs) || 0),
      "last_meal_kcal=" + String(lmKcal),
      "last_meal_run_min=" + String(Number(lmRun) || 0),
      "last_meal_ball_min=" + String(Number(lmBall) || 0),
      "last_meal_walk_min=" + String(Number(lmWalk) || 0),
      "supp_done=" + suppDone,
      "supp_total=" + supps.length,
      "supp_todo=" + todo.slice(0, 4).join(" / "),
      "sleep_h=" + (s.hours !== null && s.hours !== undefined ? s.hours : "--"),
      "sleep_start=" + cleanField(s.start || ""),
      "sleep_wake=" + cleanField(s.wake || ""),
      "last_sleep_end_ts=" + String(Number(s.lastSleepEndTs) || 0),
      "last_sleep_ago=" + cleanField(s.lastSleepAgo || ""),
      "extra_sleep_scope=" + cleanField(s.extraSleepsScope || "since_main"),
      "extra_sleep_count=" + String(Math.min((s.extraSleeps || []).length, 5)),
      "deep_pct=" + (s.deepPct !== null && s.deepPct !== undefined ? s.deepPct : "--"),
      "rhr=" + (s.rhr !== null && s.rhr !== undefined ? s.rhr : "--"),
      "stress=" + (s.stress !== null && s.stress !== undefined ? s.stress : "--"),
      "stress_level=" + cleanField(s.stressLevel || "none"),
      "stress_hint=" + cleanField(s.stressHint || ""),
      "weight_kg=" + (s.weightKg !== null && s.weightKg !== undefined ? s.weightKg : "--"),
      "recipes=" + recs.slice(0, 3).join(" / "),
      "supp_count=" + Math.min(supps.length, 10),
      "rec_count=" + recs.length,
      "meal_count=" + meals.length
    ];
    for (let i = 0; i < supps.length && i < 10; i++) {
      const it = supps[i];
      lines.push(
        "s" +
          (i + 1) +
          "=" +
          cleanField(it.name) +
          "|" +
          cleanField(it.dose || it.timing || "") +
          "|" +
          (it.taken ? "1" : "0") +
          "|" +
          cleanField(it.fullName || it.name)
      );
    }
    for (let i = 0; i < recs.length; i++) {
      lines.push("r" + (i + 1) + "=" + recs[i]);
    }
    for (let i = 0; i < meals.length; i++) {
      const m = meals[i] || {};
      const ex = calcExMin(m.kcal, wkg);
      const runM = m.runMin !== null && m.runMin !== undefined ? m.runMin : ex.runMin;
      const ballM = m.ballMin !== null && m.ballMin !== undefined ? m.ballMin : ex.ballMin;
      const walkM = m.walkMin !== null && m.walkMin !== undefined ? m.walkMin : ex.walkMin;
      lines.push(
        "m" +
          (i + 1) +
          "=" +
          cleanField(m.slot || "") +
          "|" +
          cleanField(m.name || "") +
          "|" +
          (m.g !== null && m.g !== undefined ? cleanField(m.g) : "") +
          "|" +
          (m.kcal !== null && m.kcal !== undefined ? cleanField(m.kcal) : "") +
          "|" +
          String(Number(runM) || 0) +
          "|" +
          String(Number(ballM) || 0) +
          "|" +
          String(Number(walkM) || 0)
      );
    }
    const extraSleeps = (s.extraSleeps || []).slice(0, 5);
    for (let i = 0; i < extraSleeps.length; i++) {
      const es = extraSleeps[i] || {};
      lines.push(
        "es" +
          (i + 1) +
          "=" +
          cleanField(es.s || "") +
          "|" +
          cleanField(es.e || "") +
          "|" +
          String(Number(es.m) || 0) +
          "|" +
          cleanField(es.d || "")
      );
    }
    file.writeText({
      uri: "internal://files/wf_data.txt",
      text: lines.join("\n"),
      success: finishBridge,
      fail: finishBridge,
      complete: finishBridge
    });
  } catch (e) {
    finishBridge();
  }
}

function flushWatchfacePendingDoses(onDone) {
  const c = HS.conn;
  const finish = (hadPending) => {
    if (typeof onDone === "function") onDone(hadPending);
  };
  if (!c) {
    finish(false);
    return;
  }
  if (HS.flushing) {
    return;
  }
  HS.flushing = true;

  // Step 1: Idempotently sync watchface's authoritative _water count from wf_supp_local.txt
  const syncWaterFromLocal = (next) => {
    let sentWater = false;
    try {
      file.readText({
        uri: "internal://files/wf_supp_local.txt",
        success: (res) => {
          const txt = (res && res.text) ? String(res.text) : "";
          const rows = txt.split(/\r?\n/);
          let lCycle = "";
          let lWater = 0;
          for (let i = 0; i < rows.length; i++) {
            const line = rows[i];
            if (line.indexOf("_cycle=") === 0) lCycle = line.slice(7).trim();
            else if (line.indexOf("_water=") === 0) lWater = parseInt(line.slice(7).trim(), 10) || 0;
          }
          const srvWater = (HS.state && HS.state.water && Number(HS.state.water.count)) || 0;
          const srvCycle = (HS.state && HS.state.cycle && HS.state.cycle.key) || "";
          if (lWater > 0 && lCycle && (!srvCycle || lCycle === srvCycle) && lWater > srvWater) {
            try {
              c.send({ data: { cmd: "log_water", absCount: lWater, cycleKey: lCycle, fromQueue: true } });
              sentWater = true;
            } catch (e) {}
          }
          next(sentWater);
        },
        fail: () => next(false)
      });
    } catch (e) {
      next(false);
    }
  };

  // Step 2: Process only NEW lines appended to wf_pending_dose.txt using a storage cursor
  // (immune even when cross-sandbox file.delete cannot delete watchface-owned files!)
  const syncPendingDoses = (sentWater) => {
    storage.get({
      key: PENDING_CURSOR_KEY,
      success: (curVal) => runPendingRead(parseInt(curVal || "0", 10) || 0, sentWater),
      fail: () => runPendingRead(0, sentWater)
    });
  };

  const runPendingRead = (cursorLen, sentWater) => {
    try {
      file.readText({
        uri: "internal://files/wf_pending_dose.txt",
        success: (res) => {
          const raw = (res && res.text) ? String(res.text) : "";
          const totalLen = raw.length;
          if (!raw.trim()) {
            try { storage.set({ key: PENDING_CURSOR_KEY, value: "0" }); } catch (e) {}
            HS.flushing = false;
            finish(sentWater);
            return;
          }
          const startPos = (cursorLen > 0 && cursorLen <= totalLen) ? cursorLen : 0;
          const tail = raw.slice(startPos).trim();
          try { storage.set({ key: PENDING_CURSOR_KEY, value: String(totalLen) }); } catch (e) {}
          // Best-effort delete; if watchface owns inode and delete fails, cursor still prevents replay!
          try {
            file.delete({
              uri: "internal://files/wf_pending_dose.txt",
              success: () => {
                try { storage.set({ key: PENDING_CURSOR_KEY, value: "0" }); } catch (e) {}
              }
            });
          } catch (e) {}

          if (!tail) {
            HS.flushing = false;
            finish(sentWater);
            return;
          }
          const rows = tail.split(/\r?\n/);
          const seen = {};
          let sent = sentWater ? 1 : 0;
          for (let i = 0; i < rows.length; i++) {
            const parts = rows[i].split("|");
            const med = (parts[0] || "").trim();
            const dose = (parts[1] || "1份").trim();
            // __WATER__ is now synced idempotently via wf_supp_local.txt absCount above
            if (med && med !== "__WATER__" && !seen[med]) {
              seen[med] = true;
              try {
                c.send({ data: { cmd: "log_dose", medication: med, amount: dose, fromQueue: true } });
                sent++;
              } catch (e) {}
            }
          }
          HS.flushing = false;
          finish(sent > 0);
        },
        fail: () => {
          HS.flushing = false;
          finish(sentWater);
        }
      });
    } catch (e) {
      HS.flushing = false;
      finish(sentWater);
    }
  };

  syncWaterFromLocal(syncPendingDoses);
}

export function flushThenSync() {
  if (HS.flushing) return;
  flushWatchfacePendingDoses((hadPending) => {
    if (hadPending) {
      setTimeout(() => requestSync(true), 600);
    } else {
      requestSync();
    }
  });
}

export function saveCache(onBridgeDone) {
  try {
    storage.set({ key: CACHE_KEY, value: JSON.stringify(HS.state) });
  } catch (e) {}
  writeWatchfaceBridge(onBridgeDone);
}

function ensureConn() {
  if (HS.conn) return HS.conn;
  try {
    HS.conn = interconnect.instance();
    HS.conn.getReadyState({
      success: (res) => {
        HS.connStatus = res && res.status === 1 ? "在线" : "离线";
        notify();
        if (res && res.status === 1) {
          flushThenSync();
        }
      },
      fail: () => {
        HS.connStatus = "本地";
        notify();
      }
    });
    HS.conn.onopen = () => {
      HS.connStatus = "在线";
      notify();
      flushThenSync();
    };
    HS.conn.onclose = () => {
      HS.connStatus = "离线";
      notify();
    };
    HS.conn.onmessage = (evt) => {
      try {
        const msg = typeof evt.data === "string" ? JSON.parse(evt.data) : evt.data;
        if (msg && msg.diet && msg.sleep) {
          const shouldClose = msg.autoClose === true;
          hydrateDietExercise(msg);
          HS.state = msg;
          HS.connStatus = "在线";
          const finishAutoClose = () => {
            if (!shouldClose || HS.closing) return;
            HS.closing = true;
            setTimeout(() => {
              try {
                app.terminate();
              } catch (e) {}
            }, 150);
          };
          saveCache(finishAutoClose);
          notify(shouldClose ? "静默同步完成" : "已同步");
          if (shouldClose && !HS.closing) {
            setTimeout(finishAutoClose, 350);
          }
        } else if (msg && msg.actionResult) {
          notify(msg.actionResult);
        }
      } catch (e) {}
    };
  } catch (e) {
    HS.connStatus = "本地";
    notify();
  }
  return HS.conn;
}

export function initStore() {
  if (!HS.inited) {
    HS.inited = true;
    try {
      storage.get({
        key: CACHE_KEY,
        success: (val) => {
          if (val) {
            try {
              const parsed = JSON.parse(val);
              if (parsed && parsed.diet && parsed.sleep) {
                HS.state = parsed;
                notify();
              }
            } catch (e) {}
          }
        }
      });
    } catch (e) {}
  }
  ensureConn();
}

export function requestSync(force) {
  const c = ensureConn();
  if (!c) {
    notify("未连主机");
    return;
  }
  const now = Date.now();
  if (!force && HS.lastSyncReqAt && now - HS.lastSyncReqAt < 1200) {
    return;
  }
  HS.lastSyncReqAt = now;
  try {
    c.send({
      data: { cmd: "get_summary" },
      success: () => notify("同步中..."),
      fail: () => notify("主机离线")
    });
  } catch (e) {
    notify("发送失败");
  }
}

export function toggleSupplement(idx) {
  const list = HS.state.supplements || [];
  const item = list[idx];
  if (!item) return;
  item.taken = !item.taken;
  saveCache();
  notify(item.taken ? `已服 ${item.name}` : `取消 ${item.name}`);

  const c = ensureConn();
  if (item.taken && c) {
    try {
      c.send({
        data: {
          cmd: "log_dose",
          medication: item.fullName || item.name,
          amount: item.dose || "1份"
        }
      });
    } catch (e) {}
  }
}

export function commitSupplementByName(name) {
  const list = HS.state.supplements || [];
  let item = null;
  for (let i = 0; i < list.length; i++) {
    if (list[i] && list[i].name === name) {
      item = list[i];
      break;
    }
  }
  if (!item) return false;
  item.taken = true;
  saveCache();
  const c = ensureConn();
  if (c && HS.connStatus === "在线") {
    try {
      c.send({
        data: {
          cmd: "log_dose",
          medication: item.fullName || item.name,
          amount: item.dose || "1份"
        },
        success: () => notify(`✓ 已记入NAS: ${item.name}`),
        fail: () => {
          queuePendingDoseOffline(item.fullName || item.name, item.dose || "1份");
          notify(`已暂存: ${item.name}`);
        }
      });
      return true;
    } catch (e) {}
  }
  queuePendingDoseOffline(item.fullName || item.name, item.dose || "1份");
  notify(`已暂存，联机后同步NAS`);
  return true;
}

function queuePendingDoseOffline(med, dose) {
  try {
    file.readText({
      uri: "internal://files/wf_pending_dose.txt",
      success: (res) => {
        const old = (res && res.text) ? String(res.text).trim() : "";
        const next = (old ? old + "\n" : "") + med + "|" + dose + "\n";
        try { file.writeText({ uri: "internal://files/wf_pending_dose.txt", text: next }); } catch (e) {}
      },
      fail: () => {
        try { file.writeText({ uri: "internal://files/wf_pending_dose.txt", text: med + "|" + dose + "\n" }); } catch (e) {}
      }
    });
  } catch (e) {}
}

export function commitWaterDrink() {
  const cyc = HS.state.cycle || {};
  const wat = HS.state.water || { count: 0, target: 8, remaining: 8 };
  const tgt = Number(wat.target) || 8;
  const nextCnt = (Number(wat.count) || 0) + 1;
  HS.state.water = {
    cycleKey: cyc.key || wat.cycleKey || "",
    count: nextCnt,
    target: tgt,
    remaining: tgt - nextCnt
  };
  saveCache();
  const c = ensureConn();
  if (c && HS.connStatus === "在线") {
    try {
      c.send({
        data: { cmd: "log_water", delta: 1, cycleKey: cyc.key || "" },
        success: () => notify(`✓ 已记喝水 · 共${nextCnt}杯`),
        fail: () => {
          queuePendingDoseOffline("__WATER__", "1|" + (cyc.key || ""));
          notify(`已暂存喝水 · 共${nextCnt}杯`);
        }
      });
      return true;
    } catch (e) {}
  }
  queuePendingDoseOffline("__WATER__", "1|" + (cyc.key || ""));
  notify(`已暂存喝水 · 共${nextCnt}杯`);
  return true;
}
