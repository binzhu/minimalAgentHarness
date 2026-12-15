# Doc viewer opens over the chat (overlay), not a new page

Date: 2026-12-14
Status: implemented; py_compile, node --check, `scratch/file_viewer_check.py`
(37 checks) and `scratch/view_smoke.py` pass. Not clicked through in a
browser yet.

## Why

Opening a document from chat navigated away. Going back to the chat meant a
page load and a `/transcript` reload, which is slow when the transcript is
large. The image lightbox already solved this for images: click → overlay,
close → the chat is still there.

## What changed

### 1. One viewer core, shared by both skins

New `web/docview.js` (`window.DocView.mount(box, opts)`), moved out of
`view.js` unchanged in behaviour: fetch the raw bytes, draw markdown through
`markdown.js`, embed a PDF in an iframe, or offer a download link; for an
editable path document add an Edit button that opens a textarea and PUTs the
source back to `rawUrl`.

- `view.js` is now ~30 lines: read the `data-*` attributes the server filled
  in, then call `DocView.mount`. The `/view/<id>` and `/doc/<path>` pages look
  and behave as before.
- `view.html` loads `docview.js` before `view.js`; the inline textarea styles
  are now the shared `textarea.doc-edit` / `.doc-edit-bar` rules.
- `docview.js` is in `WEB_ASSETS` and in the `sw.js` shell list (cache v25).

### 2. The chat overlay

`app.js` gains a document overlay built like the image lightbox: one lazily
built node, reused, Escape or a backdrop click closes it, focus returns to the
element that opened it, and the page stops scrolling behind.

- Opens from a transcript attachment chip, its "Open" button, and a bare
  `/documents/...` or `/projects/...` path link in a message.
- Header shows the file name and a ✕. The body is `DocView.mount`, so Edit and
  Save work inside the overlay; a `/doc` link inside the open document swaps
  the panel contents instead of opening a tab.
- The overlay sits at `z-index: 70`, above the image lightbox (60). CSS lives
  in `index.html` next to the lightbox rules.
- The anchors keep their `href`: a ctrl/cmd/shift/alt click still opens a new
  tab, and `markdown.js` now writes `data-doc-path` on a viewer-path link so
  the click handler needs no URL parsing.

### 3. `/doc/<path>?meta=1`

The overlay needs the file's name and whether this identity may write it, and
the server owns the write scope. `_doc_get` answers `{name, editable}` for
`?meta=1` after the same auth, traversal and scope checks as a normal read.
When the meta request is refused, the client still opens the file read-only.

## Notes

- No chat reload, so the transcript and its scroll position survive opening
  and closing a document.
- The old `/view/<id>` and `/doc/<path>` pages still work, for a direct URL,
  a modified click, or a shared link.
