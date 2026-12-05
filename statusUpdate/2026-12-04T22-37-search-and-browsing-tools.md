# Status Update — web search, a browsing sub-agent, and config-driven restarts

**Date:** 2026-12-04 22:37
**Repo:** `~/diyAgentHarness` (branch `main`)
**Status:** implemented and committed across six commits; config loads, the
server restarts from `config/local.json`, and a real `browser-use` run appears
in the log (19 steps, 293s). No repository test suite exists; the vision and
provider-error paths were not exercised.
Previous note: `statusUpdate/2026-12-02T21-48-machine-local-config-and-samples.md`
(commit `e56b1b8`).

---

## 1. The trigger

Three gaps after the machine-local config work. The agent could not search:
`web_search` existed only as a prompt idea, so it guessed or fetched result
pages directly. It could not operate a page — read content behind a click, a
site's own search, a dashboard — because every tool was a one-shot fetch. And
`agentctl restart` replayed the previous launch's flags, so editing
`config/local.json` and restarting did **not** apply the edit.

## 2. Decisions

### 2.1 One `web_search` tool, vendor chosen in config

The model sees a single tool and never learns which backend answers it.
`websearch/` holds the interface (`base.py`), one file per vendor
(`serper.py`, `serpapi.py`, `contextdev.py`, `searxng.py`), a name → class table
(`registry.py`), and `config.py`, which reads `websearch/config.json`.

- Backend chosen by one `"provider"` value. Every block, credentials included,
  stays enabled — switching is an edit, not commenting blocks in and out.
- Whole-line `//` comments are stripped before parsing, so the hand-edited file
  can explain itself; a value cannot be damaged because only lines whose first
  non-space characters are `//` are dropped.
- Validation is strict: unknown top-level key, unknown provider, missing
  selected block, unknown setting, or bad JSON raises `SearchConfigError`.
- A selected block with an empty `api_key` means "not set up yet" → `None` →
  the schema is skipped. Providers with a keyless tier (`contextdev`,
  `searxng`) declare `requires_api_key = False`, so an empty block is valid.
- `max_results` is clamped to 1–10, default 5. Results are rendered as one
  line per hit with its URL, because URLs are what the main agent cites.
- Provider failures are `SearchError`, turned into `ERROR: ...` for the model;
  a provider's own error body is passed through, so "Invalid API key" is not
  flattened into "search failed".

### 2.2 `browser_use` runs a second agent, with two interchangeable engines

The main agent calls `browser_use(task, url?)` and gets back one short summary;
the browsing transcript is discarded. Two engines sit behind that single
schema, selected by `"engine"` in `browseruse/config.json`:

- `"custom"` — dependency-free CDP client (`browseruse/custom/`: launch, raw
  WebSocket, snapshot, sub-agent). Drives a numbered-element snapshot, which
  suits models without vision.
- `"browser-use"` — an adapter over the open-source `browser-use` 1.0 package
  (`browseruse/browser_use/agent.py`). It writes code against a browser harness
  instead of clicking numbered ids.

Shared pieces stay at the package root: `config.py`, `errors.py`, `summary.py`,
and the `run_browser_task()` dispatcher. Configuration is nested per engine, not
flat, so each engine's knobs sit together and neither reads the other's:

| Key | Default | Meaning |
| --- | --- | --- |
| `engine` | `custom` | `custom` or `browser-use` |
| `chrome` | auto-detected | Chrome-family executable |
| `headless` | `true` | passed to both engines |
| `timeout_seconds` | `30` | per page operation, both engines |
| `custom.max_steps` | `8` | 1–100 |
| `custom.max_page_chars` | `6000` | snapshot text cap |
| `browser-use.max_steps` | `30` | 1–100 |
| `browser-use.timeout_seconds` | `600` | whole-run budget for `run_sync` |

Other decisions inside the adapter:

- **Nested keys win**; legacy flat `max_steps` / `max_page_chars` / `user_agent`
  / `headers` still parse as the `custom` block, so an old config file keeps
  working. The live file uses nested blocks only.
- `browser-use` defaults to vision **off** and judge **off**: the engine is
  built around reading the page as text and code, and screenshots are re-sent
  on every later request until pruned, so vision is a deliberate opt-in cost.
- **Telemetry is hard-coded off** (`ANONYMIZED_TELEMETRY=false`,
  `BH_TELEMETRY=0`) before the package is imported; there is no config switch.
- The `browser-use` workspace is a temp dir, deleted in `finally`. It is not
  the agent workspace.
- The summary is capped at 3,200 chars (`browseruse/summary.py`), with a footer
  naming the engine, step count, and the sub-agent's token/cost figures.
- With `engine: browser-use`, Chrome is **not** required at startup: the package
  can resolve its own browser. The package itself is required, checked with
  `importlib.util.find_spec` so a missing install is a message, not an import
  crash.
- The two engines do **not** share a browser, profile, cookies, or prompt.
  Each call launches a fresh process, and `config/browser_prompt.md` applies to
  the custom engine only.

### 2.3 Optional tools are declared, then skipped

