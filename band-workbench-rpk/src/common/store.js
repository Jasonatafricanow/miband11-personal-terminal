import interconnect from "@system.interconnect";
import storage from "@system.storage";
import file from "@system.file";
import app from "@system.app";

const CACHE_KEY = "workbench_band_v2";
const SNOOZE_KEY = "workbench_snoozed_nm_v1";
const PENDING_CURSOR_KEY = "wf_pending_wb_cursor_v1";

export const DEFAULT_WB = {
  kind: "wb_today",
  updatedAt: "--:--",
  counts: {
    doing: 0,
    needsMe: 0,
    stale: 0,
    activeNext: 0
  },
  needsMeItems: [],
  nowSlot: null,
  nextSlots: [],
  items: []
};

function clone(obj) {
  return JSON.parse(JSON.stringify(obj));
}

// Share one singleton store across all Vela QuickApp page bundles (app / index / task / needsme)
const _G = typeof globalThis !== "undefined" ? globalThis : (typeof global !== "undefined" ? global : {});
if (!_G.__WB_STORE__) {
  _G.__WB_STORE__ = {
    state: clone(DEFAULT_WB),
    selectedTask: null,
    selectedNeedsMe: null,
    snoozedIds: {},
    conn: null,
    connStatus: "离线",
    listeners: [],
    inited: false,
    flushing: false
  };
}
const S = _G.__WB_STORE__;

function getVisibleNeedsMe() {
  const all = S.state.needsMeItems || [];
  const out = [];
  for (let i = 0; i < all.length; i++) {
    const it = all[i];
    if (!it || !it.id || !S.snoozedIds[it.id]) {
      out.push(it);
    }
  }
  return out;
}

function getSnoozedCount() {
  const all = S.state.needsMeItems || [];
  let n = 0;
  for (let i = 0; i < all.length; i++) {
    const it = all[i];
    if (it && it.id && S.snoozedIds[it.id]) n++;
  }
  return n;
}

function buildViewState() {
  const snap = clone(S.state);
  const vis = getVisibleNeedsMe();
  snap.visibleNeedsMe = vis;
  snap.snoozedCount = getSnoozedCount();
  if (snap.counts) {
    snap.counts.visibleNeedsMe = vis.length;
  }
  return snap;
}

function notify(toast) {
  const snap = buildViewState();
  for (let i = 0; i < S.listeners.length; i++) {
    try {
      S.listeners[i](snap, S.connStatus, toast || "");
    } catch (e) {}
  }
}

export function subscribe(fn) {
  if (S.listeners.indexOf(fn) === -1) {
    S.listeners.push(fn);
  }
  fn(buildViewState(), S.connStatus, "");
  return () => {
    const idx = S.listeners.indexOf(fn);
    if (idx !== -1) S.listeners.splice(idx, 1);
  };
}

export function setSelectedTask(task) {
  S.selectedTask = task ? clone(task) : null;
}

export function getSelectedTask() {
  return S.selectedTask ? clone(S.selectedTask) : null;
}

export function setSelectedNeedsMe(item) {
  S.selectedNeedsMe = item ? clone(item) : null;
}

export function getSelectedNeedsMe() {
  return S.selectedNeedsMe ? clone(S.selectedNeedsMe) : null;
}

function cleanWb(v) {
  return String(v === null || v === undefined ? "" : v).replace(/[\r\n|]+/g, " ").trim();
}

