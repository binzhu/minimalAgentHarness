(() => {
  "use strict";

  const log = document.getElementById("log");
  const stateEl = document.getElementById("state");
  const form = document.getElementById("compose");
  const textEl = document.getElementById("text");

  // Which of the user's chats this page shows. It comes from the URL, so a
  // reload, a bookmark and the back button all land in the same chat, and two
  // tabs can show two chats at once. When the URL names none, the server's
  // list says which chat to open (see `startChats`).
  let currentChat = new URLSearchParams(location.search).get("chat") || "";

  // Every chat-scoped request names its chat. One helper, so no call site can
  // forget and silently fall back to another chat.
  function chatUrl(path) {
    if (!currentChat) return path;
    return path + (path.includes("?") ? "&" : "?") +
      "chat=" + encodeURIComponent(currentChat);
  }

  // The composer survives a reload: whatever is typed is kept in storage and
  // restored on load, so a refresh (or a server restart that drops the page)
  // does not eat a half-written message. Cleared the moment a turn is
  // accepted — the message is in the transcript by then. One draft per chat:
  // switching chats must not drop another chat's half-written message into
  // this one's composer.
  const DRAFT_KEY = "miniagent.draft";

  function draftKey() {
    return currentChat ? DRAFT_KEY + ":" + currentChat : DRAFT_KEY;
  }

  function saveDraft() {
    try {
      if (textEl.value) localStorage.setItem(draftKey(), textEl.value);
      else localStorage.removeItem(draftKey());
    } catch (err) {
      // Storage can be unavailable (private mode, quota); a lost draft is
      // not worth breaking the composer over.
    }
  }

  function restoreDraft() {
    try {
      textEl.value = localStorage.getItem(draftKey()) || "";
    } catch (err) {
      // Same as saveDraft: never let storage break the page.
    }
  }

  textEl.addEventListener("input", saveDraft);
  restoreDraft();
  const hintEl = document.getElementById("hint");
  const sendBtn = document.getElementById("send");
  const stopBtn = document.getElementById("stop");
  const thumbsEl = document.getElementById("thumbs");
  const attachBtn = document.getElementById("attach");
  const cameraBtn = document.getElementById("camera");
  const camPop = document.getElementById("camPop");
  const camShotBtn = document.getElementById("camShot");
  const camLibBtn = document.getElementById("camLib");
  const fileInput = document.getElementById("file");
  const shotInput = document.getElementById("shot");
  const shotLibInput = document.getElementById("shotLib");
  const clipPop = document.getElementById("clipPop");
  const clipAttachBtn = document.getElementById("clipAttach");
  const modeBtn = document.getElementById("mode");
  const effortBtn = document.getElementById("effort");
  const effortLabel = document.getElementById("effortLabel");
  const effortBtnEl = document.getElementById("effortBtn");
  const effortPop = document.getElementById("effortPop");
  const effortPopLabel = document.getElementById("effortPopLabel");
  const whoEl = document.getElementById("who");
  const logoutBtn = document.getElementById("logout");
  const gmailIcon = document.getElementById("gmailIcon");

  // The chat drawer: its own module, because the list and the transcript are
  // different jobs. It never touches the log; it asks this page to switch.
  const chatList = window.ChatList.mount({
    button: document.getElementById("chats"),
    panel: document.getElementById("chatPanel"),
    backdrop: document.getElementById("chatBackdrop"),
    list: document.getElementById("chatList"),
    newButton: document.getElementById("chatNew"),
    closeButton: document.getElementById("chatClose"),
    note: document.getElementById("chatNote"),
    onSelect: (id) => openChat(id),
    // The notifications bell lives in the drawer's markup; refresh its state
    // every time the drawer opens (see refreshPushBell below).
    onOpen: refreshPushBell,
  });

  // The to-do widget beside the poker icon: its own module, wired straight to
  // /api/todo/* and injected as a temporary card inside the active chat. The
  // chat drawer closes first so the widget is visible in the log.
  let todoWidget = null;
  if (window.TodoWidget) {
    todoWidget = window.TodoWidget.mount({
      button: document.getElementById("todoIcon"),
      container: log,
      onOpen: () => chatList.close(),
    });
  }

  // Every window is a viewer of one server-side conversation. Nothing here is
  // authoritative: the page draws what the event stream says and asks the
  // server again whenever it loses the thread of it.
  const EVENTS = ["start", "delta", "assistant", "final", "tool_result",
                  "tool_skipped", "loop_warning", "stop", "error", "turn_end",
                  "compact", "reset", "gap", "shutdown", "suggest", "typing"];

  let lastSeq = 0;      // highest sequence number already drawn
  let busy = false;     // is a turn running (in any window, not just this one)
  let turn = null;      // the turn being drawn, if any
  let stream = null;    // the current EventSource
  let closing = false;  // the server told us it is going away
  let resyncing = false;
  let resyncTimer = null;
  // Bumped on every chat switch. A transcript read that was in flight for the
  // previous chat compares this and drops its answer, so a slow old read can
  // never draw over the chat that is open now.
  let chatGeneration = 0;
  // Notes that arrived while a resync was replacing the log. They are drawn
  // once it finishes, so a compaction notice is not wiped by a redraw that
  // happened to be in flight. Compaction itself no longer triggers a re-read;
  // these only cover the rare notice that lands mid-resync.
  let pendingNotes = [];

  // Images chosen for the next message. They stay in the page until the turn
  // is accepted: uploading is worth doing only once there is a turn to attach
  // them to, and a refused turn keeps them on screen instead of losing them.

  // What the server can read and what it calls those kinds. The page used to
  // keep its own copy of this list — one that silently drifted every time the
  // server learned a format. Now `/capabilities` is the only source; the
  // fallback below matches the built-in set and is used only until it answers
  // (or if it cannot), so the picker still works against an older server.
  const DEFAULT_CAPABILITIES = {
    images: {
      mimes: ["image/png", "image/jpeg", "image/gif", "image/webp"],
      extensions: [".png", ".jpg", ".gif", ".webp"],
    },
    documents: [
      { kind: "pdf", mime: "application/pdf", label: "PDF", extensions: [".pdf"], modes: ["auto", "text", "image"] },
      { kind: "doc", mime: "application/msword", label: "Word", extensions: [".doc"], modes: ["auto", "text", "image"] },
      { kind: "docx", mime: "application/vnd.openxmlformats-officedocument.wordprocessingml.document", label: "Word", extensions: [".docx"], modes: ["auto", "text", "image"] },
      { kind: "xls", mime: "application/vnd.ms-excel", label: "Excel", extensions: [".xls"], modes: ["auto", "text", "image"] },
      { kind: "xlsx", mime: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", label: "Excel", extensions: [".xlsx"], modes: ["auto", "text", "image"] },
      { kind: "ppt", mime: "application/vnd.ms-powerpoint", label: "PowerPoint", extensions: [".ppt"], modes: ["auto", "text", "image"] },
      { kind: "pptx", mime: "application/vnd.openxmlformats-officedocument.presentationml.presentation", label: "PowerPoint", extensions: [".pptx"], modes: ["auto", "text", "image"] },
    ],
    limits: {
      max_image_bytes: 40 * 1024 * 1024,
      max_document_bytes: 40 * 1024 * 1024,
      max_turn_images: 4,
      max_turn_files: 3,
    },
  };

  let MAX_IMAGES = 4;
  let MAX_FILES = 3;
  let MAX_DOC_BYTES = 40 * 1024 * 1024;
  let MAX_IMAGE_BYTES = 40 * 1024 * 1024;
  let DOC_EXTS = [".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx"];
  let DOC_MIMES = new Set();
  let docLabels = [];
  let hasDocModes = true;
  // [{\u00a0kind: "image"|"document", data: <data URL>, name: <label> }]
  let pending = [];
  // How documents are read: auto = per-page detection, text = never rasterise,
  // image = always rasterise (for a text layer `pdftotext` mangles, like a
  // table of numbers). One choice for the message being composed.
  let docMode = "auto";

  // -- capabilities ------------------------------------------------------- //

  function joinWords(items) {
    if (!items.length) return "";
    if (items.length === 1) return items[0];
    return items.slice(0, -1).join(", ") + " or " + items[items.length - 1];
  }

  function unique(values) {
    return values.filter((value, index) => value && values.indexOf(value) === index);
  }

  function describeFormats() {
    return joinWords(["an image"].concat(docLabels));
  }

  // Take one capabilities payload — the picker's filter, the label a person
  // reads, and every limit — so no line below has to know a format by name.
  function applyCapabilities(next) {
    const source = next || DEFAULT_CAPABILITIES;
    const docs = Array.isArray(source.documents) ? source.documents : [];
    const images = source.images || {};
    const exts = unique([].concat(images.extensions || [],
      ...docs.map((doc) => doc.extensions || [])));
    if (exts.length) {
      DOC_EXTS = exts;
      fileInput.accept = "image/*," + exts.join(",");
    }
    DOC_MIMES = new Set(docs.map((doc) => doc.mime).filter(Boolean));
    docLabels = unique(docs.map((doc) => doc.label));
    hasDocModes = docs.some((doc) => (doc.modes || []).length > 1);
    const limits = source.limits || {};
    if (limits.max_turn_images) MAX_IMAGES = limits.max_turn_images;
    if (limits.max_turn_files) MAX_FILES = limits.max_turn_files;
    if (limits.max_document_bytes) MAX_DOC_BYTES = limits.max_document_bytes;
    if (limits.max_image_bytes) MAX_IMAGE_BYTES = limits.max_image_bytes;
    attachBtn.title = "attach a file — " +
      joinWords(["image"].concat(docLabels));
    renderThumbs();
  }

  // -- who ---------------------------------------------------------------- //

  // The cookie identifies the user; this only puts a name in the header. A 401
  // means the token was revoked or expired, so the only useful move is the
  // login page — the same one the server would have redirected to.
  function signedOut() {
    closing = true;
    closeStream();
    location.replace("/login");
  }

  async function loadMe() {
    try {
      const response = await fetch("/me", { cache: "no-store" });
      if (response.status === 401) return signedOut();
      if (!response.ok) return;
      const data = await response.json();
      const user = data.user || {};
      whoEl.textContent = user.name || user.id || "";
      whoEl.title = user.email || "";
    } catch (err) {
      // The header name is cosmetic; the transcript fetch reports the real
      // problem if the server is unreachable.
    }
  }

  async function loadCapabilities() {
    try {
      const response = await fetch("/capabilities", { cache: "no-store" });
      if (response.ok) applyCapabilities(await response.json());
    } catch (err) {
      // Keep the built-in fallback: an older server, or a page loaded offline.
    }
  }

  // -- dom ---------------------------------------------------------------- //

  // textContent only, everywhere. Model and tool output is same-origin text
  // that could POST to /turn with run_python: rendering it as HTML would turn
  // a chat message into code execution.
  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function nearBottom() {
    return log.scrollHeight - log.scrollTop - log.clientHeight < 120;
  }

  // Scroll-while-streaming, in two modes per turn. "bottom" glues to the tail,
  // but only while the reader is actually near it: a deliberate scroll up
  // switches the turn to "anchored", where nothing auto-scrolls again for the
  // rest of that turn. The old code snapped back whenever the reader was
  // within 120px of the bottom — but the next delta arrives within
  // milliseconds, so the upward scroll lost the race and the view was yanked
  // back down. Anchoring removes the race: reading the answer while it
  // streams is the normal case now (people read slower than text arrives).
  let lastScrollTop = log.scrollTop;
  // Where the reader is while the turn is anchored: their scrollTop at the
  // moment they scrolled up, kept current as they keep reading. Re-rendering
  // replaces the DOM and can clamp `scrollTop`; restoring this value puts the
  // reader back exactly where they were.
  let anchorTop = 0;
  // The pill lives in index.html (it must not be a child of #log: the log is
  // a flex column of messages, and an appended button would join that flow).
  const latestBtn = document.getElementById("latest");
  // The click jumps to the tail; the scroll listener that follows re-glues,
  // since the reader asked to watch the rest of the answer.
  latestBtn.addEventListener("click", () => {
    log.scrollTop = log.scrollHeight;
    if (turn) turn.follow = "bottom";
    latestBtn.hidden = true;
  });

  function anchorTurn() {
    if (!turn || turn.follow === "anchored") return;
    turn.follow = "anchored";
    anchorTop = log.scrollTop;
    latestBtn.hidden = false;
  }

  // Re-apply the reader's anchor after a re-render. `turn.view.update()`
  // replaces the DOM, which can clamp `scrollTop` and move the view; putting
  // the reader's recorded offset back restores their place, wherever it is —
  // at the top of the answer or higher up in the conversation. An earlier
  // version jumped to `turn.box.offsetTop` on every delta instead, which
  // dragged readers who had scrolled above the answer back down to it.
  function reapplyAnchor() {
    if (!turn || turn.follow !== "anchored") return;
    const max = Math.max(0, log.scrollHeight - log.clientHeight);
    const target = Math.min(anchorTop, max);
    if (log.scrollTop !== target) log.scrollTop = target;
  }

  // The one place that decides whether growth follows the bottom. Every path
  // that adds content during a turn goes through here, so the anchor is
  // honoured everywhere — the old code repeated its snap at five sites and
  // each drifted from the others.
  function maybeFollowBottom() {
    if (turn && turn.follow === "anchored") reapplyAnchor();
    else if (nearBottom()) log.scrollTop = log.scrollHeight;
  }

  // The one-shot jump after sending: the reader's own message plus the
  // typing dots must land in view, once, regardless of where the viewport
  // sat while they were typing (a phone keyboard opening after send used to
  // leave the view a line short of the bottom). A deliberate anchor from a
  // previous turn is honoured - this only ever serves the fresh send.
  function jumpToBottom() {
    latestBtn.hidden = true;
    log.scrollTop = log.scrollHeight;
  }

  // A deliberate upward scroll during streaming anchors the turn. Only a
  // decrease counts: content arriving below the viewport can shift the offset
  // without the reader moving. (Scroll events fire after layout, so
  // `scrollHeight` at this point includes the growth that triggered them.)
  // While anchored, the reader's own movement updates the anchor: they can
  // keep reading upward without anything fighting them.
  log.addEventListener("scroll", () => {
    const top = log.scrollTop;
    if (busy && turn && turn.follow === "anchored") anchorTop = top;
    else if (busy && turn && top < lastScrollTop - 1) anchorTurn();
    lastScrollTop = top;
    syncLatestBtn();
  });

  // The pill is about the reader's position, not about whether a turn is
  // running: it offers the tail whenever they are not looking at it, and goes
  // away the moment they scroll back down. It used to appear only through
  // `anchorTurn`, which needs a running turn — so reading a long answer
  // between turns, or scrolling up in a settled chat, gave no way back.
  function syncLatestBtn() {
    latestBtn.hidden = nearBottom();
  }

  // The scroll event confirms an upward gesture asynchronously, and the next
  // delta can land in between and snap the view back before the anchor ever
  // engages. Wheel fires synchronously with the gesture, so an upward tick
  // anchors immediately — that closes the race. Touch gets the same
  // treatment: a finger dragging down scrolls the content up.
  log.addEventListener("wheel", (ev) => {
    if (busy && turn && turn.follow !== "anchored" && ev.deltaY < 0) anchorTurn();
  }, { passive: true });

  let lastTouchY = null;
  log.addEventListener("touchstart", (ev) => {
    lastTouchY = ev.touches.length ? ev.touches[0].clientY : null;
  }, { passive: true });
  log.addEventListener("touchmove", (ev) => {
    if (!ev.touches.length || lastTouchY === null) return;
    const y = ev.touches[0].clientY;
    if (busy && turn && turn.follow !== "anchored" && y > lastTouchY + 1) anchorTurn();
    lastTouchY = y;
  }, { passive: true });

  function append(node) {
    const bottom = nearBottom();
    log.append(node);
    if (bottom) maybeFollowBottom();
    return node;
  }

  function addText(node, text) {
    if (!text) return;
    const bottom = nearBottom();
    node.append(document.createTextNode(String(text)));
    if (bottom) maybeFollowBottom();
  }

  function setState(text, cls) {
    stateEl.textContent = text;
    stateEl.className = "pill " + (cls || "");
  }

  function setBusy(value) {
    busy = !!value;
    sendBtn.disabled = busy;
    attachBtn.disabled = busy;
    cameraBtn.disabled = busy;
    modeBtn.disabled = busy;
    if (!busy) hintEl.textContent = "";
  }

  // The stop control belongs to the "working" state, not to the composer lock:
  // an uploading message, or one the server rejected, is not a response to
  // interrupt. So it is shown with the pill and hidden when the turn ends,
  // rather than whenever the composer happens to be disabled. `start` re-arms
  // it after a click disabled it.
  function showStop(value) {
    stopBtn.hidden = !value;
    stopBtn.disabled = false;
  }

  function hint(text) {
    hintEl.textContent = text;
  }

  // -- drawing ------------------------------------------------------------ //

  // A transcript image is a reference — the bytes live on the server — so the
  // page asks for them by URL like any other file.
  function imageUrl(id) {
    return chatUrl("/image/" + encodeURIComponent(String(id)));
  }

  // -- image lightbox ------------------------------------------------------ //
  // One overlay node, built lazily on the first click and reused for every
  // image. Opened from a transcript thumbnail; closed by the ✕ button, by
  // Escape, or by a click anywhere outside the image (not on the image
  // itself). Focus moves into the overlay on open and returns to the
  // thumbnail on close; the page behind stops scrolling while it is open.
  let lightbox = null;
  let lightboxImg = null;
  let lightboxCloseBtn = null;
  let lightboxReturnTo = null;

  function onLightboxKey(event) {
    if (event.key === "Escape") closeLightbox();
  }

  function openLightbox(img) {
    if (!lightbox) {
      lightbox = el("div", "lightbox");
      lightboxImg = el("img");
      lightboxImg.alt = "attached image, enlarged";
      // A click on the image itself must not close the overlay.
      lightboxImg.addEventListener("click", (event) => event.stopPropagation());
      lightboxCloseBtn = el("button", "lightbox-close", "\u2715");
      lightboxCloseBtn.type = "button";
      lightboxCloseBtn.setAttribute("aria-label", "close");
      lightboxCloseBtn.addEventListener("click", closeLightbox);
      lightbox.append(lightboxCloseBtn, lightboxImg);
      // Any click inside the overlay that is not the image (i.e. the area
      // around it) closes it.
      lightbox.addEventListener("click", closeLightbox);
      document.body.append(lightbox);
      document.addEventListener("keydown", onLightboxKey);
    }
    lightboxReturnTo = img;
    lightboxImg.src = img.src;
    lightbox.hidden = false;
    // The log is the scroll container; lock the page itself so nothing
    // behind the overlay scrolls.
    document.body.classList.add("lightbox-open");
    lightboxCloseBtn.focus();
  }

  function closeLightbox() {
    if (!lightbox || lightbox.hidden) return;
    lightbox.hidden = true;
    lightboxImg.removeAttribute("src");
    document.body.classList.remove("lightbox-open");
    document.removeEventListener("keydown", onLightboxKey);
    if (lightboxReturnTo) {
      lightboxReturnTo.focus();
      lightboxReturnTo = null;
    }
  }

  // -- document overlay ---------------------------------------------------- //
  // A document opens over the chat instead of replacing it: the transcript,
  // its scroll position and any running turn stay put, so closing a file
  // costs nothing and the chat is never reloaded. It wears the lightbox's
  // shell (one lazily built node, Escape or a backdrop click closes it, the
  // page stops scrolling behind) and the shared viewer core from docview.js,
  // so an editable file can be changed and saved without leaving the chat.
  let docOverlay = null;
  let docBody = null;
  let docTitle = null;
  let docCloseBtn = null;
  let docReturnTo = null;

  function onDocKey(event) {
    if (event.key === "Escape") closeDoc();
  }

  function buildDocOverlay() {
    docOverlay = el("div", "doc-overlay");
    docOverlay.hidden = true;
    const panel = el("div", "doc-panel");
    panel.setAttribute("role", "dialog");
    panel.setAttribute("aria-modal", "true");
    panel.setAttribute("aria-label", "file viewer");
    const head = el("header", "doc-head");
    docTitle = el("span", "doc-title");
    docCloseBtn = el("button", "lightbox-close", "\u2715");
    docCloseBtn.type = "button";
    docCloseBtn.setAttribute("aria-label", "close the file");
    docCloseBtn.addEventListener("click", closeDoc);
    head.append(docTitle, docCloseBtn);
    docBody = el("main", "doc-body");
    panel.append(head, docBody);
    // A click on the panel (the file) must not close the overlay.
    panel.addEventListener("click", (event) => event.stopPropagation());
    // A link to another file inside the open document swaps the panel's
    // contents instead of opening a tab.
    docBody.addEventListener("click", onDocLinkClick);
    docOverlay.append(panel);
    docOverlay.addEventListener("click", closeDoc);
    document.body.append(docOverlay);
  }

  // `opts` is the DocView.mount() set: rawUrl, downloadUrl, name, editable.
  function openDoc(opts, returnTo) {
    if (!docOverlay) buildDocOverlay();
    // Opening a second file from inside the panel replaces the contents; the
    // focus still returns to where the reader first opened the viewer.
    if (docOverlay.hidden) docReturnTo = returnTo || null;
    docTitle.textContent = opts.name || "document";
    docOverlay.hidden = false;
    document.body.classList.add("lightbox-open");
    document.addEventListener("keydown", onDocKey);
    docCloseBtn.focus();
    window.DocView.mount(docBody, opts);
  }

  function closeDoc() {
    if (!docOverlay || docOverlay.hidden) return;
    docOverlay.hidden = true;
    docBody.replaceChildren();
    document.body.classList.remove("lightbox-open");
    document.removeEventListener("keydown", onDocKey);
    if (docReturnTo) {
      docReturnTo.focus();
      docReturnTo = null;
    }
  }

  // A transcript attachment opens by id; its bytes are read-only.
  function openAttachment(file, returnTo) {
    const url = chatUrl("/file/" + encodeURIComponent(String(file.id)));
    openDoc({ rawUrl: url, downloadUrl: url,
              name: file.name || "document", editable: false }, returnTo);
  }

  // A bare viewer path from a message (`/doc/u/...`, `/doc/g/<group>/...` or
  // `/projects/...`, passed without the `/doc` prefix). The server owns the
  // write scope, so ask it for the name and editability (`?meta=1`) before
  // drawing the file; when the caller is not allowed to write, the fetch
  // refuses and the file opens read-only.
  function openDocPath(path, returnTo) {
    const base = "/doc" + path.split("/").map(encodeURIComponent).join("/");
    const fallback = () => openDoc({
      rawUrl: base + "?raw=1",
      downloadUrl: base + "?raw=1",
      name: path.split("/").pop() || "document",
      editable: false,
    }, returnTo);
    fetch(base + "?meta=1")
      .then((response) => {
        if (!response.ok) throw new Error("HTTP " + response.status);
        return response.json();
      })
      .then((meta) => openDoc({
        rawUrl: base + "?raw=1",
        downloadUrl: base + "?raw=1",
        name: meta.name || path.split("/").pop(),
        editable: meta.editable === true,
      }, returnTo))
      .catch(fallback);
  }

  // A `/doc/...` link opens in the overlay. The anchor keeps its href, so a
  // modified click (new tab, new window) still works.
  function onDocLinkClick(event) {
    if (!(event.target instanceof Element)) return;
    const link = event.target.closest("a[data-doc-path]");
    if (!link) return;
    if (event.button !== 0 || event.metaKey || event.ctrlKey ||
        event.shiftKey || event.altKey) return;
    event.preventDefault();
    openDocPath(link.dataset.docPath, link);
  }
  log.addEventListener("click", onDocLinkClick);

  function shots(ids) {
    const row = el("div", "shots");
    for (const id of ids) {
      const img = el("img");
      img.src = imageUrl(id);
      img.alt = "attached image";
      img.loading = "lazy";
      // Clicking (or Enter on) a thumbnail opens the lightbox; the CSS
      // gives it cursor: zoom-in so the click is discoverable.
      img.tabIndex = 0;
      img.setAttribute("role", "button");
      img.title = "enlarge";
      img.addEventListener("click", () => openLightbox(img));
      img.addEventListener("keydown", (event) => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          openLightbox(img);
        }
      });
      row.append(img);
    }
    return row;
  }

  // -- suggested actions --------------------------------------------------- //
  // The agent can offer the 2-3 most likely next steps as buttons above the
  // composer (the `suggest` event). The row lives outside #log, like the
  // "latest" pill: it belongs to the composer, not the transcript, and must
  // never scroll away with it. Cards are cleared on every new turn, on
  // turn_end, on error and on reset — a stale suggestion never survives into
  // the next turn. Between turns they persist: typing or attaching does not
  // dismiss them. Labels and messages come from the server, so they are set
  // with textContent only, never innerHTML.
  const suggestRow = el("div", "suggest-row");
  suggestRow.hidden = true;
  form.before(suggestRow);

  // A `suggest` event can arrive mid-turn; the cards are buffered here and
  // drawn only when the turn ends, so they never flash under a running turn.
  let pendingSuggest = null;

  function clearSuggestions() {
    pendingSuggest = null;
    suggestRow.replaceChildren();
    suggestRow.hidden = true;
  }

  function renderSuggestions(actions) {
    clearSuggestions();
    if (!Array.isArray(actions)) return;
    for (const action of actions) {
      if (!action || typeof action.label !== "string" ||
          typeof action.message !== "string") continue;
      const label = action.label.trim();
      const message = action.message.trim();
      if (!label || !message) continue;
      const card = el("button", "suggest-card", label);
      card.type = "button";
      card.title = message;
      card.addEventListener("click", () => {
        // Same guards as the composer's own submit: nothing while a turn
        // is running in any window.
        if (busy) {
          hint("another window is responding — wait for it to finish");
          return;
        }
        send(message);
      });
      suggestRow.append(card);
    }
    suggestRow.hidden = suggestRow.children.length === 0;
  }

  // Assistant text is markdown, but it is never markup: markdown.js builds
  // DOM nodes with textContent, so model output cannot become HTML. A blob
  // carries its raw source behind a copy button, and `update` re-renders the
  // accumulated source while a turn streams.
  function markdownBlob(text) {
    return window.MarkdownView.create(text || "");
  }

  // Tool output is not markdown (it is a command's stdout), so it stays in a
  // <pre>; it still gets a copy button next to its summary.
  function toolBlock(summary, result) {
    const details = el("details", "tool");
    const head = el("summary");
    head.append(el("span", null, summary));
    head.append(window.MarkdownView.copyButton(() => result, "copy",
      "copy the tool result"));
    details.append(head);
    details.append(el("pre", null, result));
    return details;
  }

  // A document part carries its own label (name, pages, how it was read), so
  // the chip needs nothing from the server beyond the id it links to.
  function documents(files) {
    const row = el("div", "shots");
    for (const file of files) {
      const link = el("a", "doc");
      link.href = chatUrl("/file/" + encodeURIComponent(String(file.id)));
      // The overlay draws the file; the href stays for a modified click.
      link.addEventListener("click", (event) => {
        if (event.button !== 0 || event.metaKey || event.ctrlKey ||
            event.shiftKey || event.altKey) return;
        event.preventDefault();
        openAttachment(file, link);
      });
      link.append(el("span", "doc-name", file.name || "document"));
      if (file.pages) {
        const how = file.read || file.mode || "auto";
        const pages = file.pages + (file.pages === 1 ? " page" : " pages");
        link.append(el("span", "doc-mode", pages + " \u00b7 " + how));
      }
      row.append(link);
      // The preview card: a static card beside the chip with an "Open" button
      // into the viewer page. Static — no expansion, no re-render state.
      row.append(docCard(file));
    }
    return row;
  }

  // Byte counts are only worth showing when there is one to show.
  function sizeText(bytes) {
    const size = Number(bytes);
    if (!Number.isFinite(size) || size <= 0) return "";
    if (size < 1024) return size + " B";
    if (size < 1024 * 1024) return (size / 1024).toFixed(1) + " KB";
    return (size / (1024 * 1024)).toFixed(1) + " MB";
  }

  function docCard(file) {
    const card = el("div", "doccard");
    card.append(el("span", "doccard-icon", "\ud83d\udcc4"));
    const info = el("span", "doccard-info");
    info.append(el("span", "doccard-name", file.name || "document"));
    const size = sizeText(file.bytes);
    if (size) info.append(el("span", "doccard-size", size));
    card.append(info);
    const open = el("button", "ghost doccard-open", "Open");
    open.type = "button";
    open.addEventListener("click", () => openAttachment(file, open));
    card.append(open);
    return card;
  }

  // Content is a plain string in a message with no attachments, and a list of
  // parts in one that has them. Both shapes arrive here, from the transcript
  // and from the `start` event.
  function partsOf(content) {
    const out = { text: "", images: [], files: [] };
    if (typeof content === "string") {
      out.text = content;
      return out;
    }
    if (!Array.isArray(content)) return out;
    const texts = [];
    for (const part of content) {
      if (!part) continue;
      if (part.type === "text") texts.push(String(part.text || ""));
      else if (part.type === "image" && part.id) out.images.push(String(part.id));
      else if (part.type === "file" && part.id) out.files.push(part);
    }
    out.text = texts.join("\n");
    return out;
  }

  // Messages carry the server's clock in epoch seconds; the page only formats
  // it. Today's messages show a time, older ones a date so they stay clear.
  function stampText(seconds) {
    const value = Number(seconds);
    if (!value) return "";
    const date = new Date(value * 1000);
    if (Number.isNaN(date.getTime())) return "";
    const sameDay = date.toDateString() === new Date().toDateString();
    return date.toLocaleString([], sameDay
      ? { hour: "numeric", minute: "2-digit" }
      : { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
  }

  function stamp(box, seconds) {
    const text = stampText(seconds);
    if (text) box.append(el("div", "stamp", text));
  }

  function beginTurn(task, images, files, at) {
    const attachments = images || [];
    const attachedDocs = files || [];
    const when = Number(at) || Date.now() / 1000;
    if (task || attachments.length || attachedDocs.length) {
      const box = el("div", "msg user");
      if (task) box.append(document.createTextNode(task));
      if (attachments.length) box.append(shots(attachments));
      if (attachedDocs.length) box.append(documents(attachedDocs));
      stamp(box, when);
      append(box);
    }
    const box = el("div", "msg agent");
    const answer = markdownBlob("");
    box.append(answer.node);
    append(box);
    turn = {
      box, view: answer, raw: "", stepBreak: false,
      tools: el("div", "tools"), typing: null,
      follow: "bottom",
      reasoning: null, reasoningBody: null,
      stepStreamed: false, stepReasoned: false, sawContent: false,
      stopped: false, lastAssistant: "", when, at: null,
    };
    // A fresh turn starts following the tail; clear any pill left showing
    // from the previous turn (turn_end normally hides it, but a redraw path
    // can leave it up).
    latestBtn.hidden = true;
    box.append(turn.tools);
    startTyping();
  }

  function startTyping() {
    if (!turn || turn.typing) return;
    // Fresh turn (a send): follow the bottom once, after the dots are in.
    turn.fresh = true;
    turn.dotsAt = Date.now();
    // The dots are added after `beginTurn` appended (and scrolled to) the box,
    // so without this the bar's extra height leaves the view a few pixels
    // short of the bottom. Only follow when the reader was already there.
    const bottom = nearBottom();
    const dots = el("div", "typing");
    dots.append(el("span"), el("span"), el("span"));
    turn.typing = dots;
    turn.box.append(dots);
    if (turn.fresh && turn.follow !== "anchored") jumpToBottom();
    else if (bottom) maybeFollowBottom();
  }

  // Called on the first character of the turn — content or reasoning, streamed
  // or buffered. A step that ends in tool calls keeps the dots up, because the
  // model is still working and the box would otherwise be blank.
  function stopTyping() {
    if (!turn || !turn.typing) return;
    turn.typing.remove();
    turn.typing = null;
  }

  // The suggestion tag is scaffolding for the buttons above the composer:
  // the server strips it from stored text and events, but deltas stream raw,
  // so the display hides it here — a complete block, a block still streaming
  // in, and a partial marker at the tail — so the markup never flashes.
  const SUGGEST_OPEN = "<<<suggestions>>>";
  const SUGGEST_CLOSE = "<<<end suggestions>>>";
  function stripSuggestions(text) {
    let s = String(text || "");
    let stripped = false;
    // Every complete block goes, not only the first: the turn's text spans
    // several model steps, and more than one of them can end with a block.
    // The server strips them all too, so the live view matches the stored one.
    for (;;) {
      const open = s.indexOf(SUGGEST_OPEN);
      if (open === -1) break;
      const close = s.indexOf(SUGGEST_CLOSE, open);
      if (close === -1) {
        // The block is still streaming in: hide from the marker on.
        return s.slice(0, open);
      }
      s = s.slice(0, open) + s.slice(close + SUGGEST_CLOSE.length);
      stripped = true;
    }
    // No full marker left: hide a partial one at the tail (from 4 characters,
    // so an ordinary "<" in prose is left alone), then it completes or vanishes.
    const maxPartial = Math.min(SUGGEST_OPEN.length - 1, s.length);
    for (let i = maxPartial; i >= 4; i--) {
      if (s.endsWith(SUGGEST_OPEN.slice(0, i))) {
        s = s.slice(0, s.length - i);
        break;
      }
    }
    // The blocks usually sat on their own lines; do not leave a double gap.
    return stripped ? s.replace(/\n{3,}/g, "\n\n").replace(/\s+$/, "") : s;
  }

  // The answer is one markdown document for the whole turn, so every delta
  // re-renders it rather than appending a second fragment. Replacing the DOM
  // resets the scroll position, so follow the bottom only if the reader was
  // already there.
  function streamAnswer(text) {
    if (!turn) return;
    // A turn can span several model steps, each with its own answer fragment.
    // Separate them so the last line of one step does not become the first
    // line of the next (which would join two markdown paragraphs).
    if (turn.stepBreak && turn.raw.trim()) turn.raw += "\n\n";
    turn.stepBreak = false;
    turn.raw += String(text || "");
    turn.sawContent = true;
    const bottom = nearBottom();
    turn.view.update(stripSuggestions(turn.raw));
    // The re-render replaces the DOM; a bottom-glued view follows it, an
    // anchored one gets its reader's place re-applied on top.
    maybeFollowBottom();
  }

  function ensureReasoning() {
    if (turn.reasoning) return;
    const details = el("details", "reasoning");
    details.append(el("summary", null, "thinking"));
    turn.reasoningBody = el("div", "thinking");
    details.append(turn.reasoningBody);
    turn.box.insertBefore(details, turn.box.firstChild);
    turn.reasoning = details;
  }

  // One message as one node, or nothing for a role the page does not draw.
  // The live window and an archived segment go through this same path, so a
  // page loaded from the archive looks like the conversation did.
  // One tool call as a collapsed block: `→ name` as the summary, and the
  // arguments (a raw JSON string) pretty-printed in the body. Arguments that
  // do not parse are shown raw rather than dropped; empty arguments leave the
  // block with just the summary line. Used by both renderMessage (reload) and
  // the live assistant handler.
  function toolCallBlock(name, argumentsRaw) {
    let args = String(argumentsRaw || "");
    try {
      args = JSON.stringify(JSON.parse(args), null, 2);
    } catch (err) {
      // Not valid JSON — keep the raw string so nothing is lost.
    }
    const details = el("details", "tool");
    details.append(el("summary", "call", "→ " + name));
    if (args) details.append(el("pre", null, args));
    return details;
  }

  function renderMessage(message) {
    if (message.role === "user") {
      const parts = partsOf(message.content);
      const box = el("div", "msg user");
      if (parts.text) box.append(document.createTextNode(parts.text));
      if (parts.images.length) box.append(shots(parts.images));
      if (parts.files.length) box.append(documents(parts.files));
      stamp(box, message.time);
      return box;
    }
    if (message.role === "assistant") {
      // A step that only thought and called a tool has no content, but its
      // thinking is still worth showing on reload — skip only when there is
      // truly nothing to render.
      if (!message.content && !message.reasoning && !message.tool_calls) return null;
      const box = el("div", "msg agent");
      // A stored thinking channel is drawn collapsed, same as the live turn's.
      if (message.reasoning) {
        const details = el("details", "reasoning");
        details.append(el("summary", null, "thinking"));
        details.append(el("div", "thinking", message.reasoning));
        box.append(details);
      }
      if (message.content) box.append(markdownBlob(message.content).node);
      // Stored tool calls: each becomes a collapsed block whose body is the
      // pretty-printed arguments — the same builder the live turn uses.
      if (Array.isArray(message.tool_calls) && message.tool_calls.length) {
        // Same `.tools` grouping the live turn uses, so a reload matches it.
        const tools = el("div", "tools");
        for (const call of message.tool_calls) {
          const name = (call && call.function && call.function.name) || "tool";
          const raw = call && call.function ? call.function.arguments : "";
          tools.append(toolCallBlock(name, raw));
        }
        box.append(tools);
      }
      stamp(box, message.time);
      return box;
    }
    if (message.role === "tool") {
      return toolBlock((message.name || "tool") + " · result", message.content);
    }
    return null;
  }

  // Tool results are stored as their own messages (role "tool"), but the live
  // view accumulates them inside the assistant message's .tools container.
  // This pass groups each run of consecutive tool messages into its preceding
  // assistant message so a reload looks structurally identical to the live
  // turn. A tool message with no preceding assistant stays its own group and
  // renders standalone (defensive; should not happen).
  function groupToolResults(messages) {
    const groups = [];
    for (const message of messages || []) {
      const last = groups[groups.length - 1];
      if (message && message.role === "tool" && last &&
          last.message && last.message.role === "assistant") {
        last.tools.push(message);
        continue;
      }
      groups.push({ message, tools: [] });
    }
    return groups;
  }

  // Consecutive assistant groups that are NOT separated by a user message
  // are one live turn: the server stores one assistant message per model
  // step, but the live turn drew them all into a single box. Merging runs
  // here keeps a reload looking like the turn was; anything that is not an
  // assistant group (a user message, an orphan tool group) ends the run.
  function splitAssistantRuns(groups) {
    const runs = [];
    let run = null;
    for (const group of groups) {
      const message = group && group.message;
      // A scheduled message is a whole turn by itself: no user message sits
      // above it, so it must not be merged into the assistant run before it.
      const scheduled = message && message.role === "assistant" && message.scheduled;
      if (message && message.role === "assistant") {
        if (!run || scheduled) { run = []; runs.push(run); }
        run.push(group);
        if (scheduled) run = null;
        continue;
      }
      run = null;
      if (group) runs.push([group]);
    }
    return runs;
  }

  // One run of assistant groups as ONE box, drawn like the live turn: each
  // step's thinking as its own collapsed block in order, the answer text as
  // one markdown fragment (steps separated by a blank line — the same
  // rule streamAnswer uses), and every step's tool calls and results in a
  // single .tools container in document order. The stamp comes from the
  // run's first message: the live turn stamped from its start event. Any
  // run that is not assistant groups (a user message, an orphan tool
  // group) goes through renderGroup unchanged.
  function renderRun(groups) {
    const firstMessage = groups[0] && groups[0].message;
    if (!firstMessage || firstMessage.role !== "assistant" ||
        groups.some((g) => !g.message || g.message.role !== "assistant")) {
      const out = [];
      for (const group of groups) for (const node of renderGroup(group)) out.push(node);
      return out;
    }
    let reasoningCount = 0;
    let sawContent = false;
    let hasTools = false;
    for (const group of groups) {
      if (group.message && group.message.reasoning) reasoningCount++;
      if (group.message && group.message.content) sawContent = true;
      const calls = group.message && Array.isArray(group.message.tool_calls)
        ? group.message.tool_calls.length : 0;
      if (calls || group.tools.length) hasTools = true;
    }
    // A run with nothing to draw at all: fall back to the plain per-group
    // path so even the degenerate case keeps today's defensive behaviour.
    if (!reasoningCount && !sawContent && !hasTools) {
      const out = [];
      for (const group of groups) for (const node of renderGroup(group)) out.push(node);
      return out;
    }
    const box = el("div", "msg agent");
    for (const group of groups) {
      if (group.message && group.message.reasoning) {
        const details = el("details", "reasoning");
        details.append(el("summary", null, "thinking"));
        details.append(el("div", "thinking", group.message.reasoning));
        box.append(details);
      }
    }
    // The text fragments join with the same blank-line step break the live
    // path uses (skipped when the fragment before is empty).
    const raw = [];
    for (const group of groups) {
      const content = group.message ? group.message.content : "";
      if (!content) continue;
      if (raw.length && raw[raw.length - 1].trim()) raw.push("\n\n");
      raw.push(String(content));
    }
    if (sawContent) box.append(markdownBlob(raw.join("")).node);
    if (hasTools) {
      const tools = el("div", "tools");
      for (const group of groups) {
        if (Array.isArray(group.message && group.message.tool_calls)) {
          for (const call of group.message.tool_calls) {
            const name = (call && call.function && call.function.name) || "tool";
            const args = call && call.function ? call.function.arguments : "";
            tools.append(toolCallBlock(name, args));
          }
        }
        for (const tool of group.tools) {
          tools.append(toolBlock((tool.name || "tool") + " · result", tool.content));
        }
      }
      box.append(tools);
    }
    const first = groups[0] && groups[0].message;
    stamp(box, first ? first.time : undefined);
    return [box];
  }

  // The assistant box's .tools container, built by renderMessage's assistant
  // branch. If the message had no tool_calls there is none yet; create one,
  // inserted before the stamp so the stamp stays the last child.
  function toolsContainer(box) {
    for (const child of Array.from(box.children)) {
      if (child.classList && child.classList.contains("tools")) return child;
    }
    let stampEl = null;
    for (const child of Array.from(box.children)) {
      if (child.classList && child.classList.contains("stamp")) stampEl = child;
    }
    const tools = el("div", "tools");
    if (stampEl) box.insertBefore(tools, stampEl);
    else box.append(tools);
    return tools;
  }

  // One group as DOM nodes: the message's own node, with any grouped tool
  // results folded into its .tools container. If the message drew nothing,
  // its tool results fall back to standalone blocks.
  function renderGroup(group) {
    const nodes = [];
    const node = renderMessage(group.message);
    if (!node) {
      for (const tool of group.tools) {
        const toolNode = renderMessage(tool);
        if (toolNode) nodes.push(toolNode);
      }
      return nodes;
    }
    if (group.tools.length) {
      const tools = toolsContainer(node);
      for (const tool of group.tools) {
        tools.append(toolBlock((tool.name || "tool") + " · result", tool.content));
      }
    }
    nodes.push(node);
    return nodes;
  }

  function renderTranscript(messages) {
    // The record is drawn whole. Kept for compatibility with a page that has
    // loaded an archived page: those stay above the live part.
    log.replaceChildren(historyTop, ...historyNodes());
    for (const run of splitAssistantRuns(groupToolResults(messages))) {
      for (const node of renderRun(run)) append(node);
    }
  }

  // -- share-target registration diagnostic ---------------------------------
  // Share targets only work if the browser registered them at install time.
  // This logs what the page's registration actually holds, so a missing share
  // target can be told apart from a browser that never registered one. Visit
  // the page with #sharedebug in the URL to print it to the console.
  async function shareDebug() {
    if (!location.hash.includes("sharedebug")) return;
    const lines = [];
    try {
      const reg = await navigator.serviceWorker.getRegistration();
      lines.push("registration: " + (reg ? "yes, scope " + reg.scope : "none"));
      if (reg) {
        const man = await fetch("/manifest.webmanifest", { cache: "no-store" });
        const data = await man.json();
        lines.push("manifest share_target: " +
                   JSON.stringify(data.share_target || null));
        lines.push("manifest start_url: " + data.start_url);
        lines.push("manifest scope: " + data.scope);
      }
      lines.push("secure context: " + window.isSecureContext);
      lines.push("UserAgent: " + navigator.userAgent);
    } catch (err) {
      lines.push("diagnostic failed: " + err);
    }
    console.log("[sharedebug]\n" + lines.join("\n"));
    hint(lines.join(" · "));
  }
  shareDebug();

  // -- shared files (installed app) ---------------------------------------- //

  // The manifest registers a share target: sharing an image (e.g. a screenshot)
  // to the installed app POSTs a multipart form to /?share=1, which the service
  // worker intercepts, stashes the file, and redirects here. Reading it back is
  // a cache entry the worker wrote. A browser tab that is not the installed app
  // never sees these launches.
  async function takeSharedFile() {
    const params = new URLSearchParams(location.search);
    if (params.get("shared") !== "1") return;
    // Drop the share flag only: `chat` names the open chat and has to stay.
    params.delete("shared");
    const query = params.toString();
    history.replaceState(null, "", location.pathname + (query ? "?" + query : ""));
    if (!("caches" in window)) return;
    try {
      const cache = await caches.open("miniagent-shared");
      const response = await cache.match("/__shared_file");
      if (!response) return;
      await cache.delete("/__shared_file");
      const file = await response.file ? await response.file() : null;
      if (file) await addAttachments([file]);
    } catch (err) {
      // A stale or unreadable entry is not worth a visible error.
    }
  }
  takeSharedFile();

  // -- scroll-back -------------------------------------------------------- //

  // Compaction drops messages; the archive keeps them. Those messages are
  // display only — loading a page never puts anything back into the prompt.
  // Pages are whole segments and are contiguous, so the cursor is just the
  // lowest sequence number the page already holds.
  const HISTORY_PAGE = 3;   // segments per request
  const HISTORY_MAX = 10;   // pages kept in the DOM; the archive is on disk
  // How long the typing dots show before the fetch starts on scroll up.
  const HISTORY_WAIT = 500;
  const scrollBack = { pages: [], done: false, loading: false,
                       timer: null, controller: null };
  // The scroll-back cursor before any page is loaded: the sequence number of
  // the oldest segment `/transcript` already drew, so the first scroll-back
  // fetch asks for the segments *older* than those and never re-renders them.
  // Set from each `/transcript` response's `oldest_segment`.
  let historyCursor = null;
  const historyTop = el("div", "history-more");
  const historyHint = el("span", null, "scroll up to load earlier messages");
  const historyDots = el("div", "typing");
  historyDots.append(el("span"), el("span"), el("span"));
  historyDots.hidden = true;
  historyTop.append(historyHint, historyDots);

  function setHistoryWaiting(on) {
    historyDots.hidden = !on;
    historyHint.hidden = on;
  }

  // Stop a pending or running load: the reader scrolled back down, or the
  // chat changed. What was already loaded stays.
  function cancelHistoryLoad() {
    if (scrollBack.timer) {
      clearTimeout(scrollBack.timer);
      scrollBack.timer = null;
    }
    if (scrollBack.controller) {
      scrollBack.controller.abort();
      scrollBack.controller = null;
    }
    scrollBack.loading = false;
    setHistoryWaiting(false);
  }

  function historyNodes() {
    return scrollBack.pages.flatMap((page) => page.nodes);
  }

  // A page is labelled from the segment header, not from a message's time:
  // not every message is guaranteed to carry one.
  function rangeText(segment) {
    const first = Date.parse(segment.from || "");
    const last = Date.parse(segment.to || "");
    const from = Number.isNaN(first) ? "" : stampText(first / 1000);
    const to = Number.isNaN(last) ? "" : stampText(last / 1000);
    if (!from && !to) return "archived · segment " + segment.seq;
    if (!from || from === to) return "archived · " + (to || from);
    return "archived · " + from + " – " + to;
  }

  function renderSegment(segment) {
    const nodes = [el("div", "note history-label", rangeText(segment))];
    for (const group of groupToolResults(segment.messages || [])) {
      for (const node of renderGroup(group)) nodes.push(node);
    }
    return nodes;
  }

  function resetHistory() {
    cancelHistoryLoad();
    scrollBack.pages = [];
    scrollBack.done = false;
    historyCursor = null;
    historyTop.hidden = false;
  }

  // The sentinel entered the viewport: wait half a second with the dots
  // going, then fetch. A scroll back down cancels the wait or the fetch.
  function requestHistory() {
    if (scrollBack.loading || scrollBack.done || closing) return;
    scrollBack.loading = true;
    setHistoryWaiting(true);
    scrollBack.timer = setTimeout(() => {
      scrollBack.timer = null;
      loadHistory();
    }, HISTORY_WAIT);
  }

  async function loadHistory() {
    if (scrollBack.done || closing) {
      scrollBack.loading = false;
      setHistoryWaiting(false);
      return;
    }
    const controller = new AbortController();
    scrollBack.controller = controller;
    try {
      // Once a page is loaded the cursor is its lowest seq; before that it is
      // the oldest segment `/transcript` already drew (or nothing, when there
      // are no segments yet). Either way the fetch returns only older pages.
      const before = scrollBack.pages.length
        ? "&before=" + scrollBack.pages[0].seq
        : (historyCursor !== null ? "&before=" + historyCursor : "");
      const response = await fetch(
        chatUrl("/history?limit=" + HISTORY_PAGE + before),
        { cache: "no-store", signal: controller.signal });
      if (response.status === 401) return signedOut();
      if (!response.ok) throw new Error(response.status + " " + response.statusText);
      const data = await response.json();
      if (controller.signal.aborted) return;
      const segments = data.segments || [];
      if (!segments.length) {
        scrollBack.done = true;
        historyTop.hidden = true;
        return;
      }
      // The server answers newest first; the page wants oldest first, above
      // what it already holds. Hold the reader's place while the height grows.
      const saved = log.scrollHeight - log.scrollTop;
      const loaded = segments.slice().reverse().map((segment) =>
        ({ seq: segment.seq, nodes: renderSegment(segment) }));
      scrollBack.pages.unshift(...loaded);
      const fragment = document.createDocumentFragment();
      for (const node of loaded.flatMap((page) => page.nodes)) fragment.append(node);
      // A newly loaded page is older than every loaded page, so it belongs
      // directly under the sentinel. The reference has to be the sentinel: a
      // node from `loaded` is not in the document yet.
      historyTop.after(fragment);
      log.scrollTop = log.scrollHeight - saved;
      // Cap what the DOM carries. Drop the page nearest the live window: the
      // reader is scrolling away from it, and recent context is still there.
      while (scrollBack.pages.length > HISTORY_MAX) {
        const page = scrollBack.pages.pop();
        for (const node of page.nodes) node.remove();
      }
      if (!data.more) {
        scrollBack.done = true;
        historyTop.hidden = true;
      }
    } catch (err) {
      // Aborted or failed: keep what is loaded; the sentinel is still in the
      // page, so leaving and re-entering it retries.
    } finally {
      if (scrollBack.controller === controller) {
        scrollBack.controller = null;
        scrollBack.loading = false;
        setHistoryWaiting(false);
      }
    }
  }

  // The sentinel is the first child of the log: when it enters the viewport,
  // the reader has reached the top of what is loaded and wants an older page.
  // When it leaves the viewport, the reader scrolled back down: stop.
  const historyWatch = new IntersectionObserver((entries) => {
    if (entries.some((entry) => entry.isIntersecting)) requestHistory();
    else cancelHistoryLoad();
  }, { root: log, rootMargin: "150px 0px 0px 0px" });
  historyWatch.observe(historyTop);

  // -- events ------------------------------------------------------------- //

  const handlers = {
    start(ev) {
      clearSuggestions();
      hideSlash();
      beginTurn(ev.task || "", ev.images || [], ev.files || [], ev.time);
      setBusy(true);
      showStop(true);
      setState("working", "busy");
    },

    // A reply is coming (onboarding sends several in a row): show the dots in
    // a fresh bubble until the matching `assistant` event lands.
    typing(ev) {
      if (!turn) beginTurn("", [], [], ev.time);
      startTyping();
    },

    // Suggested next steps: buffered here and drawn at turn_end — the cards
    // belong to a finished turn, not to a running one. Nothing is sent until
    // a card is clicked.
    suggest(ev) {
      pendingSuggest = Array.isArray(ev.actions) ? ev.actions : [];
    },

    delta(ev) {
      if (!turn) beginTurn("");
      // If the dots never got a frame on screen (fast first token), the
      // startTyping jump still applies - do it once, before content lands.
      if (turn.fresh) {
        turn.fresh = false;
        if (turn.follow !== "anchored") jumpToBottom();
      }
      stopTyping();
      if (ev.kind === "reasoning") {
        ensureReasoning();
        addText(turn.reasoningBody, ev.text);
        turn.stepReasoned = true;
      } else {
        streamAnswer(ev.text);
        turn.stepStreamed = true;
      }
    },

    assistant(ev) {
      if (!turn) beginTurn("", [], [], ev.time);
      if (!turn.at) turn.at = Number(ev.time) || null;
      // Streamed text already landed via deltas; only the buffered provider
      // has to be drawn here.
      let drew = false;
      if (!turn.stepStreamed && ev.content) {
        streamAnswer(ev.content);
        drew = true;
      }
      if (!turn.stepReasoned && ev.reasoning) {
        ensureReasoning();
        addText(turn.reasoningBody, ev.reasoning);
        drew = true;
      }
      if (drew) stopTyping();
      turn.lastAssistant = ev.content || "";
      for (const tc of ev.tool_calls || []) {
        // A mid-deployment page or an old cached shell may still see the
        // plain-string shape; handle both.
        const name = (typeof tc === "string") ? tc : (tc.name || "tool");
        const args = (typeof tc === "string") ? "" : (tc.arguments || "");
        turn.tools.append(toolCallBlock(name, args));
      }
      // Step boundary: the next step streams into its own answer fragment.
      turn.stepStreamed = false;
      turn.stepReasoned = false;
      turn.stepBreak = true;
    },

    tool_result(ev) {
      if (!turn) beginTurn("");
      turn.tools.append(toolBlock((ev.name || "tool") + " · result", ev.result));
    },

    tool_skipped(ev) {
      if (!turn) beginTurn("");
      turn.tools.append(el("div", "call", "↺ " + ev.name + " · duplicate call, already in context"));
    },

    loop_warning(ev) {
      // The doom-loop ladder: observe@2 warns, block@3 refuses the call,
      // stop@6 (the `stop` event below) ends the turn.
      if (!turn) beginTurn("");
      const what = ev.action === "block" ? "blocked — the harness refused it"
        : ev.action === "stop" ? "repeated again — ending the turn"
        : "stop if it happens again";
      turn.tools.append(el("div", "note",
        "repeated identical call: " + (ev.name || "tool") + " (x" + ev.count + ") — " + what));
    },

    final(ev) {
      if (!turn) beginTurn("");
      const text = ev.content || "";
      // `final` repeats the last step's content, which was already drawn either
      // as deltas or by `assistant`. Draw it only when neither happened.
      if (!turn.sawContent && text && text !== turn.lastAssistant) {
        streamAnswer(text);
        stopTyping();
      }
    },

    stop(ev) {
      // `cancelled` is the stop button; `max_steps` is the step budget;
      // `doom_loop` is the harness breaking a repeated identical tool call.
      // The dots promise more text, so they go: in their place, a line inside
      // the bubble saying the answer ended early. It is drawn, not transcript,
      // so a reload shows the answer alone.
      stopTyping();
      if (ev.reason === "cancelled") {
        if (!turn) return;
        turn.stopped = true;
        const bottom = nearBottom();
        turn.box.append(el("div", "note", "response was stopped"));
        if (bottom) maybeFollowBottom();
        return;
      }
      // The stored assistant message that follows explains the stop in plain
      // words; this line only marks where the live answer ended.
      const label = ev.reason === "max_steps"
        ? "step limit reached after " + ev.steps + " steps"
        : ev.reason === "doom_loop"
        ? "stopped after " + ev.steps + " steps: the same tool call kept repeating"
        : "stopped after " + ev.steps + " steps (" + ev.reason + ")";
      append(el("div", "note", label));
    },

    error(ev) {
      clearSuggestions();
      append(el("div", "msg error", ev.message || "error"));
    },

    turn_end(ev) {
      setBusy(false);
      showStop(false);
      setState("ready", "ok");
      // Draw the turn's suggestion (if it offered one) after clearing, so a
      // new turn's stale cards never survive and these are the freshest. Only
      // a turn that ended on its answer offers them: a stopped, step-limited,
      // doom-looped or failed turn leaves no cards behind.
      const finished = ev.stop_reason === "final_answer" ||
        ev.stop_reason === "scheduled";
      const offered = ev.ok && finished ? pendingSuggest : null;
      clearSuggestions();
      if (offered && offered.length) renderSuggestions(offered);
      // The pill follows the reader's position now, not the turn: it stays up
      // if the turn ended while they were scrolled away from the tail.
      syncLatestBtn();
      stopTyping();  // a turn that produced no text must not leave dots behind
      // A turn that said nothing (a failed one) gets no timestamp under an
      // empty bubble. Otherwise the stamp goes last, below any tool results.
      // The copy button's label is text too, so ask the turn what it actually
      // produced instead of asking the box (an empty failed turn shows none).
      // A stopped turn is kept even with no text: the note is the bubble.
      if (turn && (turn.raw.trim() || turn.tools.children.length ||
                   turn.reasoning || turn.stopped)) {
        stamp(turn.box, turn.at || turn.when);
      } else if (turn) {
        // A failed turn that drew nothing leaves an invisible box; drop it
        // rather than leave a gap in the transcript.
        turn.box.remove();
      }
      turn = null;
      // A failed turn stays in the transcript (flagged, so the model never
      // sees it), so there is nothing to re-read: the page is append-only and
      // the error sentence is simply appended. A provider failure's raw text
      // is a URL and a socket exception; that is in the server log now, and
      // the chat gets a sentence a person can read.
      if (!ev.ok) {
        append(el("div", "msg error", ev.stop_reason === "provider_error"
          ? "Model provider failed."
          : (ev.error || "the turn did not finish")));
      }
    },

    reset() {
      // The record was cleared on purpose: there is nothing to scroll back to
      // in this chat, so the sentinel stays hidden until a reload asks again.
      resetHistory();
      scrollBack.done = true;
      historyTop.hidden = true;
      pendingNotes = [];
      clearSuggestions();
      log.replaceChildren(historyTop);
      turn = null;
      closing = false;
      setBusy(false);
      showStop(false);
    },

    compact(ev) {
      // Compaction trims only the model's context — the transcript on screen
      // is append-only and untouched, so there is nothing to re-read and no
      // redraw (the resync this used to do is what made messages appear to
      // vanish). The note is a live-only UI artifact, not a transcript
      // message: it is drawn at the current point and is gone after a reload.
      // If a redraw happens to be in flight, queue it so it is drawn when
      // that finishes instead of being wiped by it.
      queueNote(ev);
      if (!resyncing) flushNotes(Number.MAX_SAFE_INTEGER);
    },

    gap() {
      // The replay ring aged past this window's position. While a turn is
      // running the page must stay append-only: the stream keeps running and
      // the seq dedupe in openStream makes any later replay safe, so nothing
      // is redrawn — a resync here used to wipe the in-progress bubble.
      // Between turns a gap still means the page lost the thread, and a
      // re-read is the way back to the server's state.
      if (busy) return;
      resync();
    },

    shutdown(ev) {
      closing = true;
      closeStream();
      setBusy(false);
      showStop(false);
      setState("stopped", "bad");
      append(el("div", "note", ev.message || "server stopped"));
    },
  };

  function queueNote(ev) {
    if (!ev.notice) return;
    // Dedupe on sequence number: a compact event replayed after a resync is
    // the same notice, not a second compaction.
    pendingNotes = pendingNotes.filter((note) => note.seq !== ev.seq);
    pendingNotes.push({ seq: ev.seq, message: ev.notice });
  }

  function flushNotes(since) {
    const waiting = [];
    for (const note of pendingNotes) {
      // A note newer than this transcript has not been applied yet; the stream
      // will replay its `compact` event, so keep it for the next re-read.
      if (typeof note.seq === "number" && note.seq > since) {
        waiting.push(note);
        continue;
      }
      append(el("div", "note", note.message));
    }
    pendingNotes = waiting;
  }

  // -- switching chats ---------------------------------------------------- //

  // The URL names the open chat, so reload, bookmark and back all work, and a
  // link can point at one chat. Replaced rather than pushed when the page is
  // only confirming the chat the server chose, so Back does not bounce.
  function setUrlChat(id, push) {
    const url = new URL(location.href);
    if (id) url.searchParams.set("chat", id);
    else url.searchParams.delete("chat");
    const next = url.pathname + url.search + url.hash;
    if (push) history.pushState({ chat: id }, "", next);
    else history.replaceState({ chat: id }, "", next);
  }

  // Everything on screen belongs to the chat that is open, so a switch throws
  // it away and asks the new chat for its transcript. Nothing is carried over:
  // a turn, its suggestions and the scroll-back pages are all per chat.
  function openChat(id, push = true) {
    if (!id || id === currentChat) return;
    if (todoWidget) todoWidget.close();
    currentChat = id;
    chatGeneration += 1;
    setUrlChat(id, push);
    closeStream();
    closing = false;
    turn = null;
    pendingNotes = [];
    clearSuggestions();
    resetHistory();
    log.replaceChildren(historyTop);
    setBusy(false);
    showStop(false);
    syncLatestBtn();
    setState("loading", "busy");
    restoreDraft();
    loadEffort();
    resync();
  }

  window.addEventListener("popstate", () => {
    const id = new URLSearchParams(location.search).get("chat") || "";
    if (id && id !== currentChat) openChat(id, false);
  });

  // -- stream ------------------------------------------------------------- //

  function closeStream() {
    if (stream) {
      stream.close();
      stream = null;
    }
  }

  function openStream(since) {
    closeStream();
    lastSeq = since;
    const source = new EventSource(chatUrl("/events?since=" + encodeURIComponent(since)));
    stream = source;
    for (const name of EVENTS) {
      source.addEventListener(name, (message) => {
        if (stream !== source) return;
        let record;
        try {
          record = JSON.parse(message.data);
        } catch (err) {
          return;
        }
        // A reconnect replays from the same `since`, and a gap replays from
        // further back, so sequence numbers are what keep this idempotent.
        if (typeof record.seq === "number") {
          if (record.event !== "gap" && record.seq <= lastSeq) return;
          if (record.seq > lastSeq) lastSeq = record.seq;
        }
        const handler = handlers[record.event];
        if (handler) handler(record);
      });
    }
    source.onopen = () => {
      if (stream !== source) return;
      setState(busy ? "working" : "ready", busy ? "busy" : "ok");
    };
    source.onerror = () => {
      if (stream !== source || closing) return;
      setState("reconnecting", "bad");
      scheduleResync();
    };
  }

  function scheduleResync() {
    if (resyncTimer || closing) return;
    resyncTimer = setTimeout(() => {
      resyncTimer = null;
      resync();
    }, 2000);
  }

  // The only way back to the server's state: read the transcript, then listen
  // from where it says to start. Used on load, after a gap while idle, and
  // when the stream drops (a restarted server reuses sequence numbers). Never
  // while a turn is running — the log is append-only during a turn.
  async function resync(failure) {
    if (resyncing || closing) return;
    // Append-only invariant: while a turn is running the log is never
    // replaced. `/transcript` deliberately stops short of the in-progress
    // turn, so a resync mid-turn would wipe the bubble being streamed into.
    // The only full redraws left are the initial page load (which runs while
    // idle) and the reset handler.
    if (busy) return;
    resyncing = true;
    const generation = chatGeneration;
    setState("loading", "busy");
    try {
      const response = await fetch(chatUrl("/transcript"), { cache: "no-store" });
      if (response.status === 401) return signedOut();
      if (!response.ok) throw new Error(response.status + " " + response.statusText);
      const data = await response.json();
      // The chat was switched while this read was in flight: this answer is
      // about the chat that is no longer open. Drop it and read again, so the
      // page ends up on the chat that is on screen, not the previous one.
      if (generation !== chatGeneration) {
        resyncing = false;
        resync();
        return;
      }
      // The oldest segment this response drew becomes the scroll-back cursor,
      // so the first scroll-up fetches only the segments older than these.
      historyCursor = typeof data.oldest_segment === "number"
        ? data.oldest_segment : null;
      // `complete` means the server drew every archived segment, so there is
      // no older page to scroll back to: hide the sentinel instead of offering
      // one that would draw messages already on screen.
      if (data.complete) {
        scrollBack.done = true;
        historyTop.hidden = true;
      }
      // Hold the reader's place through the redraw. A resync mid-stream (a
      // dropped connection) used to snap everyone back to the tail, dragging
      // a reader who had scrolled up straight back down.
      const wasBottom = nearBottom();
      const savedTop = log.scrollTop;
      renderTranscript(data.messages || []);
      turn = null;
      // The last turn's suggestion cards live in the session, not in the
      // transcript (the tag is stripped from the stored answer), so put them
      // back: a reload still offers the step the answer ended on. A running
      // turn reports none, and its `start` event clears these.
      clearSuggestions();
      if (Array.isArray(data.suggestions) && data.suggestions.length) {
        renderSuggestions(data.suggestions);
      }
      syncLatestBtn();  // the redraw replaced the anchored turn; the pill
                        // follows where the reader actually is
      setBusy(!!data.busy);
      showStop(!!data.busy);
      setState(data.busy ? "working" : "ready", data.busy ? "busy" : "ok");
      // Kept for callers that hand a sentence to draw after the redraw; a
      // failed turn no longer resyncs (see the turn_end handler).
      if (failure) append(el("div", "msg error", failure));
      // While a turn runs, `since` is the start of that turn and the transcript
      // stops short of it — so the turn arrives once, from the stream.
      const since = Number(data.since) || 0;
      openStream(since);
      // A compaction notice describes the transcript just drawn, so it goes
      // below it; drawing it before the re-read would let that wipe it.
      flushNotes(since);
      if (wasBottom) log.scrollTop = log.scrollHeight;
      else log.scrollTop = Math.min(savedTop,
                                     Math.max(0, log.scrollHeight - log.clientHeight));
    } catch (err) {
      setState("offline", "bad");
      scheduleResync();
    } finally {
      // A stale read handed the work to the newer one, which owns the flag.
      if (generation === chatGeneration) resyncing = false;
    }
  }

  // -- local commands ----------------------------------------------------- //

  const num = (value) => Number(value || 0).toLocaleString();

  function contextReport(data) {
    const context = data.context || { chars: 0, tokens: 0, sections: [] };
    const rows = context.sections || [];
    const width = Math.max(5, ...rows.map((row) => String(row.label).length));
    const lines = [
      "context  " + (context.messages ?? data.messages) + " messages, " +
        num(context.chars) + " chars ~ " + num(context.tokens) + " tokens",
      "",
    ];
    for (const row of rows) {
      lines.push(
        "  " + String(row.label).padEnd(width) +
        "  " + String(row.count).padStart(4) +
        "  " + num(row.chars).padStart(8) + " chars" +
        "  ~" + num(row.tokens).padStart(6) + " tok"
      );
    }
    lines.push(
      "  " + "total".padEnd(width) + "  " + " ".repeat(4) +
      "  " + num(context.chars).padStart(8) + " chars" +
      "  ~" + num(context.tokens).padStart(6) + " tok"
    );
    if (context.limit_tokens > 0) {
      // How close this conversation is to being summarised, since it is the
      // one number here that changes what happens next.
      lines.push(
        "",
        "will compact at " + num(context.compact_at) + " of " +
          num(context.limit_tokens) + " tokens (" +
          Math.round((context.compact_at / context.limit_tokens) * 100) + "%)"
      );
    }
    lines.push(
      "",
      "tokens: " + String(context.token_source || "estimate: chars / 4") +
        "; JSON framing and chat-template tokens are not counted"
    );
    return lines.join("\n");
  }

  function note(title, text, footer) {
    const box = el("div", "msg agent context");
    box.append(el("div", "note",
                   title + " · " + (footer || "answered locally, not sent to the model")));
    box.append(el("pre", null, text));
    append(box);
    // A slash command is a question the reader asked, so its answer is where
    // they want to be — unlike a streamed delta, this follows even from an
    // anchored position, and lifts the anchor so the next delta does not
    // drag the view back up to where the turn had pinned it.
    if (turn && turn.follow === "anchored") turn.follow = "bottom";
    jumpToBottom();
  }

  function duration(seconds) {
    const total = Math.max(0, Math.round(Number(seconds) || 0));
    const hours = Math.floor(total / 3600);
    const minutes = Math.floor((total % 3600) / 60);
    if (hours) return hours + "h " + String(minutes).padStart(2, "0") + "m";
    if (minutes) return minutes + "m " + String(total % 60).padStart(2, "0") + "s";
    return total + "s";
  }

  async function fetchStatus() {
    const response = await fetch(chatUrl("/status"), { cache: "no-store" });
    if (!response.ok) throw new Error(response.status + " " + response.statusText);
    return response.json();
  }

  // Both /status and /context are questions about the transcript, not to the
  // model — the same reason the CLI answers them locally: a turn would cost a
  // request and grow the context it is reporting on. They work while another
  // window's turn is running, since neither touches the turn lock.
  async function showContext() {
    try {
      note("/context", contextReport(await fetchStatus()));
    } catch (err) {
      append(el("div", "msg error", "/context failed: " + err.message));
    }
  }

  async function showStatus() {
    try {
      const data = await fetchStatus();
      const context = data.context || {};
      // No "owner" line: this page never holds a lease. What matters here is
      // whether a turn is running, which is shared by every window.
      note("/status", [
        "status   " + (data.state || "?") + ", up " + duration(data.uptime) +
          (data.busy ? " · a turn is running" : " · idle"),
        "  model     " + (data.model || "?"),
        "  context   " + (context.messages ?? data.messages ?? 0) +
          " messages, " + num(context.chars) + " chars ~" +
          num(context.tokens) + " tokens (estimate)",
      ].join("\n"));
    } catch (err) {
      append(el("div", "msg error", "/status failed: " + err.message));
    }
  }

  async function resetConversation() {
    try {
      const response = await fetch(chatUrl("/reset"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
      });
      // 202 clears every window through the `reset` event, so there is nothing
      // to draw here — drawing a note would be wiped by that same event.
      if (response.ok) return;
      if (response.status === 409) {
        hint("a turn is running — /reset once it finishes");
      } else if (response.status === 503) {
        hint("server is shutting down");
      } else {
        hint("/reset refused (" + response.status + ")");
      }
    } catch (err) {
      hint("server unreachable");
    }
  }

  // Restart the server in place so code changes on disk take effect. The
  // server re-execs itself and this page's stream drops; the resync that
  // follows the drop reconnects to the fresh process, so the conversation
  // and the signed-in cookie both survive the swap.
  async function restartServer() {
    try {
      const response = await fetch("/restart", { method: "POST" });
      if (response.ok) {
        note("/restart", "restarting the server in place — the page will " +
          "reconnect to the fresh process in a moment.", "reloading");
        setState("restarting", "busy");
        // Stop the stream from auto-resyncing before the server is gone; the
        // reload handler re-execs, and the drop below is what we want to
        // trigger the reconnect once the new process is up.
        closing = true;
        closeStream();
        setTimeout(() => { closing = false; resync(); }, 2500);
        return;
      }
      if (response.status === 401) return signedOut();
      if (response.status === 409) {
        hint("a turn is running — /restart once it finishes");
      } else if (response.status === 503) {
        hint("server is shutting down");
      } else {
        hint("/restart refused (" + response.status + ")");
      }
    } catch (err) {
      // The server may already be gone mid-restart; treat a fetch failure as
      // "restarting" rather than an error, and try to reconnect shortly.
      setState("restarting", "busy");
      closing = true;
      closeStream();
      setTimeout(() => { closing = false; resync(); }, 2500);
    }
  }

  // The one table of commands the page knows. runCommand, the /help text and
  // the composer's autocomplete popup all read from it, so they cannot drift.
  const COMMANDS = [
    { cmd: "/status", desc: "session state, model, and how big the context is" },
    { cmd: "/context", desc: "context broken down by section" },
    { cmd: "/reset", desc: "discard the conversation (refused while a turn runs)" },
    { cmd: "/restart", desc: "restart the server in place (picks up code changes)" },
    { cmd: "/help", desc: "this", aliases: ["/?"] },
    { cmd: "/shutdown", desc: "stop the server (this page has no token; explains how)" },
    { cmd: "/detach", desc: "leave without stopping",
      aliases: ["/exit", "/quit"] },
  ];

  // Rendered from the same table the popup reads, so /help cannot drift.
  const COMMAND_HELP = COMMANDS.map((entry) =>
    "  " + entry.cmd.padEnd(10) + entry.desc).join("\n") +
    "\n\nAnything else is sent to the model. Closing the tab is this page's /detach;\n" +
    "the conversation stays in the server either way.";

  // -- slash-command autocomplete ------------------------------------------ //
  // The popup sits above the composer like the suggestion row: outside #log,
  // so it never scrolls with the transcript. It only opens while the value is
  // a bare slash prefix — a leading "/" with no whitespace — so paths and
  // mid-sentence slashes are never touched. Labels come from the local command
  // table only, but are still built with textContent, never innerHTML.
  const slashPop = el("div", "slash-pop");
  slashPop.hidden = true;
  slashPop.setAttribute("role", "listbox");
  slashPop.setAttribute("aria-label", "slash commands");
  form.before(slashPop);
  let slashMatches = [];   // every spelling to offer: canonicals and aliases
  let slashIndex = -1;     // highlighted row, or -1 for none
  let slashValue = null;    // the value the popup was last filtered on

  function hideSlash() {
    slashPop.replaceChildren();
    slashPop.hidden = true;
    slashMatches = [];
    slashIndex = -1;
    slashValue = null;
    textEl.removeAttribute("aria-expanded");
    textEl.removeAttribute("aria-activedescendant");
  }

  function completeSlash(i) {
    const entry = slashMatches[i];
    if (!entry) return;
    textEl.value = entry.cmd + " ";
    hideSlash();
    textEl.focus();
  }

  function moveSlash(step) {
    if (!slashMatches.length) return;
    slashIndex = ((slashIndex + step) % slashMatches.length
      + slashMatches.length) % slashMatches.length;
    paintSlash();
  }

  function paintSlash() {
    const rows = slashPop.children;
    for (let i = 0; i < rows.length; i++) {
      rows[i].classList.toggle("selected", i === slashIndex);
    }
    if (slashIndex >= 0 && rows[slashIndex]) {
      textEl.setAttribute("aria-activedescendant", rows[slashIndex].id);
    } else {
      textEl.removeAttribute("aria-activedescendant");
    }
  }

  // Reads the textarea and shows or hides the popup to match. Returns true
  // when the popup is open, which is when Enter completes instead of sending.
  function updateSlash(force) {
    const value = textEl.value;
    // keydown fires before the character lands; filtering the same value twice
    // would rebuild the rows and drop the highlighted index under Enter.
    if (!force && value === slashValue) return !slashPop.hidden;
    slashValue = value;
    if (!value.startsWith("/") || /\s/.test(value)) {
      hideSlash();
      return false;
    }
    const typed = value.toLowerCase();
    slashMatches = [];
    for (const entry of COMMANDS) {
      for (const spelling of [entry.cmd].concat(entry.aliases || [])) {
        if (spelling.startsWith(typed)) slashMatches.push({ cmd: spelling, desc: entry.desc });
      }
    }
    if (!slashMatches.length) {
      hideSlash();
      return false;
    }
    const frag = document.createDocumentFragment();
    slashMatches.forEach((entry, i) => {
      const row = el("div", "slash-row");
      row.id = "slash-opt-" + i;
      row.setAttribute("role", "option");
      row.append(el("span", "slash-cmd", entry.cmd),
                 el("span", "slash-desc", entry.desc));
      // mousedown fires before the textarea blurs, and completes before the
      // click, so picking a row with the mouse works too.
      row.addEventListener("mousedown", (event) => {
        event.preventDefault();
        completeSlash(i);
      });
      frag.append(row);
    });
    slashPop.replaceChildren(frag);
    slashPop.hidden = false;
    textEl.setAttribute("aria-expanded", "true");
    // Keep the first match highlighted only if it still matches the typed text.
    slashIndex = -1;
    return true;
  }

  function slashIsOpen() {
    return !slashPop.hidden;
  }

  // keydown fires before the character lands, so the filter runs here: the
  // popup tracks the value as typed (and paste or a restored draft included),
  // hiding itself the moment the text has a space or matches nothing.
  textEl.addEventListener("input", () => { updateSlash(); });

  // Mirrors agentctl's prompt, minus what a tab cannot do: it holds no lease to
  // detach, and /shutdown needs the bearer token this page does not have.
  function runCommand(text) {
    const name = text.split(/\s+/)[0].toLowerCase();
    if (name === "/help" || name === "/?") {
      note("/help", COMMAND_HELP);
    } else if (name === "/context") {
      showContext();
    } else if (name === "/status") {
      showStatus();
    } else if (name === "/reset") {
      resetConversation();
    } else if (name === "/restart") {
      restartServer();
    } else if (name === "/shutdown") {
      note("/shutdown", "stop the server from the machine it runs on:\n" +
        "  python3 agentctl.py stop        (or Ctrl-C in its terminal)\n\n" +
        "/shutdown needs the bearer token, which this page deliberately has no way to hold.",
        "handled locally");
    } else if (name === "/detach" || name === "/exit" || name === "/quit") {
      note(name, "nothing to detach: this page holds no lease. Close the tab —\n" +
        "the conversation keeps running in the server and comes back when you reopen it.",
        "handled locally");
    } else {
      return false;  // unknown slash text goes to the model, same as the CLI
    }
    return true;
  }

  // -- sending ------------------------------------------------------------ //

  // Images go up byte for byte, like documents: no canvas, no re-encode. The
  // server sniffs the bytes and caps them; what the canvas round trip used to
  // do — downscale, convert to JPEG — is the sender's call now, so a phone
  // photo arrives at its original quality.
  function readImage(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(reader.result);
      reader.onerror = () => reject(new Error("could not read that image"));
      reader.readAsDataURL(file);
    });
  }

  // A document goes up byte for byte: no canvas, no re-encode, because the
  // server has to see the real file to classify its pages.
  function readDocument(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(reader.result);
      reader.onerror = () => reject(new Error("could not read that file"));
      reader.readAsDataURL(file);
    });
  }

  function hasDocumentExtension(name) {
    const lower = String(name || "").toLowerCase();
    return DOC_EXTS.some((ext) => lower.endsWith(ext.toLowerCase()));
  }

  function isDocument(file) {
    return DOC_MIMES.has(file.type || "") || hasDocumentExtension(file.name);
  }

  async function addAttachments(files) {
    const chosen = [...files];
    const docs = chosen.filter(isDocument);
    const images = chosen.filter((file) => !isDocument(file) &&
      (file.type || "").startsWith("image/"));
    const unsupported = chosen.filter((file) => !isDocument(file) &&
      !(file.type || "").startsWith("image/"));
    if (unsupported.length) {
      hint("cannot attach " + (unsupported[0].name || "that file") +
        " — use " + describeFormats() + " file");
    }
    const imagesRoom = MAX_IMAGES - pending.filter((item) => item.kind === "image").length;
    const docsRoom = MAX_FILES - pending.filter((item) => item.kind === "document").length;
    if (images.length && imagesRoom <= 0) hint("up to " + MAX_IMAGES + " images per message");
    if (docs.length && docsRoom <= 0) hint("up to " + MAX_FILES + " documents per message");
    for (const file of images.slice(0, Math.max(0, imagesRoom))) {
      if (file.size > MAX_IMAGE_BYTES) {
        hint(file.name + " is larger than " +
          Math.round(MAX_IMAGE_BYTES / (1024 * 1024)) + " MB");
        continue;
      }
      try {
        pending.push({ kind: "image", data: await readImage(file),
                       name: file.name || "image" });
      } catch (err) {
        hint("could not read that image: " + err.message);
      }
    }
    for (const file of docs.slice(0, Math.max(0, docsRoom))) {
      if (file.size > MAX_DOC_BYTES) {
        hint(file.name + " is larger than " +
          Math.round(MAX_DOC_BYTES / (1024 * 1024)) + " MB");
        continue;
      }
      try {
        pending.push({ kind: "document", data: await readDocument(file),
                       name: file.name || "document.pdf" });
      } catch (err) {
        hint("could not read that file: " + err.message);
      }
    }
    renderThumbs();
  }

  function renderThumbs() {
    thumbsEl.replaceChildren();
    thumbsEl.hidden = pending.length === 0;
    pending.forEach((item, index) => {
      const holder = el("div", "thumb");
      if (item.kind === "document") {
        const chip = el("div", "doc");
        chip.append(el("span", "doc-name", item.name));
        chip.append(el("span", "doc-mode", docMode === "auto" ? "auto" : docMode));
        holder.append(chip);
      } else {
        const img = el("img");
        img.src = item.data;
        img.alt = item.name;
        holder.append(img);
      }
      const remove = el("button", "remove", "×");
      remove.type = "button";
      remove.title = "remove attachment";
      remove.addEventListener("click", () => {
        pending.splice(index, 1);
        renderThumbs();
      });
      holder.append(remove);
      thumbsEl.append(holder);
    });
    // The mode only means something while a document is attached — and only
    // if the server says some document kind has modes to choose from.
    const hasDoc = hasDocModes &&
      pending.some((item) => item.kind === "document");
    modeBtn.hidden = !hasDoc;
    modeBtn.textContent = "docs: " + docMode;
  }

  function clearImages() {
    pending = [];
    renderThumbs();
  }

  // The bytes go up once; from then on the transcript, the event stream, and
  // every other open window only ever see a short id. The server decides which
  // is which by sniffing the bytes, not by what this page calls them.
  async function uploadAttachments() {
    const images = [];
    const files = [];
    for (const item of pending) {
      const response = await fetch(chatUrl("/upload"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ data: item.data, name: item.name }),
      });
      if (!response.ok) {
        // The server says why in words worth showing: "document is over the
        // 40 MB cap" is the difference between a fix and a guess.
        const detail = await response.json().catch(() => null);
        throw new Error((detail && detail.message) ||
          ("upload rejected (" + response.status + ")"));
      }
      const result = await response.json();
      const attachment = result.attachment;
      if (attachment.kind === "document") files.push(attachment.id);
      else images.push(attachment.id);
    }
    return { images, files };
  }

  async function send(text) {
    setBusy(true);
    hint(pending.length ? "uploading…" : "sending…");
    let images = [];
    let files = [];
    if (pending.length) {
      try {
        ({ images, files } = await uploadAttachments());
      } catch (err) {
        setBusy(false);
        hint(err.message + " — the message was not sent");
        return;
      }
      hint("sending…");
    }
    try {
      const response = await fetch(chatUrl("/turn"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          text,
          images,
          files: files.map((id) => ({ id, mode: docMode })),
        }),
      });
      if (response.ok) {
        textEl.value = "";   // the user message itself arrives as a `start` event
        hideSlash();         // a sent message leaves no slash prefix behind
        saveDraft();         // the message is sent; the draft is spent
        clearImages();
        hint("");
        return;
      }
      if (response.status === 401) return signedOut();
      setBusy(false);
      // 409 is the lock, not an error: another window's turn (or the
      // compaction after one) is running. Nothing was cancelled and nothing
      // was lost, so keep the text.
      if (response.status === 409) {
        hint("the conversation is busy — send again in a moment");
      } else if (response.status === 503) {
        hint("server is shutting down");
      } else {
        hint("rejected (" + response.status + ")");
      }
    } catch (err) {
      setBusy(false);
      hint("server unreachable");
    }
  }

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    const text = textEl.value.trim();
    if (!text && !pending.length) return;
    // Slash commands are local and take no attachments; with an image in the
    // composer the text is just part of the message.
    if (!pending.length && text.startsWith("/")) {
      if (runCommand(text)) {
        textEl.value = "";
        saveDraft();
        return;
      }
    }
    if (busy) {
      hint("another window is responding — wait for it to finish");
      return;
    }
    send(text);
  });

  // Stopping is a request, not a command: the turn ends where the model is,
  // and the `stop`/`turn_end` events — not this click — are what settle the
  // page. Only a failed request re-enables the button; otherwise `turn_end`
  // does, via setBusy(false).
  stopBtn.addEventListener("click", async () => {
    stopBtn.disabled = true;
    hint("stopping…");
    try {
      const response = await fetch(chatUrl("/stop"), { method: "POST" });
      if (response.status === 401) return signedOut();
      if (!response.ok) {
        stopBtn.disabled = false;
        hint("could not stop (" + response.status + ")");
      }
    } catch (err) {
      stopBtn.disabled = false;
      hint("server unreachable");
    }
  });

  attachBtn.addEventListener("click", () => fileInput.click());
  // The camera button opens a small menu: rear camera or photo library. The
  // menu closes on selection, an outside click, or Escape — same pattern as
  // the effort popup.
  function setCamPop(open) {
    camPop.hidden = !open;
    cameraBtn.setAttribute("aria-expanded", String(open));
  }
  cameraBtn.addEventListener("click", (event) => {
    event.stopPropagation();
    setCamPop(camPop.hidden);
  });
  camShotBtn.addEventListener("click", () => {
    setCamPop(false);
    shotInput.click();
  });
  camLibBtn.addEventListener("click", () => {
    setCamPop(false);
    shotLibInput.click();
  });
  document.addEventListener("click", (event) => {
    if (!camPop.hidden && !camPop.contains(event.target)
            && event.target !== cameraBtn) {
      setCamPop(false);
    }
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !camPop.hidden) setCamPop(false);
  });

  logoutBtn.addEventListener("click", async () => {
    try {
      await fetch("/logout", { method: "POST" });
    } catch (err) {
      // The cookie is HttpOnly, so the server is the only one who can drop it;
      // if it cannot be reached, going to /login would not help either.
      hint("server unreachable — could not sign out");
      return;
    }
    signedOut();
  });

  for (const input of [fileInput, shotInput, shotLibInput]) {
    input.addEventListener("change", () => {
      const chosen = [...input.files];
      input.value = "";   // picking the same file twice must still fire
      addAttachments(chosen);
    });
  }

  // A screenshot is on the clipboard as a file, not as text, so the textarea
  // never sees the bytes — but the paste event still fires on it. A PDF copied
  // from a file manager arrives the same way.
  textEl.addEventListener("paste", (event) => {
    const files = [...((event.clipboardData && event.clipboardData.files) || [])];
    if (!files.some((file) => isDocument(file) ||
      (file.type || "").startsWith("image/"))) return;
    event.preventDefault();
    addAttachments(files);
  });

  // Focusing the composer checks the clipboard for an image and offers to
  // attach it. clipboard.read() needs a secure context (the site is HTTPS)
  // and may ask the user once for permission; where it is unavailable or
  // denied this is a silent no-op — pasting still works exactly as before.
  let clipCheckedAt = 0;
  function setClipPop(open) {
    clipPop.hidden = !open;
  }
  async function checkClipboardImage() {
    const now = Date.now();
    if (now - clipCheckedAt < 3000) return;   // do not spam the permission
    clipCheckedAt = now;
    if (!navigator.clipboard || !navigator.clipboard.read) return;
    let items;
    try {
      items = await navigator.clipboard.read();
    } catch (err) {
      return;   // denied or unsupported — stay quiet
    }
    for (const item of items || []) {
      const mime = (item.types || []).find((type) => type.startsWith("image/"));
      if (!mime) continue;
      try {
        const blob = await item.getType(mime);
        clipBlob = blob;
        setClipPop(true);
      } catch (err) {
        // Type unreadable — treat as no image.
      }
      return;
    }
  }
  let clipBlob = null;
  textEl.addEventListener("focus", () => { checkClipboardImage(); });
  textEl.addEventListener("pointerdown", () => { checkClipboardImage(); });
  clipAttachBtn.addEventListener("click", async () => {
    setClipPop(false);
    const blob = clipBlob;
    clipBlob = null;
    if (!blob) return;
    const file = new File([blob], "clipboard-image.png", { type: blob.type });
    await addAttachments([file]);
  });
  document.addEventListener("click", (event) => {
    if (!clipPop.hidden && !clipPop.contains(event.target)) setClipPop(false);
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !clipPop.hidden) setClipPop(false);
  });

  // auto \u2192 text \u2192 image \u2192 auto: the server's per-page verdict, or the
  // override for the page where it guesses wrong.
  modeBtn.addEventListener("click", () => {
    const order = ["auto", "text", "image"];
    docMode = order[(order.indexOf(docMode) + 1) % order.length];
    renderThumbs();
  });

  // -- thinking ------------------------------------------------------------ //

  // Qwen4's chat template accepts exactly these four levels, in this order:
  // off, low, high, xhigh. The conversation default is resolved on the
  // server: the user's `reasoning_effort` in users.json, else
  // `server.reasoning_effort` in config/server.json, else `low`. The slider
  // shows that until the server answers; one setting per conversation, held
  // server-side so every window agrees.
  const EFFORTS = ["off", "low", "high", "xhigh"];
  const DEFAULT_EFFORT = "low";
  let effort = DEFAULT_EFFORT;

  function effortName(value) {
    return EFFORTS.includes(value) ? value : DEFAULT_EFFORT;
  }

  function renderEffort() {
    effortBtn.value = String(Math.max(0, EFFORTS.indexOf(effort)));
    effortLabel.textContent = effort;
    effortPopLabel.textContent = effort;
  }

  async function loadEffort() {
    try {
      const response = await fetch(chatUrl("/reasoning"), { cache: "no-store" });
      if (!response.ok) return;   // signed out; the page is going to /login
      const data = await response.json();
      // null would mean the server has no setting; sessions now start at low.
      effort = effortName(data.reasoning_effort);
    } catch (err) {
      return;   // the slider still works, it just shows the default until used
    }
    renderEffort();
  }

  // Drag updates the name immediately; only letting go sends the setting.
  effortBtn.addEventListener("input", () => {
    const name = EFFORTS[Number(effortBtn.value)] || DEFAULT_EFFORT;
    effortLabel.textContent = name;
    effortPopLabel.textContent = name;
  });

  effortBtn.addEventListener("change", async () => {
    // Applies to the next turn, so it is not blocked by one that is running.
    const wanted = EFFORTS[Number(effortBtn.value)] || DEFAULT_EFFORT;
    try {
      const response = await fetch(chatUrl("/reasoning"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ effort: wanted }),
      });
      if (!response.ok) {
        hint("could not change thinking (" + response.status + ")");
        renderEffort();
        return;
      }
      const data = await response.json();
      effort = effortName(data.reasoning_effort);
      renderEffort();
    } catch (err) {
      hint("server unreachable");
      renderEffort();
    }
  });

  // The slider lives in a popup: the button opens it, a click outside or
  // Escape closes it. Dragging the slider itself must not close it.
  function setEffortPop(open) {
    effortPop.hidden = !open;
    effortBtnEl.setAttribute("aria-expanded", String(open));
  }

  effortBtnEl.addEventListener("click", (event) => {
    event.stopPropagation();
    setEffortPop(effortPop.hidden);
  });

  document.addEventListener("click", (event) => {
    if (!effortPop.hidden && !effortPop.contains(event.target)
            && event.target !== effortBtnEl) {
      setEffortPop(false);
    }
  });

  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !effortPop.hidden) setEffortPop(false);
  });

  textEl.addEventListener("keydown", (event) => {
    if (event.isComposing) return;
    // While the slash popup is open it owns ArrowUp/Down, Tab, Enter and
    // Escape; the moment the text gains a space the popup closes and Enter
    // goes back to being "send", exactly as before.
    const open = updateSlash();
    if (open) {
      if (event.key === "ArrowDown") {
        event.preventDefault();
        moveSlash(1);
        return;
      }
      if (event.key === "ArrowUp") {
        event.preventDefault();
        moveSlash(-1);
        return;
      }
      if (event.key === "Tab" && slashMatches.length) {
        event.preventDefault();
        completeSlash(slashIndex >= 0 ? slashIndex : 0);
        return;
      }
      if (event.key === "Enter" && !event.shiftKey && slashIndex >= 0) {
        // Only this Enter — the one that would submit — is intercepted, and
        // only with a row highlighted; once the text has a space the popup is
        // closed and Enter falls through to the send path untouched.
        event.preventDefault();
        completeSlash(slashIndex);
        return;
      }
      if (event.key === "Escape") {
        hideSlash();
        return;
      }
    }
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      form.requestSubmit();
    }
  });

  // The chat list decides which chat this page opens. The URL wins when it
  // names one of the user's chats; otherwise the list's first chat (the most
  // recently used one) does, and the URL is rewritten to name it.
  async function startChats() {
    await chatList.load();
    if (currentChat && chatList.has(currentChat)) {
      chatList.setActive(currentChat);
    } else if (chatList.active) {
      currentChat = chatList.active;
      chatList.setActive(currentChat);
      setUrlChat(currentChat, false);
    }
    // With no list (an old cached shell, or a server that could not answer),
    // the URL is left alone and the server picks the chat itself.
    restoreDraft();
    loadEffort();
    resync();
  }

  // Usable immediately with the fallback, then reconciled with the server.
  applyCapabilities(DEFAULT_CAPABILITIES);
  renderEffort();
  loadEffort();
  loadMe();
  loadCapabilities().finally(startChats);

  // -- web push notifications ---------------------------------------- //
  // Subscriptions are stored server-side per user (miniagent/server/push.py).
  // The endpoint is cached in localStorage so an unchanged subscription is
  // not re-POSTed on every load; a browser that rotates keys produces a new
  // endpoint and is re-registered by the normal startup flow.

  const PUSH_SUB_KEY = "franky.push.sub";

  function pushSupported() {
    return ("serviceWorker" in navigator && "PushManager" in window &&
            "Notification" in window);
  }

  // The subscription key arrives base64url; pushManager wants bytes.
  function urlBase64ToUint8Array(text) {
    const padded = text + "=".repeat((4 - (text.length % 4)) % 4);
    const raw = atob(padded.replace(/-/g, "+").replace(/_/g, "/"));
    return Uint8Array.from([...raw].map((ch) => ch.charCodeAt(0)));
  }

  async function pushSubscribe() {
    try {
      const reg = await navigator.serviceWorker.getRegistration();
      if (!reg) return false;
      const res = await fetch("/push/vapid-public-key", { cache: "no-store" });
      if (!res.ok) return false;
      const { public_key } = await res.json();
      const sub = await reg.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: urlBase64ToUint8Array(public_key),
      });
      if (localStorage.getItem(PUSH_SUB_KEY) === sub.endpoint) {
        return true;  // unchanged subscription, already stored server-side
      }
      const post = await fetch("/push/subscribe", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ subscription: sub.toJSON() }),
      });
      if (!post.ok) {
        localStorage.removeItem(PUSH_SUB_KEY);
        return false;
      }
      localStorage.setItem(PUSH_SUB_KEY, sub.endpoint);
      return true;
    } catch (err) {
      return false;
    }
  }

  // No startup permission ask any more: the bell in the chat drawer is the
  // one and only trigger (pushToggle). initPush only re-syncs the button.
  async function initPush() {
    if (!pushSupported()) return;
    await refreshPushBell();
  }

  // -- the drawer's notifications bell -------------------------------- //

  const chatBell = document.getElementById("chatBell");

  function pushCachedEndpoint() {
    try { return localStorage.getItem(PUSH_SUB_KEY) || ""; }
    catch (err) { return ""; }
  }

  // Enabled = permission granted AND a subscription endpoint we believe is
  // still live. There is no /push/status endpoint, so the localStorage cache
  // is what "subscribed" means here; pushSubscribe() re-registers when the
  // browser has rotated its keys.
  function pushEnabled() {
    return pushSupported() &&
           typeof Notification !== "undefined" &&
           Notification.permission === "granted" &&
           !!pushCachedEndpoint();
  }

  function renderPushBell() {
    if (!chatBell) return;
    const on = pushEnabled();
    chatBell.classList.toggle("muted", !on);
    chatBell.setAttribute("aria-pressed", String(on));
    chatBell.title = on ? "notifications on — click to turn off"
                        : "notifications off — click to turn on";
  }

  async function refreshPushBell() {
    renderPushBell();
    refreshGmailRow();
    // A stale cache means the browser dropped or rotated the subscription;
    // with permission already granted, try to re-subscribe quietly.
    if (pushSupported() && Notification.permission === "granted" &&
        !pushCachedEndpoint()) {
      if (await pushSubscribe()) renderPushBell();
    }
  }

  async function pushUnsubscribe() {
    const endpoint = pushCachedEndpoint();
    if (endpoint) {
      try {
        await fetch("/push/unsubscribe", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ endpoint }),
        });
      } catch (err) {
        // The server may be unreachable; the local state below is still
        // cleared so the button does not lie about being enabled.
      }
    }
    try {
      const reg = await navigator.serviceWorker.getRegistration();
      const sub = reg && await reg.pushManager.getSubscription();
      if (sub) await sub.unsubscribe();
    } catch (err) {
      // Nothing local to undo if the subscription is already gone.
    }
    try { localStorage.removeItem(PUSH_SUB_KEY); } catch (err) {}
  }

  async function pushToggle() {
    if (!pushSupported()) {
      hint("notifications need https and a supported browser");
      return;
    }
    if (pushEnabled()) {
      await pushUnsubscribe();
      renderPushBell();
      return;
    }
    if (Notification.permission === "denied") {
      // The browser will not re-prompt; only the site settings can undo a
      // denial. Keep the slashed bell.
      hint("notifications are blocked — allow them in the browser's site settings");
      return;
    }
    if (Notification.permission === "default") {
      const answer = await Notification.requestPermission();
      if (answer !== "granted") {
        renderPushBell();
        return;
      }
    }
    // "granted" (just asked or already): run the subscribe flow.
    const ok = await pushSubscribe();
    renderPushBell();
    hint(ok ? "notifications on" : "could not turn notifications on");
  }

  if (chatBell) chatBell.addEventListener("click", pushToggle);

  // -- the drawer's Gmail icon ----------------------------------------- //

  async function refreshGmailRow() {
    if (!gmailIcon) return;
    try {
      const res = await fetch("/gmail/status");
      if (!res.ok) throw new Error("status " + res.status);
      const data = await res.json();
      if (!data.configured) {
        gmailIcon.classList.add("muted");
        gmailIcon.removeAttribute("href");
        gmailIcon.setAttribute("aria-disabled", "true");
        gmailIcon.title = "Gmail is not set up on this server";
        return;
      }
      if (data.connected) {
        gmailIcon.classList.remove("muted");
        gmailIcon.removeAttribute("href");
        gmailIcon.setAttribute("aria-disabled", "true");
        gmailIcon.title = "Gmail connected: " + (data.email || "connected");
      } else {
        gmailIcon.classList.add("muted");
        gmailIcon.setAttribute("href", "/gmail/google");
        gmailIcon.removeAttribute("aria-disabled");
        gmailIcon.title = data.needsReconnect
          ? "Gmail access expired: connect Gmail again"
          : "connect Gmail";
      }
    } catch (err) {
      gmailIcon.classList.add("muted");
      gmailIcon.removeAttribute("href");
      gmailIcon.setAttribute("aria-disabled", "true");
      gmailIcon.title = "Gmail status unavailable";
    }
  }

  // Keep the Gmail icon current while the page stays open, so a revoked
  // mailbox turns slashed without a reload. Cheap call, every 30 seconds.
  setInterval(() => {
    if (!document.hidden) refreshGmailRow();
  }, 30000);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) refreshGmailRow();
  });

  // A notification tap focuses an open window and posts the chat URL here;
  // navigating is the same openChat the chat list uses.
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.addEventListener("message", (event) => {
      const data = event.data;
      if (!data || typeof data.open !== "string" || !data.open) return;
      const id = new URL(data.open, location.origin).searchParams.get("chat");
      if (id) openChat(id);
    });
  }

  // The worker only caches the shell, so the icon opens with the composer even
  // when the server is down. Registration is silent when the browser refuses:
  // service workers need a secure context, and this page is usually opened
  // over plain http on a LAN address, where there is nothing to register.
  if ("serviceWorker" in navigator) {
    window.addEventListener("load", () => {
      navigator.serviceWorker.register("/sw.js")
        .then(() => initPush())
        .catch((err) => {
          console.warn("service worker not registered: " + err.message);
        });
    });
  }
})();
