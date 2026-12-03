# Status Update — machine-local config, sample files, and a clean README

**Date:** 2026-12-02 21:48
**Repo:** `~/diyAgentHarness` (branch `main`)
**Status:** implemented and committed in this change; compile and `--help`
checks pass, and the running server still reads the live schedule. No model
call or browser round trip was repeated.
Previous note: `statusUpdate/2026-12-01T23-25-phone-app-google-signin-and-scheduled-jobs.md`.

---

## 1. The trigger

The repository is public, but machine-specific values were still hardcoded in
tracked files: the LAN Ollama address in `miniagent/app.py`, the proxy host
name in `agentctl.py`'s default allowlist, the live cron schedule in
`cron/task.json`, and the same addresses, domain, client-file name, and a user
email throughout the README. A clone should boot with neutral defaults and
keep one deployment's addresses, persona, and schedule on that deployment.

## 2. Decisions

### 2.1 One optional file, validated

`config/local.json` now carries `server` (host, port, allow-hosts, context
tokens), `provider` (name, base-url, model), and the non-secret Google path
and redirect. `load_local_config()` returns empty settings when the file is
absent, but raises `ConfigError` for bad JSON, wrong types, or unknown keys —
a typo is a startup error, never a silent fallback, matching the existing
prompt/tool file rule.

Precedence is the same everywhere: explicit CLI flag, then `MINIAGENT_*`
environment variable, then `config/local.json`, then the generic fallback
(`127.0.0.1:8765`, `http://localhost:11434/v1`, `gemma4:12b`). `main.py`,
`miniagent/server.py`, and `agentctl.py` read the file before building their
argument parsers, so `--help` describes the deployment, and `agentctl restart`
re-parses the old server's recorded flags against the same defaults.

`miniagent/oauth.py` gained `default_path` and `redirect` parameters: the
`google.client_secret` path resolves from the project root, and
`google.redirect` sits between `MINIAGENT_GOOGLE_REDIRECT` and the
file's own URI list.

### 2.2 Examples are named `sample.*`

Three committed templates now show the shape without carrying real values:

- `config/sample.local.json`
- `config/sample.system_prompt.md`
- `cron/sample.task.json`

The live files they replace — `config/local.json`,
`config/system_prompt.md`, and `cron/task.json` — stay on the machine and are
gitignored. `client_secret*.json` was already ignored.

### 2.3 The live schedule is untracked, not removed

`cron/task.json` was deleted from the index, not from disk. Because it is now
ignored, Git reports the staged deletion, then stops mentioning it; the file
and its `5m` interval remain, and the running server's ticker re-reads it every
second. No restart is required for the schedule to keep firing.

## 3. Changes

| File | Change |
| --- | --- |
| `miniagent/config.py` | `LocalConfig`, its three sections, and `load_local_config()` with strict type/key validation. |
| `miniagent/__init__.py` | Exports `LOCAL_CONFIG_PATH`, `LocalConfig`, and `load_local_config`. |
| `main.py`, `miniagent/server.py`, `agentctl.py` | Parse defaults from `config/local.json`; server starts cron from the same workspace. |
| `miniagent/app.py` | LAN Ollama address removed; generic `localhost:11434` fallback; provider resolution now honours env then local file. |
| `miniagent/oauth.py` | Client-file path and redirect can come from `config/local.json`. |
| `miniagent/cron.py` | Docstring notes that `cron/task.json` is gitignored and `cron/sample.task.json` is the example. |
| `.gitignore` | Ignores `config/local.json` and `cron/task.json`; comments name the sample files. |
| `tools/tls-dev/gen.sh`, `start.sh` | Example LAN addresses in the help text genericized. |
| `config/sample.local.json`, `config/sample.system_prompt.md`, `cron/sample.task.json` | Committed templates. |
| `README.md` | Real hostnames, LAN IPs, Google project/client id, and user email replaced with `agent.example.com`, `example.com`, `192.168.1.x`, and `<placeholder>` values; tree now lists `cron.py`, `oauth.py`, `cron/`, `tools/`, and all config samples; config table and copy instructions match the new names. |

## 4. Verification

- `python3 -m compileall -q main.py agentctl.py miniagent` — passes.
- `python3 main.py --help`, `python3 agentctl.py --help`,
  `python3 agentctl.py start --help`, `python3 -m miniagent.server --help` —
  all load `config/local.json` and exit 0.
- `python3 -c "from miniagent import load_local_config; ..."` resolves the live
  host, endpoint, and Google values from the ignored file.
- `git check-ignore -v` confirms `config/local.json`, `cron/task.json`,
  `config/system_prompt.md`, and `client_secret*.json` are ignored.
- The running server's log still shows the schedule firing
  (`cron: good-morning -> sherry`), so the untrack did not stop it.
- No repository test suite exists; runtime model calls and the browser flow
  were not exercised.

## 5. Limits / open items

- **History still contains the old values.** Earlier commits of `agentctl.py`,
  `app.py`, and the README retain the host name and LAN address, and
  `config/system_prompt.md` and `cron/task.json` were committed before being
  untracked. Removing them from the current tree does not rewrite history;
  that would need a separate, explicit rewrite. The Google client secret file
  itself was never committed.
- **Generic README examples are placeholders.** `192.168.1.10` / `.20` and
  `agent.example.com` must be replaced by the reader's own values.
- The PWA browser test and the real-model checks from the previous note remain
  open.
