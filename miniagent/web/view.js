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

  // The drawing and the edit flow live in docview.js: the chat overlay runs
  // the same code, so the two viewers cannot drift apart.
  window.DocView.mount(body, {
    rawUrl: rawUrl,
    downloadUrl: url,
    name: FILENAME,
    editable: EDITABLE,
  });
})();
