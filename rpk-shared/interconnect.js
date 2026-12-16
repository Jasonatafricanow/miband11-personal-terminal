/**
 * Shared Vela QuickApp `@system.interconnect` transport & watchface bridge helpers.
 *
 * Eliminates copy-pasted connection lifecycle (`getReadyState`, `onopen`, `onclose`,
 * `onmessage` JSON parsing, throttled `send`, and 150ms silent `autoClose`) across
 * `band-health-rpk`, `band-workbench-rpk`, `band-focus-rpk`, and `band-football-rpk`.
 */

export function cleanBridgeField(val) {
  return String(val === null || val === undefined ? "" : val)
    .replace(/[\r\n|]+/g, " ")
    .trim();
}

export function parseInterconnectMessage(evt) {
  if (!evt || evt.data === undefined || evt.data === null) return null;
  if (typeof evt.data === "string") {
    try {
      return JSON.parse(evt.data);
    } catch (e) {
      return null;
    }
  }
  return typeof evt.data === "object" ? evt.data : null;
}

/**
 * Initialize and bind a singleton `@system.interconnect` channel.
 *
 * @param {object} interconnectApi - Imported `@system.interconnect` module
 * @param {object} opts
 * @param {function(string):void} [opts.onStatus] - Called with "在线" | "离线" | "本地"
 * @param {function():void} [opts.onReady] - Called when link is ready or re-opened
 * @param {function(object):void} [opts.onMessage] - Called with parsed JSON payload
 * @returns {object|null} Raw interconnect connection handle or null on simulator/unsupported host
 */
export function connectInterconnect(interconnectApi, opts) {
  const cfg = opts || {};
  const setStatus = (st) => {
    if (typeof cfg.onStatus === "function") cfg.onStatus(st);
  };
  try {
    const conn = interconnectApi.instance();
    conn.getReadyState({
      success: (res) => {
        const online = !!(res && res.status === 1);
        setStatus(online ? "在线" : "离线");
        if (online && typeof cfg.onReady === "function") {
          cfg.onReady();
        }
      },
      fail: () => {
        setStatus("本地");
      }
    });
    conn.onopen = () => {
      setStatus("在线");
      if (typeof cfg.onReady === "function") cfg.onReady();
    };
    conn.onclose = () => {
      setStatus("离线");
    };
    conn.onmessage = (evt) => {
      const msg = parseInterconnectMessage(evt);
      if (msg && typeof cfg.onMessage === "function") {
        try {
          cfg.onMessage(msg);
        } catch (e) {}
      }
    };
    return conn;
  } catch (e) {
    setStatus("本地");
    return null;
  }
}

/**
 * Safe wrapper around `conn.send(...)` with optional toast callbacks.
 */
export function sendInterconnectJson(conn, payload, opts) {
  const cfg = opts || {};
  if (!conn) {
    if (typeof cfg.onOffline === "function") cfg.onOffline();
    return false;
  }
  try {
    conn.send({
      data: payload,
      success: typeof cfg.onSuccess === "function" ? cfg.onSuccess : undefined,
      fail: typeof cfg.onFail === "function" ? cfg.onFail : undefined
    });
    return true;
  } catch (e) {
    if (typeof cfg.onError === "function") cfg.onError(e);
    return false;
  }
}

/**
 * Create a single-fire silent auto-close helper used after background watchface bridge writes.
 */
export function createAutoCloseGuard(appApi, stateHolder, shouldClose, delayMs) {
  const waitMs = typeof delayMs === "number" ? delayMs : 150;
  return () => {
    if (!shouldClose || stateHolder.closing) return;
    stateHolder.closing = true;
    setTimeout(() => {
      try {
        appApi.terminate();
      } catch (e) {}
    }, waitMs);
  };
}
