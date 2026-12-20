/* Markdown for the chat window, built out of DOM nodes.

   Nothing here touches innerHTML: every character of model output is a text
   node, so a message cannot become markup, a script or a same-origin POST.
   The page already made that promise for plain text; this file keeps it while
   still drawing headings, lists, tables, quotes and fenced code.

   Two entry points:
     MarkdownView.create(text)  -> { node, update(text) }  a blob with a copy button
     MarkdownView.render(node, text)                        markdown into an element
   `update` replaces the blob's contents, which is what the streaming answer
   uses: it re-renders its accumulated source on every delta.
*/
(() => {
  "use strict";

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  // -- clipboard ---------------------------------------------------------- //

  // The clipboard API needs a secure context, and this page is usually opened
  // over plain http on a LAN address. The textarea fallback works there, and
  // it is the same copy the browser performs for a normal selection.
  async function copyText(text) {
    const value = String(text == null ? "" : text);
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(value);
        return true;
      }
    } catch (err) {
      // Fall through: a denied permission still leaves the fallback.
    }
    const area = el("textarea");
    area.value = value;
    area.setAttribute("readonly", "");
    area.style.position = "fixed";
    area.style.top = "-1000px";
    area.style.opacity = "0";
    document.body.append(area);
    area.select();
    area.setSelectionRange(0, value.length);
    let ok = false;
    try {
      ok = document.execCommand("copy");
    } catch (err) {
      ok = false;
    }
    area.remove();
    return ok;
  }

  const RESET = { copy: "copy", code: "copy" };

  // One button, three states: ready, working and the two outcomes. `getText`
  // is a function so a blob that is still streaming copies what is on screen
  // now, not what it held when the button was made.
  function copyButton(getText, label, title) {
    const kind = label || "copy";
    const btn = el("button", "copy", RESET[kind] || kind);
    btn.type = "button";
    btn.title = title || "copy to clipboard";
    btn.addEventListener("click", async (event) => {
      event.preventDefault();
      event.stopPropagation();
      const text = typeof getText === "function" ? getText() : getText;
      btn.disabled = true;
      const ok = await copyText(text);
      btn.disabled = false;
      btn.textContent = ok ? "copied" : "failed";
      btn.classList.toggle("ok", ok);
      btn.classList.toggle("bad", !ok);
      clearTimeout(btn._timer);
      btn._timer = setTimeout(() => {
        btn.textContent = RESET[kind] || kind;
        btn.classList.remove("ok", "bad");
      }, 1400);
    });
    return btn;
  }

  // -- inline ------------------------------------------------------------- //

  function safeUrl(url) {
    const trimmed = String(url || "").trim();
    if (!trimmed) return null;
    if (/^https?:\/\//i.test(trimmed)) return trimmed;
    if (/^mailto:/i.test(trimmed)) return trimmed;
    // A site-relative link is this app's own file, e.g. /file/<id>.
    if (trimmed.startsWith("/") && !trimmed.startsWith("//")) return trimmed;
    return null;
  }

  // `start` points at the '[' of `[label](url)`. Returns null unless the whole
  // construct closes, so a half-typed link streams as ordinary text.
  function parseLink(text, start) {
    let depth = 0;
    let i = start;
    for (; i < text.length; i++) {
      const ch = text[i];
      if (ch === "\\") { i++; continue; }
      if (ch === "[") depth++;
      else if (ch === "]") {
        depth--;
        if (depth === 0) break;
      }
    }
    if (i >= text.length || text[i + 1] !== "(") return null;
    let end = i + 2;
    let parens = 1;
    for (; end < text.length; end++) {
      const ch = text[end];
      if (ch === "\\") { end++; continue; }
      if (ch === "(") parens++;
      else if (ch === ")") {
        parens--;
        if (parens === 0) break;
      }
    }
    if (end >= text.length) return null;
    const label = text.slice(start + 1, i);
    let url = text.slice(i + 2, end).trim();
    const titled = url.match(/^(\S+)\s+["'][^"']*["']$/);
    if (titled) url = titled[1];
    return { label, url, end: end + 1 };
  }

  function closed(text, from, marker, intraword) {
    for (let i = from; i <= text.length - marker.length; i++) {
      const ch = text[i];
      if (ch === "\\") { i++; continue; }
      if (!text.startsWith(marker, i)) continue;
      if (intraword) {
        const before = text[i - 1] || " ";
        const after = text[i + marker.length] || " ";
        if (/\w/.test(before) && /\w/.test(after)) continue;
      }
      if (i > from) return i;
    }
    return -1;
  }

  // A bare link in plain text: an http(s) URL, a `www.` host, or a path
  // into the trees the viewer serves (`/doc/u/...`, `/doc/g/<group>/...` and
  // `/projects/...`). One pattern, one pass, so a URL that contains a viewer
  // path is consumed whole and its tail is never linked a second time.
  const BARE_LINK = /https?:\/\/[^\s<>"`]+|www\.[^\s<>"`]+|\/(?:projects|doc\/(?:u|g\/[a-z0-9][a-z0-9_-]{0,63}))\/[^\s<>"'`()\[\]{}]+/gi;

  // A bare viewer path becomes an anchor to the viewer. Only a file that
  // ends in an extension links: a folder mention stays text, and a path that
  // is still arriving stays text too. Trailing sentence punctuation belongs
  // to the prose, not to the file name.
  function docPath(raw, run, start) {
    const before = start > 0 ? run[start - 1] : "";
    if (before && /[\w.\/:@-]/.test(before)) return null;  // part of a longer token
    const path = raw.replace(/[.,;:!?]+$/, "");
    if (!/\.[A-Za-z0-9]{1,8}$/.test(path)) return null;
    return path;
  }

  function trimBareUrl(raw) {
    let url = raw;
    while (/[.,;:!?]$/.test(url)) url = url.slice(0, -1);
    while (url.endsWith(")")) {
      let depth = 0;
      for (let j = 0; j < url.length; j++) {
        if (url[j] === "(") depth++;
        else if (url[j] === ")") depth--;
      }
      if (depth > 0) break;  // a "(" before the URL closes this one
      url = url.slice(0, -1);
    }
    while (/[.,;:!?]$/.test(url)) url = url.slice(0, -1);
    if (/^www\./i.test(url)) {
      // A bare www host needs a real domain after the prefix.
      if (!/^www\.[^\s/?#]+\.[^\s/?#]+/i.test(url)) return null;
      return url;
    }
    if (!safeUrl(url)) return null;
    return url;
  }

  // Splits a plain-text run into text nodes and <a> anchors for bare links.
  // Only ever fed runs that reached here as ordinary characters: code spans
  // and explicit [label](url) / image constructs consume their text before
  // any buffer flush, so their URLs are never linkified a second time.
  function autolinkText(out, run) {
    BARE_LINK.lastIndex = 0;
    let last = 0;
    let match;
    while ((match = BARE_LINK.exec(run)) !== null) {
      const raw = match[0];
      const bareWww = /^www\./i.test(raw);
      if (bareWww) {
        const before = match.index > 0 ? run[match.index - 1] : "";
        if (before && /[\w@.\/-]/.test(before)) continue;  // part of a longer token
      }
      // A web URL points off-site and keeps its own text. A viewer path is
      // drawn as written but opens the in-app viewer at /doc/<path>.
      const isUrl = /^https?:\/\//i.test(raw) || bareWww;
      const text = isUrl
        ? trimBareUrl(raw)
        : docPath(raw, run, match.index);
      if (!text) continue;
      if (match.index > last) {
        out.append(document.createTextNode(run.slice(last, match.index)));
      }
      const a = el("a", "md-link");
      const docRoute = text.startsWith("/doc/");
      a.href = isUrl
        ? (bareWww ? "https://" + text : text)
        : (docRoute ? text : "/doc" + text);
      a.target = "_blank";
      a.rel = "noopener noreferrer";
      // The chat intercepts these and draws the file in its overlay; the
      // attribute names the path below `/doc` so the click handler needs no
      // URL parsing.
      if (!isUrl) {
        a.dataset.docPath = docRoute ? text.slice("/doc/".length) : text;
      }
      a.textContent = text;
      out.append(a);
      const tail = raw.slice(text.length);  // trimmed sentence punctuation
      if (tail) out.append(document.createTextNode(tail));
      last = match.index + raw.length;
    }
    if (last < run.length) out.append(document.createTextNode(run.slice(last)));
  }

  // Inline spans, with newlines rendered as <br>. Soft breaks matter here:
  // model answers separate lines with a single newline far more often than
  // with a blank one, and collapsing those turns a list into a paragraph.
  function renderInline(text, out) {
    let buffer = "";
    const flush = () => {
      if (buffer) {
        autolinkText(out, buffer);
        buffer = "";
      }
    };
    let i = 0;
    while (i < text.length) {
      const ch = text[i];

      if (ch === "\\" && i + 1 < text.length && /[\\`*_{}\[\]()#+\-.!~>|]/.test(text[i + 1])) {
        buffer += text[i + 1];
        i += 2;
        continue;
      }

      if (ch === "\n") {
        flush();
        out.append(el("br"));
        i++;
        continue;
      }

      if (ch === "`") {
        let run = 0;
        while (text[i + run] === "`") run++;
        const marker = "`".repeat(run);
        const close = text.indexOf(marker, i + run);
        if (close !== -1) {
          flush();
          let code = text.slice(i + run, close);
          if (code.length > 2 && code.startsWith(" ") && code.endsWith(" ") &&
              code.trim()) {
            code = code.slice(1, -1);
          }
          out.append(el("code", "inline-code", code));
          i = close + run;
          continue;
        }
      }

      if (ch === "!" && text[i + 1] === "[") {
        const link = parseLink(text, i + 1);
        if (link) {
          const url = safeUrl(link.url);
          flush();
          if (url) {
            const img = el("img", "md-img");
            img.src = url;
            img.alt = link.label;
            img.loading = "lazy";
            img.referrerPolicy = "no-referrer";
            out.append(img);
          } else {
            buffer += text.slice(i, link.end);
          }
          i = link.end;
          continue;
        }
      }

      if (ch === "[") {
        const link = parseLink(text, i);
        if (link) {
          flush();
          const url = safeUrl(link.url);
          if (url) {
            const a = el("a", "md-link");
            a.href = url;
            a.target = "_blank";
            a.rel = "noopener noreferrer";
            renderInline(link.label, a);
            out.append(a);
          } else {
            // An unsafe scheme is shown, not linked — a javascript: URL in a
            // model answer must never become an href.
            renderInline(link.label, out);
          }
          i = link.end;
          continue;
        }
      }

      if (text.startsWith("**", i) || text.startsWith("__", i)) {
        const marker = text.slice(i, i + 2);
        const close = closed(text, i + 2, marker, marker === "__");
        if (close !== -1) {
          flush();
          const strong = el("strong");
          renderInline(text.slice(i + 2, close), strong);
          out.append(strong);
          i = close + 2;
          continue;
        }
      }

      if (text.startsWith("~~", i)) {
        const close = closed(text, i + 2, "~~", false);
        if (close !== -1) {
          flush();
          const del = el("del");
          renderInline(text.slice(i + 2, close), del);
          out.append(del);
          i = close + 2;
          continue;
        }
      }

      if (ch === "*" || ch === "_") {
        const close = closed(text, i + 1, ch, ch === "_");
        const opens = i + 1 < text.length && !/\s/.test(text[i + 1]);
        if (opens && close !== -1) {
          flush();
          const em = el("em");
          renderInline(text.slice(i + 1, close), em);
          out.append(em);
          i = close + 1;
          continue;
        }
      }

      buffer += ch;
      i++;
    }
    flush();
  }

  // -- blocks ------------------------------------------------------------- //

  function indentOf(line) {
    return line.match(/^[ \t]*/)[0].replace(/\t/g, "    ").length;
  }

  function markerOf(line) {
    const match = line.match(/^( *)([-*+]|\d+[.)])( +)/);
    if (!match) return null;
    return {
      indent: match[1].length,
      ordered: /\d/.test(match[2]),
      number: /^\d/.test(match[2]) ? parseInt(match[2], 10) : 1,
      width: match[0].length,
    };
  }

  const FENCE = /^\s*(```+|~~~+)\s*([\w+#.\-]*)\s*$/;
  const HEADING = /^\s*(#{1,6})\s+(.*?)\s*#*\s*$/;
  const RULE = /^\s{0,3}([-*_])(?:\s*\1){2,}\s*$/;
  const QUOTE = /^\s*>\s?/;
  const TABLE_DIVIDER = /^\s*\|?\s*:?-{1,}:?\s*(?:\|\s*:?-{1,}:?\s*)+\|?\s*$/;

  function isBlockStart(line) {
    return FENCE.test(line) || HEADING.test(line) || RULE.test(line) ||
      QUOTE.test(line) || markerOf(line) !== null || TABLE_DIVIDER.test(line);
  }

  function splitRow(line) {
    let row = line.trim();
    if (row.startsWith("|")) row = row.slice(1);
    if (row.endsWith("|") && !row.endsWith("\\|")) row = row.slice(0, -1);
    const cells = [];
    let cell = "";
    for (let i = 0; i < row.length; i++) {
      if (row[i] === "\\" && row[i + 1] === "|") {
        cell += "|";
        i++;
      } else if (row[i] === "|") {
        cells.push(cell);
        cell = "";
      } else {
        cell += row[i];
      }
    }
    cells.push(cell);
    return cells;
  }

  function appendCode(parent, code, lang) {
    const block = el("div", "code-block");
    const head = el("div", "code-head");
    head.append(el("span", "code-lang", lang || "code"));
    head.append(copyButton(() => code, "code", "copy this code block"));
    const pre = el("pre");
    const body = el("code", lang ? "language-" + lang : null);
    body.textContent = code;
    pre.append(body);
    block.append(head, pre);
    parent.append(block);
  }

  function renderBlocks(text, out) {
    const lines = String(text || "").replace(/\r\n?/g, "\n").split("\n");
    let i = 0;
    while (i < lines.length) {
      const line = lines[i];

      if (!line.trim()) { i++; continue; }

      const fence = line.match(FENCE);
      if (fence) {
        const marker = fence[1][0];
        const length = fence[1].length;
        const closing = new RegExp("^\\s*" + marker + "{" + length + ",}\\s*$");
        const body = [];
        i++;
        while (i < lines.length && !closing.test(lines[i])) {
          body.push(lines[i]);
          i++;
        }
        if (i < lines.length) i++;  // the closing fence
        appendCode(out, body.join("\n"), fence[2]);
        continue;
      }

      const heading = line.match(HEADING);
      if (heading) {
        const level = Math.min(6, heading[1].length);
        const node = el("h" + level);
        renderInline(heading[2], node);
        out.append(node);
        i++;
        continue;
      }

      if (RULE.test(line)) {
        out.append(el("hr"));
        i++;
        continue;
      }

      if (QUOTE.test(line)) {
        const body = [];
        while (i < lines.length && QUOTE.test(lines[i])) {
          body.push(lines[i].replace(QUOTE, ""));
          i++;
        }
        const quote = el("blockquote");
        renderBlocks(body.join("\n"), quote);
        out.append(quote);
        continue;
      }

      if (line.includes("|") && i + 1 < lines.length &&
          TABLE_DIVIDER.test(lines[i + 1])) {
        const header = splitRow(line);
        const aligns = splitRow(lines[i + 1]).map((cell) => {
          const value = cell.trim();
          const left = value.startsWith(":");
          const right = value.endsWith(":");
          return left && right ? "center" : right ? "right" : left ? "left" : "";
        });
        const table = el("table");
        const thead = el("thead");
        const headRow = el("tr");
        header.forEach((cell, index) => {
          const th = el("th");
          if (aligns[index]) th.style.textAlign = aligns[index];
          renderInline(cell.trim(), th);
          headRow.append(th);
        });
        thead.append(headRow);
        table.append(thead);
        const tbody = el("tbody");
        i += 2;
        while (i < lines.length && lines[i].trim() && lines[i].includes("|")) {
          const cells = splitRow(lines[i]);
          const row = el("tr");
          for (let column = 0; column < header.length; column++) {
            const td = el("td");
            if (aligns[column]) td.style.textAlign = aligns[column];
            renderInline((cells[column] || "").trim(), td);
            row.append(td);
          }
          tbody.append(row);
          i++;
        }
        table.append(tbody);
        const scroller = el("div", "table-wrap");
        scroller.append(table);
        out.append(scroller);
        continue;
      }

      const marker = markerOf(line);
      if (marker) {
        i = renderList(lines, i, out);
        continue;
      }

      // A paragraph ends at a blank line or at a line that starts another
      // block. Leading indentation is decoration in a chat bubble.
      const paragraph = [];
      while (i < lines.length && lines[i].trim()) {
        if (paragraph.length && isBlockStart(lines[i])) break;
        paragraph.push(lines[i].replace(/^[ \t]+/, ""));
        i++;
      }
      const p = el("p");
      renderInline(paragraph.join("\n"), p);
      out.append(p);
    }
  }

  function renderList(lines, start, out) {
    const first = markerOf(lines[start]);
    const indent = first.indent;
    const ordered = first.ordered;
    const list = el(ordered ? "ol" : "ul");
    if (ordered && first.number > 1) list.start = first.number;
    let i = start;
    while (i < lines.length) {
      const line = lines[i];

      if (!line.trim()) {
        // A blank line continues the list only if an item (or more deeply
        // indented content) follows; otherwise it ends.
        let next = i + 1;
        while (next < lines.length && !lines[next].trim()) next++;
        if (next >= lines.length) break;
        const nextMarker = markerOf(lines[next]);
        if ((nextMarker && nextMarker.indent >= indent) ||
            indentOf(lines[next]) > indent) {
          i = next;
          continue;
        }
        break;
      }

      const marker = markerOf(line);
      if (!marker || marker.indent < indent) break;
      if (marker.indent > indent) break;  // belongs to the previous item
      if (marker.ordered !== ordered) break;  // the other kind is a new list

      const contentIndent = marker.width;
      const itemLines = [line.slice(contentIndent)];
      i++;
      while (i < lines.length) {
        const current = lines[i];
        if (!current.trim()) {
          let next = i + 1;
          while (next < lines.length && !lines[next].trim()) next++;
          if (next < lines.length && indentOf(lines[next]) > indent) {
            itemLines.push("");
            i++;
            continue;
          }
          break;
        }
        if (indentOf(current) > indent) {
          itemLines.push(current.slice(Math.min(indentOf(current), contentIndent)));
          i++;
          continue;
        }
        break;
      }

      const item = el("li");
      let body = itemLines;
      const task = itemLines.length &&
        itemLines[0].match(/^\[([ xX])\]\s+(.*)$/);
      if (task) {
        item.classList.add("task");
        const box = el("input");
        box.type = "checkbox";
        box.disabled = true;
        box.checked = task[1].toLowerCase() === "x";
        item.append(box);
        body = itemLines.slice();
        body[0] = task[2];
      }
      const holder = el("div", "li-body");
      renderBlocks(body.join("\n"), holder);
      item.append(holder);
      list.append(item);
    }
    out.append(list);
    return i;
  }

  // -- public ------------------------------------------------------------- //

  function render(node, text) {
    node.replaceChildren();
    renderBlocks(text, node);
  }

  function create(text) {
    let raw = String(text == null ? "" : text);
    const node = el("div", "md");
    const bar = el("div", "md-bar");
    const button = copyButton(() => raw, "copy", "copy this message as markdown");
    bar.append(button);
    const body = el("div", "md-body");
    node.append(bar, body);

    function update(next) {
      if (next !== undefined) raw = String(next == null ? "" : next);
      node.classList.toggle("empty", !raw);
      render(body, raw);
    }

    update();
    return {
      node,
      update,
      get text() { return raw; },
    };
  }

  window.MarkdownView = { create, render, copyButton, copyText };
})();
