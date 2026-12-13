import interconnect from "@system.interconnect";
import storage from "@system.storage";
import file from "@system.file";
import app from "@system.app";

const CACHE_KEY = "health_band_summary_v2";

export const DEFAULT_DATA = {
  updatedAt: "22:49",
  diet: {
    date: "12-12",
    carb: "低碳",
    train: false,
    intakeKcal: 535,
    remKcal: 1846,
    targetKcal: 2381,
    remP: 178,
    remC: 103,
    remF: 80,
    meals: [
      { slot: "午餐", name: "熟白米饭", g: 170 },
      { slot: "午餐", name: "辣椒炒肉", g: 90 },
      { slot: "午餐", name: "清炒土豆丝", g: 110 }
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
    weightKg: 71.4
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
    inited: false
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

function writeWatchfaceBridge() {
  try {
    const d = HS.state.diet || {};
    const s = HS.state.sleep || {};
    const supps = HS.state.supplements || [];
    const todo = [];
    let done = 0;
    for (let i = 0; i < supps.length; i++) {
      if (supps[i].taken) done++;
      else todo.push(supps[i].name || "");
    }
    const cb = (HS.state.recipes && HS.state.recipes.cookbook) || [];
    const recs = [];
    for (let i = 0; i < cb.length && i < 6; i++) recs.push(cleanField(cb[i].name || ""));
    const lines = [
      "updated=" + cleanField(HS.state.updatedAt || "--:--"),
      "updated_seq=" + String(Date.now()),
      "date=" + cleanField(d.date || ""),
      "carb=" + cleanField(d.carb || "常规"),
      "rem_kcal=" + (d.remKcal !== null && d.remKcal !== undefined ? d.remKcal : "--"),
      "intake_kcal=" + (d.intakeKcal !== null && d.intakeKcal !== undefined ? d.intakeKcal : "--"),
      "target_kcal=" + (d.targetKcal !== null && d.targetKcal !== undefined ? d.targetKcal : "--"),
      "rem_p=" + (d.remP !== null && d.remP !== undefined ? d.remP : "--"),
      "rem_c=" + (d.remC !== null && d.remC !== undefined ? d.remC : "--"),
      "rem_f=" + (d.remF !== null && d.remF !== undefined ? d.remF : "--"),
      "target_p=" + (d.targetP !== null && d.targetP !== undefined ? d.targetP : "--"),
      "target_c=" + (d.targetC !== null && d.targetC !== undefined ? d.targetC : "--"),
      "target_f=" + (d.targetF !== null && d.targetF !== undefined ? d.targetF : "--"),
      "supp_done=" + done,
      "supp_total=" + supps.length,
      "supp_todo=" + todo.slice(0, 4).join(" / "),
      "sleep_h=" + (s.hours !== null && s.hours !== undefined ? s.hours : "--"),
      "deep_pct=" + (s.deepPct !== null && s.deepPct !== undefined ? s.deepPct : "--"),
      "rhr=" + (s.rhr !== null && s.rhr !== undefined ? s.rhr : "--"),
      "weight_kg=" + (s.weightKg !== null && s.weightKg !== undefined ? s.weightKg : "--"),
      "recipes=" + recs.slice(0, 3).join(" / "),
      "supp_count=" + Math.min(supps.length, 10),
      "rec_count=" + recs.length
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
    file.writeText({
      uri: "internal://files/wf_data.txt",
      text: lines.join("\n")
    });
  } catch (e) {}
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
  try {
    file.readText({
      uri: "internal://files/wf_pending_dose.txt",
      success: (res) => {
        const txt = (res && res.text) ? String(res.text).trim() : "";
        if (!txt) {
          finish(false);
          return;
        }
        const rows = txt.split(/\r?\n/);
        let sent = 0;
        for (let i = 0; i < rows.length; i++) {
          const parts = rows[i].split("|");
          const med = (parts[0] || "").trim();
          const dose = (parts[1] || "1份").trim();
          if (med) {
            try {
              c.send({ data: { cmd: "log_dose", medication: med, amount: dose } });
              sent++;
            } catch (e) {}
          }
        }
        try {
          file.writeText({ uri: "internal://files/wf_pending_dose.txt", text: "" });
        } catch (e) {}
        finish(sent > 0);
      },
      fail: () => finish(false)
    });
  } catch (e) {
    finish(false);
  }
}

function flushThenSync() {
  flushWatchfacePendingDoses((hadPending) => {
    if (hadPending) {
      setTimeout(() => requestSync(), 350);
    } else {
      requestSync();
    }
  });
}

export function saveCache() {
  try {
    storage.set({ key: CACHE_KEY, value: JSON.stringify(HS.state) });
  } catch (e) {}
  writeWatchfaceBridge();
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
          HS.state = msg;
          HS.connStatus = "在线";
          saveCache();
          notify(shouldClose ? "静默同步完成" : "已同步");
          if (shouldClose && !HS.closing) {
            HS.closing = true;
            setTimeout(() => {
              try {
                app.terminate();
              } catch (e) {}
            }, 450);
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
