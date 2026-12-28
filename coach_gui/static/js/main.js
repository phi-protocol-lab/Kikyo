// coach_gui/static/js/main.js
// 棋響 (Kikyo) フロントエンド エントリポイント（状態管理・KIF読込・モーダル・イベント配線）

import { $, apiRequest, pollHealth, setBusy, setStatus, showToast, updateEngineBadge } from "./api.js";
import { clearSelection, handleCellClick, renderArrows, renderBoard } from "./board_view.js";
import {
  renderBranchTree,
  renderCandidates,
  renderEvalBar,
  renderEvalGraph,
  renderHighlights,
} from "./analysis_view.js";
import {
  appendChatBubble,
  cancelChat,
  copyRawReport,
  copyWebPromptReport,
  loadLlmPrefs,
  saveLlmPrefs,
  sendChat,
  syncModelPlaceholder,
} from "./chat_panel.js";

const REPORT_PLACEHOLDER = "ここに解析・What-If・感想戦の構造化レポート（データ本体）が表示されます。";
const TERMS_ACCEPTED_KEY = "kikyo_terms_accepted_v1";

const uiState = {
  app: null,
  flipped: false,
  selectedSq: null,
  selectedDrop: null,
  pendingPromote: null,
  arrows: [],
  pinnedEval: null,
  activePvTrack: null,
  latestReport: "",
  chatHistory: [],
  chatAbortController: null,
  busy: false,
  serverOffline: false,
};

function clearPinnedState() {
  uiState.pinnedEval = null;
  uiState.activePvTrack = null;
}

function clearPvTrack() {
  uiState.activePvTrack = null;
  if (uiState.app) {
    renderCandidates(uiState, {
      onSubmitMove: submitMove,
      onPlaySequence: playSequence,
      onNavigate: navigate,
      onReanalyze: runAnalyze,
      onClearPvTrack: clearPvTrack,
    });
  }
}

function setReportText(reportText) {
  uiState.latestReport = reportText || "";
  $("report-output").textContent = uiState.latestReport || REPORT_PLACEHOLDER;
}

