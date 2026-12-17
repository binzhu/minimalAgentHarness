# Built web pages route

**Date:** 2026-12-16 17:57 PST

## What changed

The agent can build web pages and the user can open them at `/pages/<path>`.

- **Folder:** each user has `users/<user>/pages/`, created with the other
  standard folders.
- **Route:** `GET /pages/<path>` serves the signed-in user's own `pages/`
  files. `/pages/` serves `index.html`; a directory serves its `index.html`.
  Paths that escape the folder return 404.
- **Types:** HTML, CSS, JS, JSON, text, SVG, PNG/JPEG/GIF/WebP, ICO and PDF
  are served with the matching `Content-Type`; other files are
  `application/octet-stream`.
- **Safety:** the route is signed-in only and reads only that user's folder.
  HTML carries `Content-Security-Policy: sandbox allow-scripts allow-forms
  allow-modals allow-popups`, so page scripts run in an opaque origin and
  cannot read the login cookie or call same-origin APIs.
- **Config:** `pages.enabled` in `config/server.json` (default `true`); set
  `false` to turn the route off.
- **Prompt:** `agents/franky/system_prompt.md` and
  `sample.system_prompt.md` tell the agent where to write pages and the URL
  to share.

## Files

- `miniagent/server/server.py` — `_pages_get`, route dispatch, `PAGES_MIME`,
  `pages_enabled` server field and `make_server` parameter.
- `miniagent/server/userdata.py` — `pages()` path and `ensure()` folder.
- `miniagent/config.py` — `PagesSettings`, `pages.enabled` validation.
- `config/sample.server.json`, `config/README.md`, `README.md`.
- `agents/franky/system_prompt.md`, `agents/franky/sample.system_prompt.md`.

## Verification

- `python3 -m py_compile` on the changed modules: pass.
- `config.load_server_config()` loads the sample config with `pages.enabled`
  true.