function writeWatchfaceBridge(onDone) {
  let called = false;
  const done = () => {
    if (called) return;
    called = true;
    if (typeof onDone === "function") onDone();
  };
  try {
    const c = S.state.counts || {};
    const now = S.state.nowSlot;
    const items = S.state.items || [];
    const nm = getVisibleNeedsMe();
    const effectiveNeedN = nm.length;
    const lines = [
      "updated=" + cleanWb(S.state.updatedAt || "--:--"),
      "updated_seq=" + String(Date.now()),
      "doing=" + (c.doing || 0),
      "needs_me=" + effectiveNeedN,
      "active_next=" + (c.activeNext || 0),
      "now_id=" + (now ? cleanWb(now.id || "") : ""),
      "now_title=" + (now ? cleanWb(now.fullTitle || now.title || "") : ""),
      "now_due=" + (now ? cleanWb(now.due || "") : ""),
      "nm_count=" + Math.min(nm.length, 6),
      "t_count=" + Math.min(items.length, 6)
    ];
    for (let i = 0; i < nm.length && i < 6; i++) {
      const x = nm[i];
      lines.push(
        "nm" +
          (i + 1) +
          "=" +
          cleanWb(x.kind || "待处理") +
          "|" +
          cleanWb(x.title || "") +
          "|" +
          cleanWb(x.digest || x.fullTitle || x.title || "") +
          "|" +
          cleanWb(x.rec || "") +
          "|" +
          cleanWb(x.id || "") +
          "|" +
          cleanWb(x.itemType || "human_action")
      );
    }
    for (let i = 0; i < items.length && i < 6; i++) {
      const it = items[i];
      lines.push(
        "t" +
          (i + 1) +
          "=" +
          cleanWb(it.id || "") +
          "|" +
          (it.prio || 2) +
          "|" +
          cleanWb(it.fullTitle || it.title || "") +
          "|" +
          cleanWb(it.due || "") +
          "|" +
          cleanWb(it.next || "")
      );
    }
    file.writeText({
      uri: "internal://files/wf_data.txt",
      text: lines.join("\n"),
      complete: done
    });
  } catch (e) {
    done();
  }
}

function saveCache(onBridgeDone) {
  try {
    storage.set({ key: CACHE_KEY, value: JSON.stringify(S.state) });
  } catch (e) {}
  writeWatchfaceBridge(onBridgeDone);
}

function saveSnoozed() {
  try {
    storage.set({ key: SNOOZE_KEY, value: JSON.stringify(S.snoozedIds) });
  } catch (e) {}
  writeWatchfaceBridge();
}

export function snoozeNeedsMe(id) {
  if (!id) return;
  S.snoozedIds[id] = true;
  saveSnoozed();
  notify("已暂缓置顶");
}

export function restoreSnoozedNeedsMe() {
  S.snoozedIds = {};
  saveSnoozed();
  notify("已恢复待我置顶");
}

function flushWatchfacePendingWb(onDone) {
  const c = S.conn;
  const finish = (hadPending) => {
    if (typeof onDone === "function") onDone(hadPending);
  };
  if (!c) {
    finish(false);
    return;
  }
  if (S.flushing) {
    return;
  }
  S.flushing = true;

  // Use a persistent @system.storage byte cursor so watchface-created wf_pending_wb.txt
  // lines are processed at most once even when cross-sandbox file.delete fails.
  const runPendingRead = (cursorLen) => {
    try {
      file.readText({
        uri: "internal://files/wf_pending_wb.txt",
        success: (res) => {
          const raw = res && res.text ? String(res.text) : "";
          const totalLen = raw.length;
          if (!raw.trim()) {
            try { storage.set({ key: PENDING_CURSOR_KEY, value: "0" }); } catch (e) {}
            S.flushing = false;
            finish(false);
            return;
          }
          const startPos = (cursorLen > 0 && cursorLen <= totalLen) ? cursorLen : 0;
          const tail = raw.slice(startPos).trim();
          try { storage.set({ key: PENDING_CURSOR_KEY, value: String(totalLen) }); } catch (e) {}
          // Best-effort delete; only reset cursor if deletion actually succeeds
          try {
            file.delete({
              uri: "internal://files/wf_pending_wb.txt",
              success: () => {
                try { storage.set({ key: PENDING_CURSOR_KEY, value: "0" }); } catch (e) {}
              }
            });
          } catch (e) {}

          if (!tail) {
            S.flushing = false;
            finish(false);
            return;
          }
          const rows = tail.split(/\r?\n/);
          let sent = 0;
          for (let i = 0; i < rows.length; i++) {
            const p = rows[i].split("|");
            if (p[0] === "dec" && p[1]) {
              try {
                c.send({
                  data: {
                    cmd: "wb_decision",
                    requestId: p[1],
                    itemType: p[2] || "human_action",
                    decision: p[3] || "approve_rec",
                    label: p[4] || "",
                    fromQueue: true
                  }
                });
                sent++;
              } catch (e) {}
            } else if (p[0] === "act" && p[1]) {
              try {
                c.send({
                  data: {
                    cmd: "wb_action",
                    action: p[1],
                    taskId: p[2] || "",
                    fromQueue: true
                  }
                });
                sent++;
              } catch (e) {}
            }
          }
          S.flushing = false;
          finish(sent > 0);
        },
        fail: () => {
          S.flushing = false;
          finish(false);
        }
      });
    } catch (e) {
      S.flushing = false;
      finish(false);
    }
  };

  try {
    storage.get({
      key: PENDING_CURSOR_KEY,
      success: (curVal) => runPendingRead(parseInt(curVal || "0", 10) || 0),
      fail: () => runPendingRead(0)
    });
  } catch (e) {
    runPendingRead(0);
  }
}

