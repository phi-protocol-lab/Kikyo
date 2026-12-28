// coach_gui/static/js/api.js
// DOMヘルパ・HTTPクライアント・ビジー経過秒タイマー・5秒ハートビート死活監視

export const $ = (id) => document.getElementById(id);

const DEFAULT_ACTION_LABELS = {
  "btn-analyze": "局面解析 (Analyze)",
  "btn-what-if": "変化を比較 (What-If)",
  "btn-review": "1局感想戦 (Review)",
};

let busyTimerId = null;

export function showToast(msg, duration = 2600) {
  const el = $("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(el._timer);
  el._timer = setTimeout(() => el.classList.add("hidden"), duration);
}

export function setStatus(msg, mode = "idle") {
  $("status-banner").textContent = msg || "";
  const wrap = $("inline-status");
  const sp = $("inline-spinner");
  const txt = $("inline-status-text");
  wrap.classList.remove("active", "error");
  if (mode === "busy") {
    wrap.classList.add("active");
    sp.classList.remove("hidden");
    txt.textContent = msg || "処理中...";
  } else if (mode === "error") {
    wrap.classList.add("error");
    sp.classList.add("hidden");
    txt.textContent = msg || "エラー";
  } else {
    sp.classList.add("hidden");
    txt.textContent = msg || "待機中";
  }
}

export function setBusy(uiState, isBusy, message = "", activeBtnId = null, activeLabel = "") {
  uiState.busy = isBusy;
  if (busyTimerId !== null) {
    clearInterval(busyTimerId);
    busyTimerId = null;
  }
  for (const [id, defLabel] of Object.entries(DEFAULT_ACTION_LABELS)) {
    const btn = $(id);
    if (!btn) continue;
    btn.disabled = isBusy;
    btn.textContent = isBusy && id === activeBtnId && activeLabel ? activeLabel : defLabel;
  }
  if (isBusy) {
    const baseMsg = message || "処理中...";
    const startedAt = Date.now();
    setStatus(baseMsg, "busy");
    busyTimerId = setInterval(() => {
      if (!uiState.busy) return;
      const sec = Math.floor((Date.now() - startedAt) / 1000);
      if (sec >= 1) {
        setStatus(`${baseMsg} (${sec}秒)`, "busy");
      }
    }, 1000);
  } else if (!uiState.serverOffline) {
    setStatus("待機中", "idle");
  }
}

function getCsrfToken() {
  const meta = document.querySelector('meta[name="kikyo-csrf"]');
  return meta ? (meta.getAttribute("content") || "").trim() : "";
}

export async function apiRequest(path, method = "GET", body = null, { signal = null } = {}) {
  const opts = { method, headers: {} };
  const csrf = getCsrfToken();
  if (csrf) {
    opts.headers["X-Kikyo-Token"] = csrf;
  }
  if (signal) {
    opts.signal = signal;
  }
  if (body !== null) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const resp = await fetch(path, opts);
  const json = await resp.json();
  if (!json.ok) {
    throw new Error(json.error || `HTTP ${resp.status}`);
  }
  return json.data;
}

export function updateEngineBadge(uiState, eng) {
  if (uiState.serverOffline) {
    $("engine-dot").className = "dot dot-err";
    $("engine-label").textContent = "サーバー停止中";
    return;
  }
  const info = eng || {};
  $("engine-dot").className = `dot ${info.connected ? "dot-on" : "dot-off"}`;
  $("engine-label").textContent = info.connected ? (info.engine_name || "USI接続済") : "USI未接続";
}

export async function pollHealth(uiState, onReconnect) {
  if (document.hidden) return;
  try {
    const data = await apiRequest("/api/health", "GET");
    const wasOffline = uiState.serverOffline;
    uiState.serverOffline = false;
    updateEngineBadge(uiState, data.engine);
    if (wasOffline) {
      setStatus("サーバーに再接続しました", "idle");
      showToast("ローカルサーバーに再接続しました");
      const st = await apiRequest("/api/state", "GET");
      onReconnect(st);
    }
  } catch (_) {
    if (!uiState.serverOffline) {
      uiState.serverOffline = true;
      updateEngineBadge(uiState, null);
      setStatus("サーバー停止中 (Pythonを再起動してください)", "error");
      showToast("ローカルサーバーが停止しました", 4000);
    }
  }
}
