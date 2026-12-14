(function () {
  "use strict";
  // The server filled these in from the stored upload (id mode) or the
  // /doc route (path mode); nothing here is user input, but the values still
  // only ever reach the page as textContent or inside encodeURIComponent.
  var DOC_ID = document.currentScript.dataset.docId;
  var DOC_PATH = document.currentScript.dataset.docPath || "";
  var DOC_RAW = document.currentScript.dataset.docRaw || "";
  var EDITABLE = document.currentScript.dataset.editable === "true";
  var FILENAME = document.currentScript.dataset.fileName;
  var body = document.getElementById("body");
  // Back arrow: step back through the history when there is somewhere to go
  // back to (the viewer is usually opened from the chat), else home.
  var backBtn = document.getElementById("back");
  if (backBtn) {
    backBtn.addEventListener("click", function () {
      if (history.length > 1) history.back();
      else location.href = "/";
    });
  }
  var url = DOC_ID ? "/file/" + encodeURIComponent(DOC_ID)
                   : "/doc/" + DOC_PATH.split("/").map(encodeURIComponent).join("/");
  // Path mode fetches the file's bytes at the server-provided raw URL (the
  // same path with ?raw=1); without it the plain /doc URL would return the
  // viewer page as HTML. Id mode is untouched. An empty DOC_RAW should never
  // happen in path mode, so this falls back to the old (broken) URL.
  var rawUrl = DOC_ID ? url : (DOC_RAW || url);

  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function downloadLink() {
    var link = el("a", "download", "\u2b07 " + FILENAME);
    link.href = url;
    link.download = FILENAME;
    body.append(link);
  }

  function fail() {
    body.replaceChildren();
    var box = el("div", "msg error", "could not load file");
    body.append(box);
    if (DOC_ID) downloadLink();
  }

  // -- edit flow (path mode only) ------------------------------------------
  // Edit -> textarea with the raw source -> Save (PUT) / Cancel. A successful
  // save re-renders the markdown from the saved bytes; a failure shows the
  // server's error text. The textarea holds source the server will send back
  // as plain text, so it never becomes markup here either.
  function editMode(raw) {
    body.replaceChildren();
    var panel = el("div", "msg");
    var box = el("textarea");
    box.value = raw;
    box.rows = 24;
    box.style.cssText = "display:block;width:100%;background:var(--bg);" +
      "color:var(--text);border:1px solid var(--line);border-radius:.4rem;" +
      "padding:.5rem;font:inherit;resize:vertical;";
    var bar = el("div");
    bar.style.cssText = "display:flex;gap:.4rem;margin-top:.5rem;";
    var status = el("span", "error");
    function button(label, onClick) {
      var btn = el("button", "ghost", label);
      btn.addEventListener("click", onClick);
      bar.append(btn);
      return btn;
    }
    var save = button("Save", function () {
      save.disabled = true;
      status.textContent = "";
      fetch(rawUrl, {
        method: "PUT",
        headers: { "Content-Type": "text/plain; charset=utf-8" },
        body: box.value,
      }).then(function (response) {
        if (!response.ok) {
          return response.text().then(function (text) {
            var message = text;
            try { message = JSON.parse(text).message || text; } catch (e) {}
            throw new Error("save failed: HTTP " + response.status + " " + message);
          });
        }
        // Re-render from what the server now holds.
        return fetch(rawUrl).then(function (r2) {
          if (!r2.ok) throw new Error("HTTP " + r2.status);
          return r2.text();
        }).then(function (text) {
          body.replaceChildren();
          body.append(window.MarkdownView.create(text).node);
          if (EDITABLE) addButton();
        });
      }).catch(function (err) {
        status.textContent = String(err && err.message || err);
        save.disabled = false;
      });
    });
    button("Cancel", function () { render(raw); });
    panel.append(box, bar, status);
    body.append(panel);
  }

  function addButton() {
    var btn = el("button", "ghost", "Edit");
    btn.style.cssText = "margin-bottom:.5rem;";
    btn.addEventListener("click", function () {
      fetch(rawUrl).then(function (r) {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.text();
      }).then(editMode).catch(function (err) {
        body.append(el("div", "msg error", String(err && err.message || err)));
      });
    });
    body.insertBefore(btn, body.firstChild);
  }

  function render(text) {
    body.replaceChildren();
    // The same renderer the transcript uses: markdown.js builds DOM nodes
    // with textContent, so a document can never become markup here.
    body.append(window.MarkdownView.create(text).node);
    if (EDITABLE) addButton();
  }

  fetch(rawUrl).then(function (response) {
    if (!response.ok) throw new Error("HTTP " + response.status);
    var mime = (response.headers.get("Content-Type") || "").split(";")[0].trim();
    if (mime === "text/markdown" || mime === "text/plain") {
      return response.text().then(render);
    }
    if (mime === "application/pdf") {
      var frame = el("iframe", "pdf");
      frame.src = rawUrl;
      body.append(frame);
      return null;
    }
    downloadLink();
    return null;
  }).catch(fail);
})();