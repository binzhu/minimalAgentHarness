"""Tools: the agent's hands.

The model can only *ask* for something to happen. A tool is the harness-side
function that actually does it. Two halves travel separately:

1. **the schema** — name, description, parameters — this is prompt material and
   lives in `config/tools.json`, where you can edit it without touching code.
2. **the implementation** — a Python function — this lives here, because it is
   behavior and needs code review.

`build_toolbox()` joins them by name. A schema with no implementation is a
startup error; an implementation with no schema is simply not exposed to the
model (it is unreachable, so keeping one around is pointless but harmless).

Descriptions matter: they are read at the moment the model chooses. A vague
description is a bug in how the model behaves, not in the model.

Safety note: the file tools below are scoped to the workspace directory they
are given; when a server user is not an admin, `Toolbox.allowed_roots` also
limits every path tool to that user's folders, and `run_python` /
`run_terminal_command` run through the `bwrap` sandbox in
`miniagent/agent/sandbox.py`. Every failure is returned to the model as an
"ERROR: ..." string instead of raising. Errors are data in an agent loop — the
model can often recover if it can see what went wrong.
"""

from __future__ import annotations

import http.client
import json
import shutil
import subprocess
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlencode

from tools.websearch import (
    SearchConfigError,
    SearchError,
    SearchRequest,
    build_provider,
    format_results,
)

from .agents import AgentConfig, load_agent
from .clock import now_line
from ..config import (
    DEFAULT_MAX_STEPS,
    DEFAULT_TOOLS_PATH,
    ConfigError,
    ToolsSettings,
    load_server_config,
    load_tool_schemas,
)
from .context import compose
from .sandbox import SandboxError, sandbox_argv
from .trash import move_to_trash
from .worklog import display_path, write_worklog

# Tools that are declared in config/tools.json but whose implementation depends
# on machine-local configuration. Declared and absent means "not set up on this
# machine", not a broken install, so it is skipped rather than fatal.
OPTIONAL_TOOLS = frozenset({"web_search", "browser", "coding_agent",
                            "knowledge_write", "search_knowledge",
                            "save_record", "get_records", "schedule_reminder",
                            "todo_create_list", "todo_add_items",
                            "todo_list_summary", "todo_update_item",
                            "gmail_search", "gmail_attachment", "smb",
                            "read_skill", "record_swim", "get_swims"})


