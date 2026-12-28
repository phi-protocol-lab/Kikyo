// coach_gui/static/js/markdown.js
// XSSゼロのDOM構築型Markdownレンダラー

export function appendCodeOnly(parent, text) {
  const codeRe = /(`[^`]+`)/g;
  let lastIdx = 0;
  let match;
  while ((match = codeRe.exec(text)) !== null) {
    if (match.index > lastIdx) {
      parent.appendChild(document.createTextNode(text.slice(lastIdx, match.index)));
    }
    const code = document.createElement("code");
    code.textContent = match[0].slice(1, -1);
    parent.appendChild(code);
    lastIdx = codeRe.lastIndex;
  }
  if (lastIdx < text.length) {
    parent.appendChild(document.createTextNode(text.slice(lastIdx)));
  }
}

export function appendInlineMarkdown(parent, text) {
  const tokenRe = /(\*\*(?:(?!\*\*).)+\*\*|`[^`]+`)/g;
  let lastIdx = 0;
  let match;
  while ((match = tokenRe.exec(text)) !== null) {
    if (match.index > lastIdx) {
      parent.appendChild(document.createTextNode(text.slice(lastIdx, match.index)));
    }
    const tok = match[0];
    if (tok.startsWith("**") && tok.endsWith("**")) {
      const strong = document.createElement("strong");
      appendCodeOnly(strong, tok.slice(2, -2));
      parent.appendChild(strong);
    } else if (tok.startsWith("`") && tok.endsWith("`")) {
      const code = document.createElement("code");
      code.textContent = tok.slice(1, -1);
      parent.appendChild(code);
    }
    lastIdx = tokenRe.lastIndex;
  }
  if (lastIdx < text.length) {
    parent.appendChild(document.createTextNode(text.slice(lastIdx)));
  }
}

export function renderMarkdownToElement(container, text) {
  container.textContent = "";
  container.classList.add("chat-md");
  const lines = String(text || "").replace(/\r\n/g, "\n").split("\n");
  let i = 0;

  while (i < lines.length) {
    const raw = lines[i];
    const trimmed = raw.trim();

    if (!trimmed) {
      i++;
      continue;
    }

    if (/^(-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
      container.appendChild(document.createElement("hr"));
      i++;
      continue;
    }

    const hMatch = trimmed.match(/^(#{1,4})\s+(.+)$/);
    if (hMatch) {
      const tag = hMatch[1].length <= 3 ? "h3" : "h4";
      const h = document.createElement(tag);
      appendInlineMarkdown(h, hMatch[2]);
      container.appendChild(h);
      i++;
      continue;
    }

    if (
      trimmed.includes("|") &&
      i + 1 < lines.length &&
      /^\|?[\s:-]+\|[\s|:-]*$/.test(lines[i + 1].trim())
    ) {
      const parseRow = (ln) =>
        ln
          .trim()
          .replace(/^\|/, "")
          .replace(/\|$/, "")
          .split("|")
          .map((c) => c.trim());
      const table = document.createElement("table");
      const thead = document.createElement("thead");
      const htr = document.createElement("tr");
      parseRow(trimmed).forEach((cellText) => {
        const th = document.createElement("th");
        appendInlineMarkdown(th, cellText);
        htr.appendChild(th);
      });
      thead.appendChild(htr);
      table.appendChild(thead);

      const tbody = document.createElement("tbody");
      i += 2;
      while (i < lines.length && lines[i].trim().includes("|")) {
        const tr = document.createElement("tr");
        parseRow(lines[i]).forEach((cellText) => {
          const td = document.createElement("td");
          appendInlineMarkdown(td, cellText);
          tr.appendChild(td);
        });
        tbody.appendChild(tr);
        i++;
      }
      table.appendChild(tbody);
      container.appendChild(table);
      continue;
    }

    if (/^>\s?/.test(trimmed)) {
      const bq = document.createElement("blockquote");
      while (i < lines.length && /^>\s?/.test(lines[i].trim())) {
        const inner = lines[i].trim().replace(/^>\s?/, "").trim();
        if (inner) {
          const p = document.createElement("p");
          appendInlineMarkdown(p, inner);
          bq.appendChild(p);
        }
        i++;
      }
      if (bq.childNodes.length > 0) {
        container.appendChild(bq);
      }
      continue;
    }

    if (/^[-*•]\s+/.test(trimmed)) {
      const ul = document.createElement("ul");
      while (i < lines.length && /^[-*•]\s+/.test(lines[i].trim())) {
        const li = document.createElement("li");
        appendInlineMarkdown(li, lines[i].trim().replace(/^[-*•]\s+/, ""));
        ul.appendChild(li);
        i++;
      }
      container.appendChild(ul);
      continue;
    }

    if (/^\d+\.\s+/.test(trimmed)) {
      const ol = document.createElement("ol");
      while (i < lines.length && /^\d+\.\s+/.test(lines[i].trim())) {
        const li = document.createElement("li");
        appendInlineMarkdown(li, lines[i].trim().replace(/^\d+\.\s+/, ""));
        ol.appendChild(li);
        i++;
      }
      container.appendChild(ol);
      continue;
    }

    const p = document.createElement("p");
    appendInlineMarkdown(p, trimmed);
    container.appendChild(p);
    i++;
  }
}