function switchLeftTab(tabName) {
  document.querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b.dataset.tab === tabName));
  document.querySelectorAll(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${tabName}`));
}

function switchRightTab(tabName) {
  document.querySelectorAll(".right-tab-btn").forEach((b) => b.classList.toggle("active", b.dataset.rtab === tabName));
  document.querySelectorAll(".right-tab-panel").forEach((p) => p.classList.toggle("active", p.id === `rtab-${tabName}`));
}

async function submitMove(usi) {
  try {
    uiState.busy = true;
    const data = await apiRequest("/api/move", "POST", { move: usi });
    uiState.arrows = [];
    applyAppState(data);
    if (data.is_new_branch) {
      showToast("変化手順を作成しました（「変化を比較」でWhat-If解析できます）");
    }
  } catch (err) {
    showToast(`着手エラー: ${err.message}`);
  } finally {
    uiState.busy = false;
  }
}

async function playSequence(movesUsi, baseNodeId = null, options = {}) {
  if (!movesUsi || !movesUsi.length || uiState.busy) return;
  try {
    setBusy(uiState, true, "読み筋を展開中...");
    // 基準局面(矢印表示)で待機し、PVステップバーと→キーで1手目から迷わず追えるようにする
    const payload = { moves: movesUsi, select_first: false, select_base: true };
    if (baseNodeId) payload.base_node_id = baseNodeId;
    const data = await apiRequest("/api/play-sequence", "POST", payload);
    const seqIds = Array.isArray(data.sequence_node_ids) ? data.sequence_node_ids : [];
    const resolvedBaseId = data.base_node_id || baseNodeId || data.current_id;
    uiState.activePvTrack = seqIds.length >= 2
      ? {
          baseNodeId: resolvedBaseId,
          nodeIds: seqIds,
          title: options.title || `展開した読み筋 (${data.applied_count}手)`,
          firstArrow: options.firstArrow || null,
        }
      : null;
    uiState.arrows = [];
    applyAppState(data);
    if (options.firstArrow && uiState.arrows.length === 0) {
      uiState.arrows = [options.firstArrow];
      renderArrows(uiState);
    }
    switchLeftTab("tree");
    showToast(`読み筋 (${data.applied_count}手) を展開しました。→キーまたはステップバーで1手ずつ追えます`);
  } catch (err) {
    showToast(`読み筋展開エラー: ${err.message}`, 4000);
  } finally {
    setBusy(uiState, false);
  }
}

async function navigate(payload) {
  try {
    clearSelection(uiState);
    if (payload && payload.action === "mainline") {
      uiState.activePvTrack = null;
    }
    // PVステップバー上の位置にいるときは ←/→ を展開PVの前後の手へ優先ルーティング
    let effectivePayload = payload;
    const track = uiState.activePvTrack;
    if (
      payload
      && (payload.action === "next" || payload.action === "prev")
      && track
      && Array.isArray(track.nodeIds)
      && uiState.app
    ) {
      const idx = track.nodeIds.indexOf(uiState.app.current_id);
      if (idx >= 0) {
        const nextIdx = payload.action === "next" ? idx + 1 : idx - 1;
        if (nextIdx >= 0 && nextIdx < track.nodeIds.length) {
          effectivePayload = { node_id: track.nodeIds[nextIdx] };
        }
      }
    }
    const data = await apiRequest("/api/navigate", "POST", effectivePayload);
    uiState.arrows = [];
    applyAppState(data);
    if (
      uiState.activePvTrack
      && uiState.activePvTrack.firstArrow
      && data.current_id === uiState.activePvTrack.baseNodeId
      && uiState.arrows.length === 0
    ) {
      uiState.arrows = [uiState.activePvTrack.firstArrow];
      renderArrows(uiState);
    }
  } catch (err) {
    showToast(err.message);
  }
}

function onCellClick(col, row) {
  handleCellClick(uiState, col, row, {
    onSubmitMove: submitMove,
    onRedraw: () => renderBoard(uiState, onCellClick),
  });
}

function applyAppState(data) {
  uiState.app = data;
  uiState.serverOffline = false;
  const bs = data.board_state;

  updateEngineBadge(uiState, data.engine);

  const meta = data.metadata || {};
  const metaParts = [meta["棋戦"], meta["先手"] ? `▲${meta["先手"]}` : "", meta["後手"] ? `△${meta["後手"]}` : ""].filter(Boolean);
  const badge = $("meta-badge");
  if (metaParts.length) {
    badge.textContent = metaParts.join(" / ");
    badge.classList.remove("hidden");
  } else {
    badge.classList.add("hidden");
  }

  const slider = $("ply-slider");
  const rootPly = data.nodes[data.root_id] ? data.nodes[data.root_id].ply : 0;
  const maxPly = data.mainline_max_ply !== undefined ? data.mainline_max_ply : rootPly;
  slider.min = String(rootPly);
  slider.max = String(maxPly);
  slider.value = String(Math.max(rootPly, Math.min(bs.ply, maxPly)));
  $("ply-display").textContent = `${bs.ply}手目${data.is_on_mainline ? "" : " (変化)"}`;
  $("btn-back-mainline").classList.toggle("hidden", !!data.is_on_mainline);

  const curNode = data.nodes[data.current_id];
  if (curNode && curNode.engine_eval && curNode.engine_eval.candidates && curNode.engine_eval.candidates.length) {
    uiState.arrows = curNode.engine_eval.candidates;
  } else {
    uiState.arrows = [];
  }

  setReportText(data.latest_report || "");
  syncModelPlaceholder(uiState);

  renderBoard(uiState, onCellClick);
  renderEvalBar(uiState);
  renderEvalGraph(uiState, navigate);
  renderBranchTree(uiState, { onNavigate: navigate, onApplyState: applyAppState });
  renderCandidates(uiState, {
    onSubmitMove: submitMove,
    onPlaySequence: playSequence,
    onNavigate: navigate,
    onReanalyze: runAnalyze,
    onClearPvTrack: clearPvTrack,
  });
  renderHighlights(uiState, { onNavigate: navigate, onPlaySequence: playSequence });
}

async function runAnalyze() {
  if (uiState.busy) return;
  try {
    setBusy(uiState, true, "USI解析中...", "btn-analyze", "解析中...");
    const mt = Number($("movetime-select").value) || 500;
    const useRes = $("chk-resonance").checked;
    const data = await apiRequest("/api/analyze", "POST", { movetime_ms: mt, multipv: 3, use_resonance: useRes });
    uiState.activePvTrack = null;
    uiState.arrows = data.eval_summary.candidates || [];
    setReportText(data.report);
    applyAppState(data.state);
    showToast("局面解析が完了しました");
  } catch (err) {
    showToast(`解析エラー: ${err.message}`, 4000);
  } finally {
    setBusy(uiState, false);
  }
}

async function runWhatIf() {
  if (uiState.busy) return;
  try {
    setBusy(uiState, true, "What-If 構造比較中...", "btn-what-if", "比較中...");
    const mt = Number($("movetime-select").value) || 500;
    const useRes = $("chk-resonance").checked;
    const data = await apiRequest("/api/what-if", "POST", { movetime_ms: mt, use_resonance: useRes });
    setReportText(data.report);
    showToast("What-If 比較レポートを生成しました");
  } catch (err) {
    showToast(`What-Ifエラー: ${err.message}`, 4000);
  } finally {
    setBusy(uiState, false);
  }
}

async function runReview() {
  if (uiState.busy) return;
  try {
    setBusy(uiState, true, "1局感想戦を実行中...", "btn-review", "感想戦中...");
    const mt = Number($("movetime-select").value) || 400;
    const data = await apiRequest("/api/review", "POST", { top_n: 5, movetime_ms: mt });
    uiState.activePvTrack = null;
    setReportText(data.report);
    applyAppState(data.state);
    switchLeftTab("highlights");
    showToast(`1局感想戦が完了しました (抽出 ${data.highlights.length} 分岐)`);
  } catch (err) {
    showToast(`感想戦エラー: ${err.message}`, 4000);
  } finally {
    setBusy(uiState, false);
  }
}

function readFileAsBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const res = String(reader.result || "");
      const idx = res.indexOf(",");
      resolve(idx >= 0 ? res.slice(idx + 1) : res);
    };
    reader.onerror = () => reject(new Error("ファイルの読み込みに失敗しました"));
    reader.readAsDataURL(file);
  });
}

async function handleKifFile(file) {
  try {
    setBusy(uiState, true, `KIF読込中: ${file.name}`);
    const b64 = await readFileAsBase64(file);
    const data = await apiRequest("/api/load-kif", "POST", { kif_base64: b64 });
    clearPinnedState();
    uiState.arrows = [];
    applyAppState(data);
    showToast(`KIFを読み込みました (${data.mainline_max_ply}手)`);
  } catch (err) {
    showToast(`KIF読込エラー: ${err.message}`, 4000);
  } finally {
    setBusy(uiState, false);
  }
}

function bindEvents() {
  document.querySelectorAll(".tab-btn").forEach((btn) =>
    btn.addEventListener("click", () => switchLeftTab(btn.dataset.tab))
  );
  document.querySelectorAll(".right-tab-btn").forEach((btn) =>
    btn.addEventListener("click", () => switchRightTab(btn.dataset.rtab))
  );

  $("btn-prom-yes").addEventListener("click", () => {
    if (uiState.pendingPromote) {
      const usi = uiState.pendingPromote.yesUsi;
      clearSelection(uiState);
      submitMove(usi);
    }
  });
  $("btn-prom-no").addEventListener("click", () => {
    if (uiState.pendingPromote) {
      const usi = uiState.pendingPromote.noUsi;
      clearSelection(uiState);
      submitMove(usi);
    }
  });

  $("btn-first").addEventListener("click", () => navigate({ action: "first" }));
  $("btn-prev").addEventListener("click", () => navigate({ action: "prev" }));
  $("btn-next").addEventListener("click", () => navigate({ action: "next" }));
  $("btn-last").addEventListener("click", () => navigate({ action: "last" }));
  $("btn-back-mainline").addEventListener("click", () => navigate({ action: "mainline" }));
  $("ply-slider").addEventListener("input", (e) => {
    $("ply-display").textContent = `${e.target.value}手目`;
  });
  $("ply-slider").addEventListener("change", (e) => navigate({ ply: Number(e.target.value) }));

  document.addEventListener("keydown", (e) => {
    if (["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName)) return;
    if (e.key === "ArrowLeft") navigate({ action: "prev" });
    else if (e.key === "ArrowRight") navigate({ action: "next" });
    else if (e.key === "Home") navigate({ action: "first" });
    else if (e.key === "End") navigate({ action: "last" });
  });

  $("btn-analyze").addEventListener("click", runAnalyze);
  $("btn-what-if").addEventListener("click", runWhatIf);
  $("btn-review").addEventListener("click", runReview);
  $("chk-arrows").addEventListener("change", () => renderArrows(uiState));

  $("btn-flip").addEventListener("click", () => {
    uiState.flipped = !uiState.flipped;
    renderBoard(uiState, onCellClick);
  });
  $("btn-reset").addEventListener("click", async () => {
    const data = await apiRequest("/api/reset", "POST", {});
    clearPinnedState();
    uiState.arrows = [];
    applyAppState(data);
    showToast("初期局面にリセットしました");
  });

  $("kif-file-input").addEventListener("change", (e) => {
    const file = e.target.files?.[0];
    if (file) handleKifFile(file);
    e.target.value = "";
  });
  const dz = $("drop-zone");
  dz.addEventListener("dragover", (e) => {
    e.preventDefault();
    dz.classList.add("drag-over");
  });
  dz.addEventListener("dragleave", () => dz.classList.remove("drag-over"));
  dz.addEventListener("drop", (e) => {
    e.preventDefault();
    dz.classList.remove("drag-over");
    const file = e.dataTransfer?.files?.[0];
    if (file) handleKifFile(file);
  });

  document.querySelectorAll(".modal-close").forEach((btn) =>
    btn.addEventListener("click", () => btn.closest(".modal").classList.add("hidden"))
  );

  $("btn-kif-paste").addEventListener("click", () => $("modal-kif").classList.remove("hidden"));
  $("btn-kif-load-submit").addEventListener("click", async () => {
    const text = $("kif-paste-area").value;
    try {
      const data = await apiRequest("/api/load-kif", "POST", { kif_text: text });
      clearPinnedState();
      uiState.arrows = [];
      applyAppState(data);
      $("modal-kif").classList.add("hidden");
      showToast(`KIFを読み込みました (${data.mainline_max_ply}手)`);
    } catch (err) {
      showToast(err.message, 4000);
    }
  });

  $("btn-sfen-modal").addEventListener("click", () => {
    if (uiState.app) $("sfen-input").value = uiState.app.board_state.sfen;
    $("modal-sfen").classList.remove("hidden");
  });
  $("btn-sfen-load").addEventListener("click", async () => {
    try {
      const data = await apiRequest("/api/reset", "POST", { sfen: $("sfen-input").value.trim() });
      clearPinnedState();
      uiState.arrows = [];
      applyAppState(data);
      $("modal-sfen").classList.add("hidden");
      showToast("SFEN局面を読み込みました");
    } catch (err) {
      showToast(err.message, 4000);
    }
  });
  $("btn-sfen-copy").addEventListener("click", async () => {
    await navigator.clipboard.writeText($("sfen-input").value);
    showToast("SFENをコピーしました");
  });

  $("btn-engine-modal").addEventListener("click", () => {
    const eng = uiState.app?.engine || {};
    $("eng-path").value = eng.engine_path && eng.engine_path !== "(injected)" ? eng.engine_path : "";
    $("eng-threads").value = String(eng.threads || 4);
    $("eng-hash").value = String(eng.hash_mb || 256);
    $("eng-fv").value = eng.fv_scale !== null && eng.fv_scale !== undefined ? String(eng.fv_scale) : "";
    $("eng-modal-msg").textContent = eng.last_error || "";
    $("modal-engine").classList.remove("hidden");
  });
  $("btn-eng-apply").addEventListener("click", async () => {
    $("eng-modal-msg").textContent = "接続テスト中...";
    try {
      const status = await apiRequest("/api/engine/config", "POST", {
        engine_path: $("eng-path").value.trim(),
        threads: Number($("eng-threads").value) || 4,
        hash_mb: Number($("eng-hash").value) || 256,
        fv_scale: $("eng-fv").value.trim() === "" ? null : Number($("eng-fv").value),
        save_local: $("eng-save-local").checked,
      });
      uiState.app.engine = status;
      applyAppState(uiState.app);
      $("modal-engine").classList.add("hidden");
      showToast(status.connected ? `USI接続成功: ${status.engine_name}` : "USI設定をクリアしました");
    } catch (err) {
      $("eng-modal-msg").textContent = err.message;
    }
  });

  $("btn-chat-send").addEventListener("click", () => sendChat(uiState, null, playSequence, navigate));
  $("btn-chat-cancel").addEventListener("click", () => cancelChat(uiState));
  $("chat-input").addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key === "Enter") sendChat(uiState, null, playSequence, navigate);
  });
  $("btn-chat-clear").addEventListener("click", () => {
    uiState.chatHistory = [];
    $("chat-messages").textContent = "";
    appendChatBubble("assistant", "チャット履歴をクリアしました。");
  });
  document.querySelectorAll(".chip").forEach((chip) =>
    chip.addEventListener("click", () => sendChat(uiState, chip.dataset.prompt, playSequence, navigate))
  );
  $("llm-provider").addEventListener("change", () => {
    syncModelPlaceholder(uiState);
    saveLlmPrefs();
  });
  $("chk-web-search-col").addEventListener("change", saveLlmPrefs);
  $("chk-autonomous").addEventListener("change", saveLlmPrefs);

  $("btn-copy-report").addEventListener("click", () => copyRawReport(uiState, setReportText));
  $("btn-copy-with-prompt").addEventListener("click", () => copyWebPromptReport(uiState, setReportText));

  $("btn-terms-modal").addEventListener("click", () => openTermsModal(false));
  $("btn-terms-accept").addEventListener("click", () => {
    try {
      localStorage.setItem(TERMS_ACCEPTED_KEY, "1");
    } catch (_) {
      // ignore storage errors
    }
    $("modal-terms").classList.add("hidden");
  });
  $("btn-terms-close").addEventListener("click", () => $("modal-terms").classList.add("hidden"));
}

function openTermsModal(firstRun) {
  const acceptBtn = $("btn-terms-accept");
  const closeBtn = $("btn-terms-close");
  if (firstRun) {
    acceptBtn.classList.remove("hidden");
    closeBtn.classList.add("hidden");
  } else {
    acceptBtn.classList.add("hidden");
    closeBtn.classList.remove("hidden");
  }
  $("modal-terms").classList.remove("hidden");
}

function checkFirstRunTerms() {
  let accepted = false;
  try {
    accepted = localStorage.getItem(TERMS_ACCEPTED_KEY) === "1";
  } catch (_) {
    accepted = false;
  }
  if (!accepted) {
    openTermsModal(true);
  }
}

async function init() {
  loadLlmPrefs();
  syncModelPlaceholder(uiState);
  bindEvents();
  checkFirstRunTerms();
  try {
    const data = await apiRequest("/api/state", "GET");
    applyAppState(data);
  } catch (err) {
    uiState.serverOffline = true;
    updateEngineBadge(uiState, null);
    setStatus("サーバー未接続", "error");
    showToast(`初期化エラー: ${err.message}`, 5000);
  }
  setInterval(() => pollHealth(uiState, applyAppState), 5000);
}

init();