class ToolError(RuntimeError):
    """A tool failed in a way the model should be told about."""


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    fn: Callable[..., str]

    def schema(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


class Toolbox:
    """A registry of tools, plus the dispatch layer that runs them."""

    def __init__(self, workspace: Path, max_output: int = 10000):
        self.workspace = Path(workspace).resolve()
        self.max_output = max_output
        # Normal users get a short list of allowed folders; admin users and
        # the CLI keep None, which means the whole workspace.
        self.allowed_roots: tuple[Path, ...] | None = None
        # Exact files a confined user may also read and write beside the
        # allowed folders, such as users/<id>/user_prompt.md.
        self.allowed_files: tuple[Path, ...] = ()
        # Credential folders the model must never read: every path tool and
        # shell/text tool refuses these.
        self.secret_roots: tuple[Path, ...] = ()
        # The signed-in user this toolbox acts for, when a server chat sets it.
        # Sub-agents started through a tool read it for their live context.
        self.user_id: str | None = None
        self._tools: dict[str, Tool] = {}
        # Set by the session once it owns the agent: a tool that runs a
        # sub-agent (browser) reports progress on the same channel the
        # loop does. Optional, because the CLI and tests build toolboxes too.
        self.on_event: Callable[[str, dict[str, Any]], None] | None = None

    # -- registration ------------------------------------------------------- #

    def register(self, tool: Tool) -> Tool:
        if tool.name in self._tools:
            raise ValueError(f"duplicate tool name: {tool.name}")
        self._tools[tool.name] = tool
        return tool

    def replace(self, tool: Tool) -> Tool:
        """Replace a tool with the same name, or add it when absent."""
        self._tools[tool.name] = tool
        return tool

    def schemas(self) -> list[dict]:
        return [t.schema() for t in self._tools.values()]

    @property
    def names(self) -> list[str]:
        return list(self._tools)

    def get(self, name: str) -> Tool | None:
        """One registered tool, for a capability that reuses another's hands."""
        return self._tools.get(name)

    # -- dispatch ----------------------------------------------------------- #

    def call(self, name: str, arguments: str) -> str:
        """Run a tool by name. Never raises: returns a string for the model."""
        tool = self._tools.get(name)
        if tool is None:
            return f"ERROR: unknown tool '{name}'. Available: {', '.join(self.names)}"

        try:
            args = json.loads(arguments or "{}")
        except json.JSONDecodeError as exc:
            return f"ERROR: arguments were not valid JSON ({exc}). You sent: {arguments!r}"
        if not isinstance(args, dict):
            return "ERROR: arguments must be a JSON object"

        try:
            result = tool.fn(**args)
        except ToolError as exc:
            return f"ERROR: {exc}"
        except TypeError as exc:  # wrong/missing parameters
            return f"ERROR: bad arguments for '{name}': {exc}"
        except Exception as exc:  # noqa: BLE001 - a tool must never crash the loop
            return f"ERROR: '{name}' failed: {type(exc).__name__}: {exc}"

        result = str(result)
        if len(result) > self.max_output:
            result = result[: self.max_output] + f"\n... [truncated, {len(result)} chars total]"
        return result

    # -- shared helpers ----------------------------------------------------- #

    def _resolve(self, raw: str) -> Path:
        """Resolve a path inside the workspace and, when confined, inside the
        user's allowed folders. Symlinks are followed before the check."""
        if raw.startswith("/"):
            absolute = Path(raw).resolve()
            if absolute == self.workspace or self.workspace in absolute.parents:
                path = absolute
            else:
                # Prompt and chat links use repo-relative paths with a leading
                # slash (`/users/alice/documents/...`).
                path = (self.workspace / raw.lstrip("/")).resolve()
        else:
            path = (self.workspace / raw).resolve()
        if _in_roots(path, self.secret_roots):
            raise ToolError(
                "path is in the secrets folder and cannot be read or changed")
        if self.allowed_roots is not None:
            if not (path in self.allowed_files
                    or any(path == root or root in path.parents
                           for root in self.allowed_roots)):
                raise ToolError(f"path is outside your allowed folders: {raw!r}")
            return path
        if path != self.workspace and self.workspace not in path.parents:
            raise ToolError(f"path escapes the workspace: {raw!r}")
        return path


# --------------------------------------------------------------------------- #
# Network helper: one GET, JSON out, stdlib only
# --------------------------------------------------------------------------- #

USER_AGENT = "miniagent/0.1"


def _get_json(host: str, path: str, timeout: float = 10.0) -> dict:
    """GET `path` from `host` over HTTPS and decode the JSON body."""
    conn = http.client.HTTPSConnection(host, timeout=timeout)
    try:
        conn.request("GET", path, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
        resp = conn.getresponse()
        status, body = resp.status, resp.read()
    except OSError as exc:
        raise ToolError(f"could not reach {host}: {exc}") from None
    finally:
        conn.close()
    if status != 200:
        raise ToolError(f"{host} returned HTTP {status}")
    try:
        return json.loads(body.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        raise ToolError(f"{host} did not return JSON") from None


# WMO weather interpretation codes, as used by Open-Meteo.
_WMO = {
    0: "clear", 1: "mostly clear", 2: "partly cloudy", 3: "overcast",
    45: "fog", 48: "freezing fog",
    51: "light drizzle", 53: "drizzle", 55: "heavy drizzle",
    56: "freezing drizzle", 57: "freezing drizzle",
    61: "light rain", 63: "rain", 65: "heavy rain",
    66: "freezing rain", 67: "freezing rain",
    71: "light snow", 73: "snow", 75: "heavy snow", 77: "snow grains",
    80: "light showers", 81: "showers", 82: "violent showers",
    85: "snow showers", 86: "heavy snow showers",
    95: "thunderstorm", 96: "thunderstorm with hail", 99: "thunderstorm with hail",
}


def _wmo(code: Any) -> str:
    return _WMO.get(code, f"code {code}")


def _num(value: Any) -> str:
    try:
        return f"{round(float(value))}"
    except (TypeError, ValueError):
        return "?"


# --------------------------------------------------------------------------- #
# Implementations, keyed by the name used in config/tools.json
# --------------------------------------------------------------------------- #


def _search_tool(settings: dict[str, Any] | None) -> Callable[..., str] | None:
    """The `web_search` implementation, or None when no backend is configured.

    The provider is built once, at startup: a bad config should stop the run
    rather than raise on the model's first search. Which vendor answers is
    invisible here — `tools.websearch` in config/server.json picks it.
    """
    try:
        provider = build_provider(settings)
    except SearchConfigError as exc:
        raise ConfigError(f"web search: {exc}") from exc
    if provider is None:
        return None

    def web_search(query: str, max_results: int = 5) -> str:
        text = str(query).strip()
        if not text:
            raise ToolError("query is empty")
        try:
            wanted = int(max_results)
        except (TypeError, ValueError):
            raise ToolError(f"max_results must be a number, got {max_results!r}") from None
        request = SearchRequest(query=text, max_results=min(max(1, wanted), 10))
        try:
            return format_results(provider.search(request), request)
        except SearchError as exc:
            raise ToolError(str(exc)) from None

    return web_search


def _browser_tool(
    box: Toolbox,
    provider_factory: Callable[[], Any] | None,
    profile: AgentConfig,
    settings: dict[str, Any] | None,
) -> Callable[..., str] | None:
    """The `browser` implementation, or None when the selected engine can't run.

    The main agent gets a summary; the browsing transcript is thrown away
    (`tools/browser/custom/agent.py` or `tools/browser/browseruse/agent.py`).
    The profile (`agents/browser/agent.json`) supplies the prompt, the step
    budget and, when set, the tool names the engine may use. Both engines need
    the `tools.browser` block and a provider. The custom engine also needs
    a Chrome-family executable; the browseruse engine needs the `browser_use`
    package, and can resolve a browser on its own. A missing piece skips the
    schema, the same way `web_search` is skipped without a key.
    """
    # Imported here, not at module scope: `tools.browser.custom.agent` imports
    # this module's `Toolbox`, and the harness imports it in turn. Deferring
    # one hop keeps that cycle out of import time.
    from tools.browser import (
        ENGINE_BROWSER_USE,
        BrowserConfigError,
        BrowserError,
        find_chrome,
        load_config,
        run_browser_task,
    )

    try:
        config = load_config(settings)
        if config is None:
            return None
        # One budget for whichever engine runs: the agent profile owns it, not
        # the engine blocks in config/server.json tools.browser.
        if profile.max_steps is not None:
            config = replace(
                config,
                custom=replace(config.custom, max_steps=profile.max_steps),
                browser_use=replace(config.browser_use,
                                    max_steps=profile.max_steps),
            )
        if config.engine == ENGINE_BROWSER_USE:
            # `find_spec` does not import the package; the adapter imports it
            # lazily so a missing install is a clear message, not a crash.
            import importlib.util

            if importlib.util.find_spec("browser_use") is None:
                print("browser: engine is 'browseruse' but the browser_use "
                      "package is not installed; browser is not offered",
                      file=sys.stderr, flush=True)
                return None
        executable = find_chrome(config.chrome)
    except BrowserConfigError as exc:
        raise ConfigError(f"browser: {exc}") from exc
    if config.engine != ENGINE_BROWSER_USE and executable is None:
        print("browser: no Chrome or Chromium found; browser is not "
              "offered", file=sys.stderr, flush=True)
        return None
    if provider_factory is None:
        return None
    try:
        prompt = profile.prompt()
    except (OSError, ConfigError) as exc:
        print(f"browser: cannot read {profile.prompt_path} ({exc}); "
              f"browser is not offered", file=sys.stderr, flush=True)
        return None
    # The browsing agent may search for a page to open before it opens one.
    search = box.get("web_search")

    def browser(task: str, url: str | None = None) -> str:
        if not str(task or "").strip():
            raise ToolError("task is empty")
        worklog_path = None

        def record(messages: list[dict], stop_reason: str, steps: int,
                   error: str | None) -> None:
            """Keep the browsing transcript, which never enters the chat."""
            nonlocal worklog_path
            try:
                worklog_path = write_worklog(
                    "browser", task=str(task).strip(), messages=messages,
                    stop_reason=stop_reason, steps=steps, error=error,
                    extra={"start_url": str(url).strip() if url else None},
                )
            except Exception as exc:  # noqa: BLE001 - a worklog must not fail the run
                print(f"browser worklog: could not write ({exc})",
                      file=sys.stderr, flush=True)

        def record_error(exc: BaseException) -> None:
            """A run that failed before the engine reported a transcript."""
            if worklog_path is not None:
                return  # the engine already recorded this run
            record([], f"error: {type(exc).__name__}", 0,
                   f"{type(exc).__name__}: {exc}")

        def note() -> str:
            return (f"\n\nworklog: {display_path(worklog_path)}"
                    if worklog_path is not None else "")

        try:
            result = run_browser_task(
                task,
                provider=provider_factory(),
                workspace=box.workspace,
                config=config,
                chrome_executable=executable,
                system_prompt=prompt,
                start_url=str(url).strip() if url else None,
                extra_tools=[search] if search is not None else (),
                tool_names=profile.tools,
                announce_steps=profile.max_steps,
                user_id=box.user_id,
                on_event=box.on_event,
                on_transcript=record,
            )
        except BrowserError as exc:
            record_error(exc)
            raise ToolError(f"{exc}{note()}") from None
        except Exception as exc:
            record_error(exc)
            raise
        return result + note()

    return browser


def _coding_tool(
    box: Toolbox,
    provider_factory: Callable[[], Any] | None,
    profile: AgentConfig,
    tool_settings: ToolsSettings | None = None,
) -> Callable[..., str] | None:
    """The `coding_agent` implementation, or None when there is no provider to run it.

    A coding sub-agent with the same shape as `browser`: its own Agent, its
    own profile (`agents/coding_agent/agent.json`: prompt, budget, tool list),
    and a toolbox of the edit-and-test tools — no browsing, no searching, no
    sub-sub-agents.
    The point is context isolation in both directions: the sub-agent's file
    reads and test output never enter the chat's context, and the chat's
    context never enters the sub-agent's — the task and the plan file it is
    given are its entire world. Only the report comes back.
    """
    if provider_factory is None:
        return None
    try:
        prompt = profile.prompt()
    except (OSError, ConfigError) as exc:
        print(f"coding agent: cannot read {profile.prompt_path} ({exc}); "
              f"coding_agent is not offered", file=sys.stderr, flush=True)
        return None

    # The sub-agent's hands: the same implementations the chat has, minus the
    # channels that would leak context back out or multiply agents. Built
    # through `_implementations` so there is one definition of each tool, not
    # a copy that can drift; `browser`/`web_search`/`coding_agent` are
    # filtered out below.
    hands = _implementations(box, provider_factory=None,
                             tool_settings=tool_settings)
    for forbidden in ("browser", "web_search", "coding_agent"):
        hands.pop(forbidden, None)
    if profile.tools is not None:
        # The profile is the final say: a tool the harness has but the agent
        # was not given is not registered at all.
        hands = {name: fn for name, fn in hands.items() if name in profile.tools}

    def coding_agent(task: str, plan_path: str | None = None) -> str:
        if not str(task or "").strip():
            raise ToolError("task is empty")
        workspace = box.workspace
        plan_text = ""
        if plan_path is not None and str(plan_path).strip():
            target = box._resolve(str(plan_path).strip())
            try:
                plan_text = target.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                raise ToolError(f"plan file is not readable: {plan_path} ({exc})") from exc
        task_prompt = str(task).strip()
        if plan_text:
            task_prompt += (f"\n\nThe plan you must follow (read it first, do "
                            f"not re-design it):\n\n{plan_text}")

        # A fresh toolbox per call, scoped to the same workspace: the chat's
        # toolbox is not shared, so a sub-agent edit cannot disturb the main
        # agent's dispatch state, and progress still reaches the page through
        # `box.on_event`.
        # Schemas for the sub-agent come from the same config the chat reads,
        # filtered to the hands it has: descriptions are prompt material, and
        # a copy in code would drift from config/tools.json.
        try:
            specs = {spec["name"]: spec
                     for spec in load_tool_schemas(DEFAULT_TOOLS_PATH)
                     if spec["name"] in hands}
        except ConfigError:
            specs = {}
        sub_box = Toolbox(workspace)
        sub_box.on_event = box.on_event
        sub_box.user_id = box.user_id
        sub_box.allowed_roots = box.allowed_roots
        sub_box.secret_roots = box.secret_roots
        for name in sorted(hands):
            spec = specs.get(name)
            sub_box.register(Tool(
                name=name,
                description=(spec or {}).get("description", name),
                parameters=(spec or {}).get("parameters", {"type": "object",
                                                           "properties": {}}),
                fn=hands[name],
            ))

        from .harness import Agent  # deferred: harness imports this module

        def forward(event: str, payload: dict[str, Any]) -> None:
            """Tool activity and the stop, on the page's channel. A nested
            `start` or `final` would be drawn as if the main agent had said
            it, so they are not forwarded."""
            if box.on_event is None:
                return
            if event == "tool_result":
                first = str(payload.get("result") or "").splitlines()[0:1]
                box.on_event("coding", {
                    "phase": "tool",
                    "name": payload.get("name"),
                    "detail": first[0][:160] if first else "",
                })
            elif event == "stop":
                box.on_event("coding", {"phase": "stop",
                                        "detail": payload.get("reason")})

        budget = profile.max_steps
        agent = Agent(
            provider=provider_factory(),
            toolbox=sub_box,
            system_prompt=prompt,  # the policy; the task is the first user message
            max_steps=budget if budget is not None else DEFAULT_MAX_STEPS,
            live_context=lambda: compose(date=now_line(), user_id=box.user_id,
                                         max_steps=budget, scope="this task"),
            on_event=forward,
        )
        try:
            result = agent.run(task_prompt)
        except Exception as exc:  # noqa: BLE001 - record the failure, then report it
            try:
                log_path = write_worklog(
                    "coding_agent", task=task_prompt, messages=[],
                    stop_reason="error", steps=0,
                    error=f"{type(exc).__name__}: {exc}",
                    extra={"plan_path": plan_path},
                )
                worklog = f"\n\nworklog: {display_path(log_path)}"
            except Exception:  # noqa: BLE001 - a worklog must not hide the error
                worklog = ""
            raise ToolError(
                f"the coding agent failed: {type(exc).__name__}: {exc}{worklog}"
            ) from exc
        # The full transcript goes to the worklog; only the report below
        # reaches the chat. Written before the provider-error check so a failed
        # run still leaves its context on disk.
        try:
            log_path = write_worklog(
                "coding_agent", task=task_prompt, messages=result.messages,
                stop_reason=result.stop_reason, steps=result.steps,
                error=result.error, extra={"plan_path": plan_path},
            )
            worklog = f"\n\nworklog: {display_path(log_path)}"
        except Exception as exc:  # noqa: BLE001 - the report still matters
            worklog = f"\n\nworklog: could not be written ({exc})"
        if result.stop_reason == "provider_error":
            raise ToolError(f"the coding model failed: {result.error}{worklog}")
        summary = (result.text or "").strip()
        footer = (f"the coding agent finished after {result.steps} steps"
                  if result.stop_reason == "final_answer"
                  else f"the coding agent ran out of steps after "
                       f"{result.steps} (budget {profile.max_steps})")
        if not summary:
            summary = ("the coding agent finished without a written report; "
                       "check the working tree and the test output yourself")
        return f"{footer}.\n\n{summary}{worklog}"

    return coding_agent


def _implementations(box: Toolbox,
                     provider_factory: Callable[[], Any] | None = None,
                     browser_agent: AgentConfig | None = None,
                     coding_agent: AgentConfig | None = None,
                     tool_settings: ToolsSettings | None = None,
                     only: frozenset[str] | None = None,
                     ) -> dict[str, Callable[..., str]]:
    if tool_settings is None:
        tool_settings = load_server_config().tools

    def wants(name: str) -> bool:
        return only is None or name in only
    def list_dir(path: str = ".") -> str:
        target = box._resolve(path)
        if not target.is_dir():
            raise ToolError(f"not a directory: {path!r}")
        entries = sorted(
            (e for e in target.iterdir()
             if not _in_roots(e.resolve(), box.secret_roots)),
            key=lambda p: (p.is_file(), p.name),
        )
        if not entries:
            return f"{path} is empty"
        lines = [f"{'d' if e.is_dir() else 'f'} {e.name}" for e in entries]
        return "\n".join(lines)

    def read_file(path: str, max_bytes: int = 20000) -> str:
        target = box._resolve(path)
        if not target.is_file():
            raise ToolError(f"no such file: {path!r}")
        data = target.read_bytes()[: max(1, int(max_bytes))]
        return data.decode("utf-8", "replace") or "(empty file)"

    def write_file(path: str, content: str) -> str:
        target = box._resolve(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return (f"wrote {len(content)} chars to "
                f"/{target.relative_to(box.workspace)}")

    def delete_file(path: str) -> str:
        """Remove a file or folder after saving a backup in the trashcan."""
        target = box._resolve(path)
        if target == box.workspace:
            raise ToolError("cannot delete the workspace root")
        roots = box.allowed_roots if box.allowed_roots is not None else box.secret_roots
        if (target in box.allowed_files
                or any(target == root or target in root.parents for root in roots)):
            raise ToolError(f"cannot delete a protected path: {path!r}")
        if not target.exists() and not target.is_symlink():
            raise ToolError(f"no such file: {path!r}")
        relative = target.relative_to(box.workspace)
        if tool_settings.trashcan:
            try:
                saved = move_to_trash(box.workspace, box.user_id or "operator",
                                      target)
            except (OSError, ValueError) as exc:
                raise ToolError(f"could not back up before delete: {exc}") from None
            return (f"moved /{relative} to "
                    f"/{saved.relative_to(box.workspace)}")
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)
        else:
            target.unlink()
        return f"deleted /{relative} (no backup; tools.trashcan is false)"

    def read_document(path: str, start_page: int | None = None,
                      end_page: int | None = None) -> str:
        """Text of a PDF, Office, markdown or text file, page by page."""
        from ..attachments.protocol import AttachmentError
        from ..attachments.read import read_document as extract_document

        target = box._resolve(path)
        if not target.is_file():
            raise ToolError(f"no such file: {path!r}")
        limits = tool_settings.read_document
        try:
            start = _page_arg(start_page, "start_page")
            end = _page_arg(end_page, "end_page")
            return extract_document(
                target, start_page=start, end_page=end,
                max_chars=limits.max_chars, max_pages=limits.max_pages,
            )
        except AttachmentError as exc:
            raise ToolError(str(exc)) from None

    def _command_argv(argv: list[str]) -> list[str]:
        """Wrap a child command in the sandbox when the toolbox is confined."""
        if box.allowed_roots is None:
            return argv
        try:
            return sandbox_argv(argv, workspace=box.workspace,
                                roots=box.allowed_roots)
        except SandboxError as exc:
            raise ToolError(str(exc)) from None

    def run_python(code: str, timeout_seconds: int = 10) -> str:
        if _mentions_secrets(box, str(code)):
            raise ToolError("commands cannot access the secrets folder")
        argv = _command_argv([sys.executable, "-c", code])
        try:
            proc = subprocess.run(
                argv,
                cwd=box.workspace,
                capture_output=True,
                text=True,
                timeout=min(max(1, int(timeout_seconds)), 30),
            )
        except subprocess.TimeoutExpired:
            raise ToolError(f"python timed out after {timeout_seconds}s") from None
        output = (proc.stdout or "") + (("\n[stderr]\n" + proc.stderr) if proc.stderr else "")
        return f"exit code {proc.returncode}\n{output.strip() or '(no output)'}"

    def run_terminal_command(command: str, timeout_seconds: int = 30) -> str:
        if _mentions_secrets(box, str(command)):
            raise ToolError("commands cannot access the secrets folder")
        argv = _command_argv(["/bin/sh", "-c", command])
        try:
            proc = subprocess.run(
                argv,
                cwd=box.workspace,
                capture_output=True,
                text=True,
                timeout=min(max(1, int(timeout_seconds)), 120),
            )
        except subprocess.TimeoutExpired:
            raise ToolError(f"command timed out after {timeout_seconds}s") from None
        output = (proc.stdout or "") + (("\n[stderr]\n" + proc.stderr) if proc.stderr else "")
        return f"exit code {proc.returncode}\n{output.strip() or '(no output)'}"

    def weather(location: str, days: int = 3, units: str = "celsius") -> str:
        """Current conditions and a short forecast, via Open-Meteo (no key).

        The tool owns the units: it asks the API for the requested scale and
        labels the output with it, so the model never has to convert anything.
        """
        n = min(max(1, int(days)), 7)
        raw = str(units).strip().lower()
        temp_unit = "fahrenheit" if raw.startswith("f") else "celsius" if raw.startswith("c") else None
        if temp_unit is None:
            raise ToolError(f"unknown units {units!r}; use 'celsius' or 'fahrenheit'")
        deg = "°F" if temp_unit == "fahrenheit" else "°C"
        q = urlencode({"name": location, "count": 1, "language": "en", "format": "json"})
        hits = _get_json("geocoding-api.open-meteo.com", f"/v1/search?{q}").get("results") or []

        if hits:
            place = hits[0]
        elif location.strip().isdigit():  # Open-Meteo has no postal codes; Zippopotam does (US).
            z = _get_json("api.zippopotam.us", f"/us/{location.strip()}")
            p = (z.get("places") or [{}])[0]
            place = {
                "name": p.get("place name", location),
                "admin1": p.get("state", ""),
                "country_code": "US",
                "latitude": p.get("latitude"),
                "longitude": p.get("longitude"),
            }
        else:
            raise ToolError(f"no place found for {location!r}")

        params = urlencode({
            "latitude": place.get("latitude"),
            "longitude": place.get("longitude"),
            "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m",
            "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
            "timezone": "auto",
            "forecast_days": n,
            "temperature_unit": temp_unit,
            "wind_speed_unit": "mph",
        })
        data = _get_json("api.open-meteo.com", f"/v1/forecast?{params}")
        cur = data.get("current") or {}
        daily = data.get("daily") or {}
        if not cur or not daily.get("time"):
            raise ToolError("weather service returned no forecast")

        where = ", ".join(str(b) for b in (place.get("name"), place.get("admin1"), place.get("country_code")) if b)
        lines = [f"{where} — {str(cur.get('time', '?')).replace('T', ' ')} local"]
        lines.append(
            f"now: {_num(cur.get('temperature_2m'))} {deg}, {_wmo(cur.get('weather_code'))}, "
            f"feels {_num(cur.get('apparent_temperature'))} {deg}, "
            f"humidity {_num(cur.get('relative_humidity_2m'))}%, "
            f"wind {_num(cur.get('wind_speed_10m'))} mph"
        )
        pop = daily.get("precipitation_probability_max") or []
        for i, date in enumerate(daily["time"]):
            chance = f", {pop[i]}% precip" if i < len(pop) and pop[i] is not None else ""
            lines.append(
                f"{'today' if i == 0 else date}: "
                f"{_num(daily['temperature_2m_min'][i])}-{_num(daily['temperature_2m_max'][i])} {deg}, "
                f"{_wmo(daily['weather_code'][i])}{chance}"
            )
        return "\n".join(lines)

    def pdf_fill(pdf_path: str, fields: dict | None = None, out_path: str | None = None) -> str:
        """Fill a PDF form. With no `fields`, return the form map: the exact
        key strings this PDF takes. With `fields`, place each value and report
        one status (ok/trunc/miss/fail) per field plus a VERDICT line."""
        from tools.pdffill import fill_pdf

        src = box._resolve(pdf_path)
        dst = box._resolve(out_path) if out_path else None
        try:
            return fill_pdf(src, fields or {}, dst)
        except ImportError:
            raise ToolError("PyMuPDF is not installed (python3 -m pip install --user pymupdf)") from None

    def gmail_latency(user: str | None = None, days: int | None = None,
                      slowest: int = 5) -> str:
        """Email triage model latency report from the triager worklogs."""
        from tools.gmail_latency.report import latency_report

        if box.allowed_roots is not None:
            # A normal user reads only their own triager worklogs.
            wanted = str(user).strip() if user is not None else ""
            if wanted and wanted != (box.user_id or ""):
                raise ToolError("gmail_latency can only read your own worklogs")
            user = box.user_id
        return latency_report(user=user or None, days=days, slowest=slowest)

    implementations: dict[str, Callable[..., str]] = {
        "weather": weather,
        "gmail_latency": gmail_latency,
        "list_dir": list_dir,
        "read_file": read_file,
        "write_file": write_file,
        "delete_file": delete_file,
        "read_document": read_document,
        "run_python": run_python,
        "run_terminal_command": run_terminal_command,
        "pdf_fill": pdf_fill,
    }
    if wants("web_search"):
        search = _search_tool(tool_settings.websearch)
        if search is not None:
            implementations["web_search"] = search
    if wants("browser"):
        browser = _browser_tool(box, provider_factory,
                                browser_agent or load_agent("browser"),
                                tool_settings.browser)
        if browser is not None:
            implementations["browser"] = browser
    if wants("coding_agent"):
        coding = _coding_tool(box, provider_factory,
                              coding_agent or load_agent("coding_agent"),
                              tool_settings)
        if coding is not None:
            implementations["coding_agent"] = coding
    return implementations


def _page_arg(value: Any, name: str) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ToolError(f"{name} must be an integer") from None


def _in_roots(path: Path, roots: tuple[Path, ...]) -> bool:
    return any(path == root or root in path.parents for root in roots)


def _mentions_secrets(box: Toolbox, text: str) -> bool:
    """True when a shell or Python string names a secret folder."""
    for root in box.secret_roots:
        candidates = [str(root)]
        try:
            rel = root.relative_to(box.workspace).as_posix()
            if rel not in ("", "."):
                candidates.append(rel)
        except ValueError:
            pass
        if any(token and token in text for token in candidates):
            return True
    return False


def build_toolbox(
    workspace: Path,
    schemas_path: str | Path | None = None,
    max_output: int = 10000,
    provider_factory: Callable[[], Any] | None = None,
    on_event: Callable[[str, dict[str, Any]], None] | None = None,
    agent_tools: frozenset[str] | None = None,
    browser_agent: AgentConfig | None = None,
    coding_agent: AgentConfig | None = None,
    tool_settings: ToolsSettings | None = None,
) -> Toolbox:
    """Build a toolbox by binding `config/tools.json` to the implementations above.

    `provider_factory` builds a fresh provider for tools that run a sub-agent;
    `on_event` is where that sub-agent's progress is reported. `agent_tools`
    is the calling agent's profile list: None means every tool the harness has.
    `tool_settings` comes from config/server.json; without it, that file is read.
    """
    if tool_settings is None:
        tool_settings = load_server_config().tools
    box = Toolbox(workspace, max_output)
    box.on_event = on_event
    implementations = _implementations(box, provider_factory, browser_agent,
                                       coding_agent, tool_settings,
                                       only=agent_tools)
    if agent_tools is not None:
        implementations = {name: fn for name, fn in implementations.items()
                           if name in agent_tools}
    path = Path(schemas_path) if schemas_path is not None else DEFAULT_TOOLS_PATH

    for spec in load_tool_schemas(path):
        name = spec["name"]
        if agent_tools is not None and name not in agent_tools:
            # The profile chose not to give this agent the tool. A tool the
            # agent cannot call is not a broken install.
            continue
        fn = implementations.get(name)
        if fn is None and name in OPTIONAL_TOOLS:
            continue  # e.g. web_search with no tools.websearch block
        if fn is None:
            raise ConfigError(
                f"tool {name!r} is declared in {path} but has no implementation. "
                f"Implemented: {', '.join(sorted(implementations))}"
            )
        box.register(
            Tool(
                name=name,
                description=spec["description"],
                parameters=spec["parameters"],
                fn=fn,
            )
        )
    return box