export function flushThenSync() {
  if (S.flushing) return;
  flushWatchfacePendingWb((hadPending) => {
    if (hadPending) {
      setTimeout(() => requestSync(true), 500);
    } else {
      requestSync();
    }
  });
}

function ensureConn() {
  if (S.conn) return S.conn;
  try {
    S.conn = interconnect.instance();
    S.conn.getReadyState({
      success: (res) => {
        S.connStatus = res && res.status === 1 ? "在线" : "离线";
        notify();
        if (res && res.status === 1) {
          flushThenSync();
        }
      },
      fail: () => {
        S.connStatus = "本地";
        notify();
      }
    });
    S.conn.onopen = () => {
      S.connStatus = "在线";
      notify();
      flushThenSync();
    };
    S.conn.onclose = () => {
      S.connStatus = "离线";
      notify();
    };
    S.conn.onmessage = (evt) => {
      try {
        const msg = typeof evt.data === "string" ? JSON.parse(evt.data) : evt.data;
        if (msg && msg.counts && msg.items) {
          const shouldClose = msg.autoClose === true;
          S.state = msg;
          S.connStatus = "在线";
          const finishAutoClose = () => {
            if (!shouldClose || S.closing) return;
            S.closing = true;
            setTimeout(() => {
              try {
                app.terminate();
              } catch (e) {}
            }, 150);
          };
          saveCache(finishAutoClose);
          notify(shouldClose ? "静默同步完成" : (msg.actionResult || "已同步"));
          if (shouldClose && !S.closing) {
            setTimeout(finishAutoClose, 350);
          }
        } else if (msg && msg.actionResult) {
          notify(msg.actionResult);
        }
      } catch (e) {}
    };
  } catch (e) {
    S.connStatus = "本地";
    notify();
  }
  return S.conn;
}

export function reloadFromStorage() {
  try {
    storage.get({
      key: SNOOZE_KEY,
      success: (val) => {
        if (val) {
          try {
            const parsed = JSON.parse(val);
            if (parsed && typeof parsed === "object") {
              S.snoozedIds = parsed;
              notify();
            }
          } catch (e) {}
        }
      }
    });
  } catch (e) {}
  try {
    storage.get({
      key: CACHE_KEY,
      success: (val) => {
        if (val) {
          try {
            const parsed = JSON.parse(val);
            if (parsed && parsed.counts && parsed.items) {
              S.state = parsed;
              notify();
            }
          } catch (e) {}
        }
      }
    });
  } catch (e) {}
}

export function initStore() {
  if (!S.inited) {
    S.inited = true;
    reloadFromStorage();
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
  if (!force && S.lastSyncReqAt && now - S.lastSyncReqAt < 1200) {
    return;
  }
  S.lastSyncReqAt = now;
  try {
    c.send({
      data: { cmd: "wb_today" },
      success: () => notify("同步中..."),
      fail: () => notify("主机离线")
    });
  } catch (e) {
    notify("发送失败");
  }
}

export function sendWbAction(action, taskId) {
  const c = ensureConn();
  if (!c) {
    notify("未连主机");
    return;
  }
  try {
    c.send({
      data: {
        cmd: "wb_action",
        action: action,
        taskId: taskId || ""
      },
      success: () => notify("提交中..."),
      fail: () => notify("主机离线")
    });
  } catch (e) {
    notify("发送失败");
  }
}

export function sendWbDecision(requestId, itemType, decision, label) {
  const c = ensureConn();
  if (!c) {
    notify("未连主机");
    return;
  }
  try {
    c.send({
      data: {
        cmd: "wb_decision",
        requestId: requestId || "",
        itemType: itemType || "human_action",
        decision: decision || "approve_rec",
        label: label || ""
      },
      success: () => notify("拍板提交中..."),
      fail: () => notify("主机离线")
    });
  } catch (e) {
    notify("发送失败");
  }
}
