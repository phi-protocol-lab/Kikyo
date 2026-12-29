// coach_gui/static/js/board_view.js
// 将棋盤・持ち駒・SVG推奨手矢印の描画と盤面クリック操作

import { $ } from "./api.js";

const KANJI_RANKS = ["一", "二", "三", "四", "五", "六", "七", "八", "九"];

export function sqToViewPos(uiState, col, row) {
  if (!uiState.flipped) {
    return { x: 9 - col, y: row - 1 };
  }
  return { x: col - 1, y: 9 - row };
}

export function clearSelection(uiState) {
  uiState.selectedSq = null;
  uiState.selectedDrop = null;
  uiState.pendingPromote = null;
  $("promote-popup").classList.add("hidden");
}

function getLegalTargetsForSelection(uiState) {
  if (!uiState.app) return new Set();
  const legals = uiState.app.board_state.legals || [];
  const targets = new Set();
  for (const m of legals) {
    if (uiState.selectedDrop && m.is_drop && m.piece_kind === uiState.selectedDrop) {
      targets.add(`${m.dst[0]},${m.dst[1]}`);
    } else if (
      uiState.selectedSq &&
      !m.is_drop &&
      m.src &&
      m.src[0] === uiState.selectedSq[0] &&
      m.src[1] === uiState.selectedSq[1]
    ) {
      targets.add(`${m.dst[0]},${m.dst[1]}`);
    }
  }
  return targets;
}

export function renderArrows(uiState) {
  const svg = $("arrow-overlay");
  svg.textContent = "";
  if (!$("chk-arrows").checked || !uiState.arrows.length) return;

  const ns = "http://www.w3.org/2000/svg";
  const defs = document.createElementNS(ns, "defs");
  const colors = ["#2563eb", "#16a34a", "#d97706"];

  colors.forEach((col, i) => {
    const marker = document.createElementNS(ns, "marker");
    marker.setAttribute("id", `arrowhead-${i}`);
    marker.setAttribute("markerWidth", "6");
    marker.setAttribute("markerHeight", "6");
    marker.setAttribute("refX", "4.5");
    marker.setAttribute("refY", "3");
    marker.setAttribute("orient", "auto");
    const poly = document.createElementNS(ns, "polygon");
    poly.setAttribute("points", "0 0, 6 3, 0 6");
    poly.setAttribute("fill", col);
    marker.appendChild(poly);
    defs.appendChild(marker);
  });
  svg.appendChild(defs);

  uiState.arrows.slice(0, 3).forEach((arr, idx) => {
    const color = colors[idx % colors.length];
    const dst = sqToViewPos(uiState, arr.dst[0], arr.dst[1]);
    const x2 = dst.x * 100 + 50;
    const y2 = dst.y * 100 + 50;

    if (arr.src) {
      const src = sqToViewPos(uiState, arr.src[0], arr.src[1]);
      const x1 = src.x * 100 + 50;
      const y1 = src.y * 100 + 50;
      const line = document.createElementNS(ns, "line");
      line.setAttribute("x1", String(x1));
      line.setAttribute("y1", String(y1));
      line.setAttribute("x2", String(x2));
      line.setAttribute("y2", String(y2));
      line.setAttribute("stroke", color);
      line.setAttribute("stroke-width", idx === 0 ? "14" : "9");
      line.setAttribute("stroke-opacity", idx === 0 ? "0.78" : "0.5");
      line.setAttribute("marker-end", `url(#arrowhead-${idx % colors.length})`);
      svg.appendChild(line);
    } else {
      const circle = document.createElementNS(ns, "circle");
      circle.setAttribute("cx", String(x2));
      circle.setAttribute("cy", String(y2));
      circle.setAttribute("r", "34");
      circle.setAttribute("fill", "none");
      circle.setAttribute("stroke", color);
      circle.setAttribute("stroke-width", "10");
      circle.setAttribute("stroke-opacity", "0.75");
      svg.appendChild(circle);
    }
  });
}

function renderHandList(uiState, container, items, side, currentTurn, onBoardRedraw) {
  container.textContent = "";
  if (!items.length) {
    const sp = document.createElement("span");
    sp.className = "hand-empty";
    sp.textContent = "なし";
    container.appendChild(sp);
    return;
  }
  for (const item of items) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "hand-piece-btn";
    btn.textContent = item.count > 1 ? `${item.kanji}×${item.count}` : item.kanji;
    if (side === currentTurn && uiState.selectedDrop === item.kind) {
      btn.classList.add("selected");
    }
    btn.disabled = side !== currentTurn;
    btn.addEventListener("click", () => {
      if (uiState.selectedDrop === item.kind) {
        clearSelection(uiState);
      } else {
        clearSelection(uiState);
        uiState.selectedDrop = item.kind;
      }
      onBoardRedraw();
    });
    container.appendChild(btn);
  }
}

