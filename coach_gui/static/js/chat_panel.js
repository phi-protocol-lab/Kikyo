// coach_gui/static/js/chat_panel.js
// AI検討チャット・自律検証ステップ表示・localStorage設定移行・Web版コピー連携

import { $, apiRequest, setBusy, showToast } from "./api.js";
import { renderMarkdownToElement } from "./markdown.js";

const PREFS_KEY = "kikyo_llm_prefs";
const APIKEY_KEY = "kikyo_llm_apikey";
const LEGACY_PREFS_KEY = "shogi_coach_llm_prefs";
const LEGACY_APIKEY_KEY = "shogi_coach_llm_apikey";

const FALLBACK_MODELS = {
  gemini: "gemini-helium",
  openai: "gpt-6.2-sol",
  anthropic: "claude-sonnet-5-6",
  openrouter: "openrouter/free",
  openai_compat: "llama3.1",
};

export function getDefaultModel(uiState, provider) {
  const models = (uiState.app && uiState.app.default_models) || FALLBACK_MODELS;
  return models[provider] || FALLBACK_MODELS[provider] || "";
}

export function syncModelPlaceholder(uiState) {
  const providerEl = $("llm-provider");
  const modelEl = $("llm-model");
  if (!providerEl || !modelEl) return;
  const defModel = getDefaultModel(uiState, providerEl.value);
  modelEl.placeholder = defModel ? `例: ${defModel}` : "";
}

export function saveLlmPrefs() {
  const prefs = {
    provider: $("llm-provider").value,
    model: $("llm-model").value,
    baseUrl: $("llm-baseurl").value,
    saveKey: $("llm-save-key").checked,
    webSearchCol: $("chk-web-search-col").checked,
    autonomous: $("chk-autonomous").checked,
  };
  localStorage.setItem(PREFS_KEY, JSON.stringify(prefs));
  localStorage.removeItem(LEGACY_PREFS_KEY);
  if (prefs.saveKey) {
    localStorage.setItem(APIKEY_KEY, $("llm-apikey").value);
    localStorage.removeItem(LEGACY_APIKEY_KEY);
  } else {
    localStorage.removeItem(APIKEY_KEY);
    localStorage.removeItem(LEGACY_APIKEY_KEY);
  }
}

export function loadLlmPrefs() {
  try {
    let raw = localStorage.getItem(PREFS_KEY);
    if (!raw) {
      const legacyRaw = localStorage.getItem(LEGACY_PREFS_KEY);
      if (legacyRaw) {
        raw = legacyRaw;
        localStorage.setItem(PREFS_KEY, legacyRaw);
        localStorage.removeItem(LEGACY_PREFS_KEY);
      }
    }
    if (raw) {
      const p = JSON.parse(raw);
      if (p.provider) $("llm-provider").value = p.provider;
      if (p.model) $("llm-model").value = p.model;
      if (p.baseUrl) $("llm-baseurl").value = p.baseUrl;
      $("llm-save-key").checked = !!p.saveKey;
      $("chk-web-search-col").checked = !!p.webSearchCol;
      $("chk-autonomous").checked = !!p.autonomous;
      if (p.saveKey) {
        let key = localStorage.getItem(APIKEY_KEY);
        if (!key) {
          const legacyKey = localStorage.getItem(LEGACY_APIKEY_KEY);
          if (legacyKey) {
            key = legacyKey;
            localStorage.setItem(APIKEY_KEY, legacyKey);
            localStorage.removeItem(LEGACY_APIKEY_KEY);
          }
        }
        $("llm-apikey").value = key || "";
      } else {
        localStorage.removeItem(APIKEY_KEY);
        localStorage.removeItem(LEGACY_APIKEY_KEY);
      }
    }
  } catch (_) {
    // ignore
  }
}