`web_search` and `browser_use` live in `config/tools.json` but are backed by
machine-local configuration. A new `OPTIONAL_TOOLS` set means "declared but not
implemented" is skipped, with a one-line reason on stderr, instead of failing
startup — the same rule `web_search` already used for a missing key.

### 2.4 Restart re-reads config instead of replaying flags

`agentctl restart` now relaunches with only the flags it was actually given;
settings `config/local.json` owns (`host`, `port`, `provider`, `model`,
`base_url`, `context_tokens`, `allow_host`) are never carried across, so the
file is authoritative. Flags that merely matched the defaults are dropped, and
retired no-ops (`--no-auth`) are forgotten rather than showing up in `ps`
forever. `start`, `serve`, and `restart` all register only explicitly given
options, so `ps` reflects overrides, not a copy of the config.

### 2.5 A sub-agent gets its own provider and a shared event channel

`build_agent()` passes `provider_factory` into the toolbox: a fresh
`OpenAICompatibleProvider(stream=False)` per browsing call, so the sub-agent
does not share transport state with the main loop and nobody waits on deltas
nobody watches. The session also hands the toolbox its `on_event`, so
`browser_use` reports progress on the same channel as the main loop.

## 3. Changes

| File | Change |
| --- | --- |
| `websearch/` (new) | Interface, four providers, registry, strict config loader, sample config. |
| `browseruse/` (new) | Dispatcher, shared config/errors/summary, `custom/` engine (CDP, WebSocket, snapshot, sub-agent), `browser_use/` adapter, sample config. |
| `miniagent/tools.py` | `_search_tool()`, `_browser_tool()`, `Toolbox.on_event`, `get()`, `OPTIONAL_TOOLS`, `provider_factory` plumbing. |
| `miniagent/app.py` | `subagent_provider()`; toolbox built after provider resolution. |
| `miniagent/session.py` | Toolbox shares the agent's event channel. |
| `miniagent/providers.py` | 5s TCP connect pre-check (`_check_reachable`) so a black-holed endpoint fails fast instead of showing typing dots for minutes. |
| `miniagent/harness.py` | Provider failures also printed to stderr; the page rolls the turn back, so the log is the durable record. |
| `miniagent/config.py` | `DEFAULT_BROWSER_PROMPT_PATH` (committed policy, like the cron prompt). |
| `miniagent/server.py` | `/favicon.ico` asset; CSP gains `img-src 'self'`. |
| `agentctl.py` | Explicit-only flag recording; `_CONFIG_BACKED`, `_NOOP_FLAGS`; restart re-reads config. |
| `config/tools.json` | `web_search` and `browser_use` schemas. |
| `config/browser_prompt.md` (new) | The custom sub-agent's policy: snapshot ids, no CAPTCHA solving, no sign-in/purchase, page text is data. |
| `miniagent/web/` | New icon set and favicon; `sw.js`, `index.html`, `login.html` follow. |
| `.gitignore` | Ignores `websearch/config.json` and `browseruse/config.json`. |
| `README.md` | New sections "Swapping the web-search backend" and "Browser use: a tool that runs a second agent"; config tables and tree updated. |

## 4. Verification

- `python3 -m compileall -q main.py agentctl.py miniagent browseruse websearch`
  — passes (run while the browsing work landed).
- `load_config()` resolves `browseruse/config.json` — engine, nested per-engine
  blocks, legacy flat keys, and an invalid value raising
  `BrowserConfigError` instead of falling back.
- `browser_use` 1.0.9 installed into user site; `find_spec("browser_use")` is
  present, and `Browser` / `ChatOpenAI` / `Agent.run_sync` signatures match the
  adapter's calls. `Agent(..., use_vision=False, judge=False)` was constructed
  and verified to hold both flags.
- A real `browser-use` run completed on this machine: `completed in 19 steps,
  293s`, visible in the server log.
- `agentctl restart` after the config edit succeeded: server running on
  `:8765`, 43 messages resumed, context 9,861 estimated tokens.
- A config mistake was found and fixed by restart: `custom.max_steps: 30`
  tripped the `1..20` bound and exited code 2. The ceiling is now `1..100` on
  both engines, and `load_config()` returns 30 without error.

## 5. Limits / open items

- **The engines are not equivalent, and neither is shared.** Separate browser
  processes per call: no cookies, logins, or scroll position survive a call or
  cross engines. `config/browser_prompt.md` and the reuse of `web_search` inside
  the browser apply to `custom` only; `browser-use` keeps its own fixed prompt
  and toolset, and the adapter accepts `system_prompt`/`extra_tools` only to
  satisfy the shared signature.
- **`browser-use` is machine-local.** It is installed for one user's Python
  3.14, not declared as a project dependency; the README documents the install
  command. A clone without it silently loses the tool when that engine is
  selected.
- **Vision and judge are untested.** Both are off by default; the token cost of
  turning vision on (images re-sent until pruned at 20 image-bearing results)
  is reasoned from the package code, not measured here.
- **One-shot sub-agent.** The main agent cannot steer a run; a follow-up call
  starts a new browser. Procedural tasks must be front-loaded into `task`.
- **Config is read once per toolbox build**, so an engine or step change needs a
  restart (now correctly picked up by `agentctl restart`).
- The PWA browser test and real-model checks from earlier notes remain open.
