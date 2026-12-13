(function () {
  "use strict";
  // The server filled these in from the stored upload; nothing here is user
  // input, but the filename still only ever reaches the page as textContent.
  var DOC_ID = document.currentScript.dataset.docId;
  var FILENAME = document.currentScript.dataset.fileName;
  var body = document.getElementById("body");
  var url = "/file/" + encodeURIComponent(DOC_ID);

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
    downloadLink();
  }

  fetch(url).then(function (response) {
    if (!response.ok) throw new Error("HTTP " + response.status);
    var mime = (response.headers.get("Content-Type") || "").split(";")[0].trim();
    if (mime === "text/markdown" || mime === "text/plain") {
      return response.text().then(function (text) {
        // The same renderer the transcript uses: markdown.js builds DOM nodes
        // with textContent, so a document can never become markup here.
        body.append(window.MarkdownView.create(text).node);
      });
    }
    if (mime === "application/pdf") {
      var frame = el("iframe", "pdf");
      frame.src = url;
      body.append(frame);
      return null;
    }
    downloadLink();
    return null;
  }).catch(fail);
})();
