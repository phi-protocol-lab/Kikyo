// coach_gui/static/js/analysis_view.js
// 評価値バー・SVG推移グラフ・分岐ツリー・MultiPV候補手・1局ハイライト描画

import { $, apiRequest, showToast } from "./api.js";
import { renderArrows } from "./board_view.js";

export function scoreToWinratePct(scoreCp) {
  if (scoreCp >= 29000) return 100;
  if (scoreCp <= -29000) return 0;
  const clamped = Math.max(-10000, Math.min(10000, Number(scoreCp) || 0));
  return Math.round((1 / (1 + Math.exp(-clamped / 600))) * 100);
}

export function classifyAdvantageLabel(scoreCp) {
  const absSc = Math.abs(scoreCp);
  if (absSc <= 100) return "互角";
  const side = scoreCp > 0 ? "▲先手" : "△後手";
  if (absSc >= 2000) return `${side}勝勢`;
  if (absSc >= 600) return `${side}優勢`;
  return `${side}有利`;
}

export function renderEvalBar(uiState) {
  const app = uiState.app;
  if (!app) return;
  const curNode = app.nodes[app.current_id];
  const score = curNode ? curNode.effective_score_cp : null;
  const ev = curNode ? curNode.engine_eval : null;

  let pct = 50;
  let label = "評価値なし";
  if (score !== null && score !== undefined) {
    pct = scoreToWinratePct(score);
    const adv = classifyAdvantageLabel(score);
    const hasUsi = !!(ev && ev.score_text && ev.score_text !== "不明");
    const scoreDisp = hasUsi ? ev.score_text : (score >= 0 ? `+${score}` : `${score}`);
    const srcTag = hasUsi ? `USI d=${ev.depth}` : "KIF";
    label = `${adv} (${scoreDisp} | ${srcTag})`;
  }
  $("eval-bar-fill").style.width = `${pct}%`;
  $("eval-score-text").textContent = label;
  $("eval-sente-label").textContent = score !== null && score !== undefined ? `▲先手 ${pct}%` : "▲先手";
  $("eval-gote-label").textContent = score !== null && score !== undefined ? `${100 - pct}% △後手` : "△後手";
}

