/* One document, drawn into a box: the shared core of the viewer page
   (`/view/<id>`, `/doc/<path>`) and the chat's overlay.

   `DocView.mount(box, { rawUrl, downloadUrl, name, editable })` fetches the
   raw bytes and fills `box` with markdown (via markdown.js), a PDF iframe, a
   download link, or — for an editable path document — an Edit button that
   opens a textarea and PUTs the source back to `rawUrl`.

   Everything here reaches the page as textContent or a URL passed through
   encodeURIComponent; a document can never become markup by way of this file.
*/
(() => {
  "use strict";

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function message(text, cls) {
    return el("div", "msg " + (cls || ""), text);
  }

  // The bytes themselves, for a file the viewer can only offer as a download.
  function downloadLink(url, name) {
    const link = el("a", "download", "\u2b07 " + (name || "download"));
    link.href = url;
    link.download = name || "";
    return link;
  }

  function mount(box, opts) {
    const options = opts || {};
    const rawUrl = String(options.rawUrl || "");
    const downloadUrl = String(options.downloadUrl || rawUrl);
    const name = String(options.name || "document");
    const editable = options.editable === true;
    let loadedText = "";  // the last source drawn, for Cancel

    function fail(error) {
      box.replaceChildren(message("could not load file: " + String(
        (error && error.message) || error), "error"));
      if (downloadUrl) box.append(downloadLink(downloadUrl, name));
    }

    // Edit -> textarea with the raw source -> Save (PUT) / Cancel. A
    // successful save re-renders from the bytes the server now holds; a
    // failure shows the server's error text under the buttons.
    function editMode(raw) {
      box.replaceChildren();
      const panel = el("div", "msg");
      const area = el("textarea");
      area.value = raw;
      area.rows = 24;
      area.className = "doc-edit";
      const bar = el("div", "doc-edit-bar");
      const status = el("span", "error");
      function button(label, onClick) {
        const btn = el("button", "ghost", label);
        btn.type = "button";
        btn.addEventListener("click", onClick);
        bar.append(btn);
        return btn;
      }
      const save = button("Save", () => {
        save.disabled = true;
        status.textContent = "";
        fetch(rawUrl, {
          method: "PUT",
          headers: { "Content-Type": "text/plain; charset=utf-8" },
          body: area.value,
        }).then((response) => {
          if (!response.ok) {
            return response.text().then((text) => {
              let detail = text;
              try { detail = JSON.parse(text).message || text; } catch (err) { /* not json */ }
              throw new Error("save failed: HTTP " + response.status + " " + detail);
            });
          }
          return load();
        }).catch((err) => {
          status.textContent = String((err && err.message) || err);
          save.disabled = false;
        });
      });
      button("Cancel", () => {
        if (loadedText) render(loadedText);
        else load();
      });
      panel.append(area, bar, status);
      box.append(panel);
    }

    function addEditButton() {
      const btn = el("button", "ghost doc-edit-open", "Edit");
      btn.type = "button";
      btn.addEventListener("click", () => {
        fetch(rawUrl).then((response) => {
          if (!response.ok) throw new Error("HTTP " + response.status);
          return response.text();
        }).then(editMode).catch(fail);
      });
      box.prepend(btn);
    }

    function render(text) {
      loadedText = text;
      box.replaceChildren();
      // The same renderer the transcript uses: markdown.js builds DOM nodes
      // with textContent, so a document can never become markup here.
      box.append(window.MarkdownView.create(text).node);
      if (editable) addEditButton();
    }

    function load() {
      return fetch(rawUrl).then((response) => {
        if (!response.ok) throw new Error("HTTP " + response.status);
        const mime = (response.headers.get("Content-Type") || "")
          .split(";")[0].trim();
        if (mime === "text/markdown" || mime === "text/plain") {
          return response.text().then(render);
        }
        if (mime === "application/pdf") {
          const frame = el("iframe", "pdf");
          frame.src = rawUrl;
          box.replaceChildren(frame);
          return null;
        }
        box.replaceChildren(downloadLink(downloadUrl, name));
        return null;
      }).catch(fail);
    }

    box.replaceChildren(message("loading\u2026", "note"));
    load();
    return { reload: load };
  }

  window.DocView = { mount };
})();