export function appendChatBubble(role, text, { agentSteps = [], baseNodeId = null, modelName = "", onPlaySequence = null, onNavigate = null } = {}) {
  const box = $("chat-messages");
  const msg = document.createElement("div");
  msg.className = `chat-msg ${role}`;
  const r = document.createElement("div");
  r.className = "chat-role";
  r.textContent = role === "user" ? "あなた" : (modelName ? String(modelName) : "聞き手AI");
  msg.appendChild(r);

  if (role === "assistant" && Array.isArray(agentSteps) && agentSteps.length > 0) {
    const details = document.createElement("details");
    details.className = "agent-trace";
    const summary = document.createElement("summary");
    summary.textContent = `🔍 AIが裏のUSIで自動検証しました (${agentSteps.length}回)`;
    details.appendChild(summary);

    agentSteps.forEach((st) => {
      const stepDiv = document.createElement("div");
      stepDiv.className = "agent-step";

      const head = document.createElement("div");
      head.className = "agent-step-head";

      const badge = document.createElement("span");
      badge.className = `agent-step-badge ${st.ok ? "ok" : "err"}`;
      badge.textContent = st.ok ? `#${st.step} OK` : `#${st.step} SKIP`;

      const whySpan = document.createElement("span");
      const movesTxt = (st.ask_moves || []).join(" ➔ ");
      const plyPrefix = st.base_ply ? `[${st.base_ply}手目] ` : "";
      const detailLabel = movesTxt || "局面解析";
      whySpan.textContent = plyPrefix + (st.why ? `${st.why} (${detailLabel})` : `${st.mode}: ${detailLabel}`);
      head.append(badge, whySpan);

      const targetBaseNodeId = st.base_node_id || baseNodeId;
      if (st.ok && Array.isArray(st.ask_moves_usi) && st.ask_moves_usi.length > 0 && onPlaySequence) {
        const playBtn = document.createElement("button");
        playBtn.type = "button";
        playBtn.className = "btn btn-secondary btn-xs";
        playBtn.style.marginLeft = "auto";
        playBtn.textContent = "盤面で並べる";
        playBtn.addEventListener("click", () =>
          onPlaySequence(st.ask_moves_usi, targetBaseNodeId, {
            title: `${plyPrefix}AI検証手順`,
          })
        );
        head.appendChild(playBtn);
      } else if (st.ok && targetBaseNodeId && onNavigate) {
        const jumpBtn = document.createElement("button");
        jumpBtn.type = "button";
        jumpBtn.className = "btn btn-secondary btn-xs";
        jumpBtn.style.marginLeft = "auto";
        jumpBtn.textContent = "局面を表示";
        jumpBtn.addEventListener("click", () => onNavigate({ node_id: targetBaseNodeId }));
        head.appendChild(jumpBtn);
      }

      const sumDiv = document.createElement("div");
      sumDiv.className = "agent-step-summary";
      sumDiv.textContent = st.summary || "";

      stepDiv.append(head, sumDiv);
      details.appendChild(stepDiv);
    });
    msg.appendChild(details);
  }

  const body = document.createElement("div");
  body.className = "chat-body";
  if (role === "assistant") {
    renderMarkdownToElement(body, text);
  } else {
    body.textContent = text;
  }
  msg.appendChild(body);
  box.appendChild(msg);
  box.scrollTop = box.scrollHeight;
}

export function cancelChat(uiState) {
  if (uiState.chatAbortController) {
    uiState.chatAbortController.abort();
    uiState.chatAbortController = null;
  }
}

function setChatCancelVisible(visible) {
  const sendBtn = $("btn-chat-send");
  const cancelBtn = $("btn-chat-cancel");
  if (sendBtn) sendBtn.classList.toggle("hidden", visible);
  if (cancelBtn) cancelBtn.classList.toggle("hidden", !visible);
}

export async function sendChat(uiState, overrideText = null, onPlaySequence = null, onNavigate = null) {
  const input = $("chat-input");
  const text = (overrideText !== null ? overrideText : input.value).trim();
  if (!text || uiState.busy) return;

  input.value = "";
  appendChatBubble("user", text);
  uiState.chatHistory.push({ role: "user", content: text });

  const provider = $("llm-provider").value;
  const model = $("llm-model").value.trim() || getDefaultModel(uiState, provider);
  const apiKey = $("llm-apikey").value.trim();
  const baseUrl = $("llm-baseurl").value.trim();
  saveLlmPrefs();

  const autonomous = $("chk-autonomous").checked;
  const baseNodeId = uiState.app?.current_id || null;
  const controller = new AbortController();
  uiState.chatAbortController = controller;
  setChatCancelVisible(true);
  try {
    setBusy(uiState, true, autonomous ? "AIが自律検証中 (USI連携・最大3回)..." : "AIが解説を生成中...");
    const data = await apiRequest(
      "/api/chat",
      "POST",
      {
        provider,
        model,
        api_key: apiKey,
        base_url: baseUrl,
        autonomous,
        max_steps: 3,
        query_movetime_ms: 400,
        messages: uiState.chatHistory.slice(-10),
        context_report: uiState.latestReport,
      },
      { signal: controller.signal }
    );
    uiState.chatHistory.push({ role: "assistant", content: data.reply });
    appendChatBubble("assistant", data.reply, {
      agentSteps: data.agent_steps || [],
      baseNodeId,
      modelName: data.model || "",
      onPlaySequence,
      onNavigate,
    });
  } catch (err) {
    if (err && err.name === "AbortError") {
      appendChatBubble("assistant", "[中止] AIの応答待ちを中止しました。");
      showToast("AIの応答待ちを中止しました");
    } else {
      appendChatBubble("assistant", `[エラー] ${err.message}`);
    }
  } finally {
    uiState.chatAbortController = null;
    setChatCancelVisible(false);
    setBusy(uiState, false);
  }
}

export async function copyRawReport(uiState, setReportText) {
  try {
    let rep = uiState.latestReport;
    if (!rep) {
      const data = await apiRequest("/api/report", "GET");
      rep = data.report;
      setReportText(rep);
    }
    await navigator.clipboard.writeText(rep);
    showToast("構造化レポートをコピーしました");
  } catch (err) {
    showToast(err.message);
  }
}

export async function copyWebPromptReport(uiState, setReportText) {
  try {
    const incCol = $("chk-web-search-col").checked ? "1" : "0";
    const data = await apiRequest(`/api/report?format=web_copy&include_column=${incCol}`, "GET");
    if (!uiState.latestReport && data.raw_report) {
      setReportText(data.raw_report);
    }
    await navigator.clipboard.writeText(data.report);
    showToast("解説依頼プロンプト付きでコピーしました");
  } catch (err) {
    showToast(err.message);
  }
}