export function renderEvalGraph(uiState, onNavigate) {
  const app = uiState.app;
  const svg = $("eval-graph-svg");
  svg.textContent = "";
  if (!app) return;

  const ns = "http://www.w3.org/2000/svg";
  const W = 600;
  const H = 150;
  const midY = H / 2;

  const midLine = document.createElementNS(ns, "line");
  midLine.setAttribute("x1", "0");
  midLine.setAttribute("y1", String(midY));
  midLine.setAttribute("x2", String(W));
  midLine.setAttribute("y2", String(midY));
  midLine.setAttribute("stroke", "#475569");
  midLine.setAttribute("stroke-dasharray", "4 4");
  svg.appendChild(midLine);

  const series = app.eval_series || [];
  if (series.length < 2) return;

  const maxIdx = Math.max(1, series.length - 1);
  const pts = [];
  series.forEach((pt, idx) => {
    if (pt.score_cp === null || pt.score_cp === undefined) return;
    const x = (idx / maxIdx) * (W - 20) + 10;
    const clamped = Math.max(-2000, Math.min(2000, pt.score_cp));
    const y = midY - (clamped / 2000) * (midY - 12);
    pts.push({ x, y, pt });
  });

  if (pts.length >= 2) {
    const poly = document.createElementNS(ns, "polyline");
    poly.setAttribute("fill", "none");
    poly.setAttribute("stroke", "#60a5fa");
    poly.setAttribute("stroke-width", "2.2");
    poly.setAttribute("points", pts.map((p) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(" "));
    svg.appendChild(poly);
  }

  pts.forEach(({ x, y, pt }) => {
    const isCur = pt.node_id === app.current_id;
    const c = document.createElementNS(ns, "circle");
    c.setAttribute("cx", x.toFixed(1));
    c.setAttribute("cy", y.toFixed(1));
    c.setAttribute("r", isCur ? "5.5" : pt.is_blunder ? "4" : "2.5");
    c.setAttribute("fill", isCur ? "#facc15" : pt.is_blunder ? "#ef4444" : "#93c5fd");
    c.style.cursor = "pointer";
    const title = document.createElementNS(ns, "title");
    title.textContent = `${pt.ply}手目 ${pt.move_jp} (${pt.score_cp >= 0 ? "+" : ""}${pt.score_cp})`;
    c.appendChild(title);
    c.addEventListener("click", () => onNavigate({ node_id: pt.node_id }));
    svg.appendChild(c);
  });
}

export function renderBranchTree(uiState, { onNavigate, onApplyState }) {
  const app = uiState.app;
  const container = $("branch-tree-view");
  container.textContent = "";
  if (!app) return;

  function walk(nodeId, depth, isBranchHead) {
    const node = app.nodes[nodeId];
    if (!node) return;
    const row = document.createElement("div");
    row.className = "tree-row";
    if (nodeId === app.current_id) row.classList.add("active");
    if (!node.is_mainline) row.classList.add("variation");
    const cappedDepth = Math.min(depth, 5);
    row.style.paddingLeft = `${6 + cappedDepth * 14}px`;

    const prefix = isBranchHead ? "↳ " : "";
    const label = node.ply === 0 ? "0. 開始局面" : `${prefix}${node.ply}. ${node.move_jp || node.move_usi}`;
    const score = node.effective_score_cp !== null && node.effective_score_cp !== undefined
      ? ` [${node.effective_score_cp >= 0 ? "+" : ""}${node.effective_score_cp}]`
      : "";
    const span = document.createElement("span");
    span.textContent = label + score;
    span.title = label + score;
    row.appendChild(span);

    if (!node.is_mainline && nodeId !== app.root_id) {
      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "tree-del-btn";
      delBtn.textContent = "削除";
      delBtn.addEventListener("click", async (e) => {
        e.stopPropagation();
        try {
          const data = await apiRequest("/api/branch/delete", "POST", { node_id: nodeId });
          onApplyState(data);
        } catch (err) {
          showToast(err.message);
        }
      });
      row.appendChild(delBtn);
    }

    row.addEventListener("click", () => onNavigate({ node_id: nodeId }));
    container.appendChild(row);

    const children = node.children_ids || [];
    if (node.is_mainline) {
      const variations = children.filter((cid) => !app.nodes[cid]?.is_mainline);
      const mainChildren = children.filter((cid) => app.nodes[cid]?.is_mainline);
      variations.forEach((cid) => walk(cid, depth + 1, true));
      mainChildren.forEach((cid) => walk(cid, depth, false));
    } else if (children.length > 0) {
      // 変化内の再分岐(2本目以降)のみ depth+1、主継続線(1本目)は同一 depth で真っ直ぐ継続
      children.slice(1).forEach((cid) => walk(cid, depth + 1, true));
      walk(children[0], depth, false);
    }
  }

  walk(app.root_id, 0, false);
  const activeRow = container.querySelector(".tree-row.active");
  if (activeRow) {
    const rowTop = activeRow.offsetTop;
    const rowBottom = rowTop + activeRow.offsetHeight;
    if (rowTop < container.scrollTop) {
      container.scrollTop = rowTop;
    } else if (rowBottom > container.scrollTop + container.clientHeight) {
      container.scrollTop = rowBottom - container.clientHeight;
    }
  }
}

function findAncestorWithEval(app, startNodeId, preferredBaseId) {
  const startNode = app.nodes[startNodeId];
  if (!startNode) return null;

  // 本譜上にいるときは直前1手前(parent_id)のみ参照し、数十手前の古い本譜解析を引きずらない
  if (startNode.is_mainline) {
    const parentId = startNode.parent_id;
    const parentNode = parentId ? app.nodes[parentId] : null;
    const pcands = parentNode && parentNode.engine_eval ? parentNode.engine_eval.candidates || [] : [];
    if (pcands.length) {
      return { baseNodeId: parentId, ply: parentNode.ply, candidates: pcands };
    }
    return null;
  }

  // 変化手順上にいるときは分岐元まで親を遡って基準解析を固定表示する
  let curId = startNode.parent_id;
  const visited = new Set([startNodeId]);
  while (curId && !visited.has(curId)) {
    visited.add(curId);
    const node = app.nodes[curId];
    if (!node) break;
    const cands = node.engine_eval && node.engine_eval.candidates ? node.engine_eval.candidates : [];
    if (cands.length) {
      return { baseNodeId: curId, ply: node.ply, candidates: cands };
    }
    if (preferredBaseId && curId === preferredBaseId) {
      break;
    }
    curId = node.parent_id;
  }
  return null;
}

export function renderCandidates(
  uiState,
  { onSubmitMove, onPlaySequence, onNavigate, onReanalyze, onClearPvTrack }
) {
  const app = uiState.app;
  const container = $("candidates-list");
  const pinBadge = $("pin-eval-badge");
  const jumpBaseBtn = $("btn-pin-jump-base");
  const reanalyzeBtn = $("btn-pin-reanalyze");
  const pvBar = $("pv-step-bar");
  const pvTitle = $("pv-step-title");
  const pvProgress = $("pv-step-progress");
  const pvChips = $("pv-step-chips");
  container.textContent = "";
  if (!app) return;

  // 1. 追跡中PVステップバーの描画
  const track = uiState.activePvTrack;
  const validTrackIds = track && Array.isArray(track.nodeIds)
    ? track.nodeIds.filter((nid) => !!app.nodes[nid])
    : [];
  if (validTrackIds.length >= 2) {
    pvBar.classList.remove("hidden");
    pvTitle.textContent = track.title || "追跡中の読み筋";
    const curTrackIdx = validTrackIds.indexOf(app.current_id);
    pvProgress.textContent = curTrackIdx >= 0
      ? `${curTrackIdx} / ${validTrackIds.length - 1}手`
      : `全${validTrackIds.length - 1}手`;
    pvChips.textContent = "";
    validTrackIds.forEach((nid, idx) => {
      const n = app.nodes[nid];
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = "pv-chip" + (nid === app.current_id ? " active" : "");
      chip.textContent = idx === 0
        ? `基準${n.ply}`
        : `${n.ply}.${(n.move_jp || n.move_usi || "").replace(/\[[^\]]+\]/g, "")}`;
      chip.title = idx === 0 ? `${n.ply}手目 (基準局面)` : `${n.ply}手目 ${n.move_jp || n.move_usi}`;
      chip.addEventListener("click", () => onNavigate && onNavigate({ node_id: nid }));
      pvChips.appendChild(chip);
    });
  } else {
    pvBar.classList.add("hidden");
  }

  // 2. MultiPV 候補手の解決（現在ノード → なければ祖先の基準解析を自動ピン留め表示）
  const curNode = app.nodes[app.current_id];
  const ownCands = curNode && curNode.engine_eval ? curNode.engine_eval.candidates || [] : [];
  let displayCands = ownCands;
  let pinnedFrom = null;

  if (ownCands.length) {
    uiState.pinnedEval = { baseNodeId: app.current_id, ply: curNode.ply, candidates: ownCands };
  } else {
    const ancestor = findAncestorWithEval(app, app.current_id, uiState.pinnedEval?.baseNodeId);
    if (ancestor) {
      displayCands = ancestor.candidates;
      pinnedFrom = ancestor;
      uiState.pinnedEval = ancestor;
    } else if (
      uiState.pinnedEval
      && app.nodes[uiState.pinnedEval.baseNodeId]
      && validTrackIds.includes(app.current_id)
    ) {
      displayCands = uiState.pinnedEval.candidates || [];
      pinnedFrom = uiState.pinnedEval;
    }
  }

  if (pinnedFrom) {
    pinBadge.textContent = `📌 ${pinnedFrom.ply}手目基準を表示中`;
    pinBadge.classList.remove("hidden");
    jumpBaseBtn.classList.remove("hidden");
    reanalyzeBtn.classList.remove("hidden");
    jumpBaseBtn.onclick = () => onNavigate && onNavigate({ node_id: pinnedFrom.baseNodeId });
    reanalyzeBtn.onclick = () => onReanalyze && onReanalyze();
  } else {
    pinBadge.classList.add("hidden");
    jumpBaseBtn.classList.add("hidden");
    reanalyzeBtn.classList.add("hidden");
  }

  const clearBtn = $("btn-pv-track-clear");
  if (clearBtn) {
    clearBtn.onclick = () => onClearPvTrack && onClearPvTrack();
  }

  if (!displayCands.length) {
    const note = document.createElement("div");
    note.className = "empty-note";
    note.textContent = "「局面解析」を押すと上位候補手と読み筋(PV)を表示します。";
    container.appendChild(note);
    return;
  }

  const actionBaseId = pinnedFrom ? pinnedFrom.baseNodeId : app.current_id;

  displayCands.forEach((c) => {
    const rankClass = ((Math.max(1, Number(c.rank) || 1) - 1) % 3) + 1;
    const item = document.createElement("div");
    item.className = `cand-item rank-${rankClass}`;

    const head = document.createElement("div");
    head.className = "cand-head";

    const rank = document.createElement("span");
    rank.className = `cand-rank rank-${rankClass}`;
    rank.textContent = `#${c.rank}`;
    const mv = document.createElement("span");
    mv.textContent = c.jp;
    const sc = document.createElement("span");
    sc.className = "cand-score";
    sc.textContent = c.score_text;

    const tryBtn = document.createElement("button");
    tryBtn.type = "button";
    tryBtn.className = "btn btn-secondary btn-xs";
    tryBtn.style.marginLeft = "auto";
    tryBtn.textContent = "1手指す";
    tryBtn.addEventListener("click", async () => {
      if (pinnedFrom && onNavigate) {
        await onNavigate({ node_id: pinnedFrom.baseNodeId });
      }
      onSubmitMove(c.usi);
    });

    const pvBtn = document.createElement("button");
    pvBtn.type = "button";
    pvBtn.className = "btn btn-secondary btn-xs";
    pvBtn.textContent = "読み筋を並べる";
    pvBtn.addEventListener("click", () =>
      onPlaySequence(c.pv_usi || [c.usi], actionBaseId, {
        title: `候補#${c.rank} ${c.jp}`,
        firstArrow: c.dst ? c : null,
      })
    );

    head.append(rank, mv, sc, tryBtn, pvBtn);
    const pv = document.createElement("div");
    pv.className = "cand-pv";
    pv.textContent = (c.pv_jp || []).join(" → ");

    item.append(head, pv);
    container.appendChild(item);
  });
}

export function renderHighlights(uiState, { onNavigate, onPlaySequence }) {
  const app = uiState.app;
  const container = $("highlights-list");
  const list = (app && app.highlights) || [];
  $("hl-count").textContent = String(list.length);
  container.textContent = "";

  if (!list.length) {
    const note = document.createElement("div");
    note.className = "empty-note";
    note.textContent = "KIFを読み込んで「1局感想戦 (Review)」を押すと、勝敗を分けた急変ポイント TOP N を抽出します。";
    container.appendChild(note);
    return;
  }

  list.forEach((hl) => {
    const card = document.createElement("div");
    card.className = "hl-card";
    const top = document.createElement("div");
    top.className = "hl-top";
    const left = document.createElement("span");
    left.textContent = `${hl.ply}手目 (${hl.turn_jp}) ${hl.verdict}`;
    const right = document.createElement("span");
    right.textContent = hl.winrate_drop_pct !== undefined
      ? `Δ勝率 ${hl.winrate_drop_pct}% / Δ${hl.gap_cp} cp`
      : `Δ${hl.gap_cp} cp`;
    top.append(left, right);

    const body = document.createElement("div");
    body.textContent = `本譜: ${hl.played_jp} (${hl.played_score}) / 推奨: ${hl.best_jp} (${hl.best_score})`;

    const actions = document.createElement("div");
    actions.style.marginTop = "4px";
    actions.style.display = "flex";
    actions.style.gap = "6px";
    if (hl.best_pv_usi && hl.best_pv_usi.length) {
      const pvBtn = document.createElement("button");
      pvBtn.type = "button";
      pvBtn.className = "btn btn-secondary btn-xs";
      pvBtn.textContent = "推奨PVを盤面で並べる";
      pvBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        onPlaySequence(hl.best_pv_usi, hl.base_node_id, {
          title: `${hl.ply}手目 推奨PV (${hl.best_jp})`,
          firstArrow: hl.best_arrow
            ? {
                rank: 1,
                src: hl.best_arrow.src,
                dst: hl.best_arrow.dst,
                usi: hl.best_arrow.usi,
                jp: hl.best_arrow.jp,
              }
            : null,
        });
      });
      actions.appendChild(pvBtn);
    }

    card.append(top, body, actions);
    card.addEventListener("click", async () => {
      await onNavigate({ node_id: hl.base_node_id });
      if (hl.best_arrow) {
        uiState.arrows = [{
          rank: 1,
          src: hl.best_arrow.src,
          dst: hl.best_arrow.dst,
          usi: hl.best_arrow.usi,
          jp: hl.best_arrow.jp,
        }];
        renderArrows(uiState);
      }
    });
    container.appendChild(card);
  });
}