export function renderHands(uiState, bs, onBoardRedraw) {
  const topSide = uiState.flipped ? "Sente" : "Gote";
  const botSide = uiState.flipped ? "Gote" : "Sente";
  $("hand-top-title").textContent = topSide === "Sente" ? "▲ 先手 持駒" : "△ 後手 持駒";
  $("hand-bottom-title").textContent = botSide === "Sente" ? "▲ 先手 持駒" : "△ 後手 持駒";

  renderHandList(uiState, $("hand-top-pieces"), bs.hands[topSide] || [], topSide, bs.turn, onBoardRedraw);
  renderHandList(uiState, $("hand-bottom-pieces"), bs.hands[botSide] || [], botSide, bs.turn, onBoardRedraw);
}

export function renderBoard(uiState, onCellClickHandler) {
  const app = uiState.app;
  if (!app) return;
  const bs = app.board_state;

  const fileLabels = $("file-labels");
  fileLabels.textContent = "";
  for (let x = 0; x < 9; x++) {
    const col = uiState.flipped ? x + 1 : 9 - x;
    const d = document.createElement("div");
    d.textContent = String(col);
    fileLabels.appendChild(d);
  }
  const rankLabels = $("rank-labels");
  rankLabels.textContent = "";
  for (let y = 0; y < 9; y++) {
    const row = uiState.flipped ? 9 - y : y + 1;
    const d = document.createElement("div");
    d.textContent = KANJI_RANKS[row - 1];
    rankLabels.appendChild(d);
  }

  const legalTargets = getLegalTargetsForSelection(uiState);
  const boardEl = $("shogi-board");
  boardEl.textContent = "";

  for (let y = 0; y < 9; y++) {
    for (let x = 0; x < 9; x++) {
      const col = uiState.flipped ? x + 1 : 9 - x;
      const row = uiState.flipped ? 9 - y : y + 1;
      const cell = document.createElement("div");
      cell.className = "cell";
      cell.dataset.col = String(col);
      cell.dataset.row = String(row);

      if (bs.last_dest && bs.last_dest[0] === col && bs.last_dest[1] === row) {
        cell.classList.add("last-move");
      }
      if (uiState.selectedSq && uiState.selectedSq[0] === col && uiState.selectedSq[1] === row) {
        cell.classList.add("selected");
      }
      if (legalTargets.has(`${col},${row}`)) {
        cell.classList.add("legal-target");
      }

      const piece = bs.board[`${col}${row}`];
      if (piece) {
        if (bs.in_check && piece.kind === "OU" && piece.owner === bs.turn) {
          cell.classList.add("in-check");
        }
        const span = document.createElement("span");
        span.className = "piece";
        span.textContent = piece.kanji;
        if (piece.promoted) span.classList.add("promoted");
        if (piece.kanji.length >= 2) span.classList.add("two-char");
        const isTopOwner = uiState.flipped ? piece.owner === "Sente" : piece.owner === "Gote";
        if (isTopOwner) span.classList.add("gote-rot");
        cell.appendChild(span);
      }

      cell.addEventListener("click", () => onCellClickHandler(col, row));
      boardEl.appendChild(cell);
    }
  }

  renderHands(uiState, bs, () => renderBoard(uiState, onCellClickHandler));
  renderArrows(uiState);
}

export async function handleCellClick(uiState, col, row, { onSubmitMove, onRedraw }) {
  if (!uiState.app || uiState.busy) return;
  const bs = uiState.app.board_state;
  const legals = bs.legals || [];

  if (uiState.selectedDrop) {
    const match = legals.find(
      (m) => m.is_drop && m.piece_kind === uiState.selectedDrop && m.dst[0] === col && m.dst[1] === row
    );
    if (match) {
      clearSelection(uiState);
      await onSubmitMove(match.usi);
      return;
    }
  }

  if (uiState.selectedSq) {
    const [sc, sr] = uiState.selectedSq;
    const matches = legals.filter(
      (m) => !m.is_drop && m.src && m.src[0] === sc && m.src[1] === sr && m.dst[0] === col && m.dst[1] === row
    );
    if (matches.length === 1) {
      clearSelection(uiState);
      await onSubmitMove(matches[0].usi);
      return;
    }
    if (matches.length === 2) {
      const prom = matches.find((m) => m.is_promote);
      const nonProm = matches.find((m) => !m.is_promote);
      uiState.pendingPromote = { yesUsi: prom.usi, noUsi: nonProm.usi };
      $("promote-popup").classList.remove("hidden");
      return;
    }
  }

  const piece = bs.board[`${col}${row}`];
  if (piece && piece.owner === bs.turn) {
    clearSelection(uiState);
    uiState.selectedSq = [col, row];
    onRedraw();
    return;
  }

  clearSelection(uiState);
  onRedraw();
}
