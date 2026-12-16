"""The browsing sub-agent: a second, short-lived agent behind one tool.

A page dump is exactly the kind of context that ruins a conversation: a few
snapshots are tens of thousands of characters of navigation menus and cookie
banners, and the main transcript would carry them forever. So the main agent
never sees the browser. It calls `browser(task)` and gets back one
summary; the page text, the clicks and the wrong turns live in a transcript
that dies with the call.

The sub-agent is an ordinary `Agent` with a small toolbox aimed at one tab. It
needs no special loop support — the harness already runs loops, and its
`max_steps` guard is what keeps an aimless browse from spending the budget.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Sequence

from miniagent.agent.clock import now_line
from miniagent.agent.context import compose
from miniagent.agent.harness import Agent
from miniagent.agent.providers import Provider
from miniagent.agent.tools import Tool, Toolbox

from ..config import BrowserConfig
from ..errors import BrowserError
from ..summary import compose_summary
from .cdp import Chrome, Page


def _browser_tools(page: Page, state: dict[str, int]) -> list[Tool]:
    """The actuator set. Descriptions are prompt text; write them for a stranger."""

    def navigate(url: str) -> str:
        state["pages"] += 1
        return page.navigate(url)

    def snapshot() -> str:
        return page.snapshot()

    def click(id: int) -> str:
        return page.click(id)

    def type_text(id: int, text: str, submit: bool = False) -> str:
        return page.type_text(id, text, submit)

    def press(key: str) -> str:
        return page.press(key)

    def scroll(pages: float = 1.0) -> str:
        return page.scroll(pages)

    def back() -> str:
        return page.back()

    return [
        Tool(
            name="browser_navigate",
            description=(
                "Open an http(s) URL in the browser and return a snapshot of the page. "
                "Use a full URL. This is how you start, and how you follow a link the "
                "snapshot did not list."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "url": {"type": "string",
                            "description": "Full http:// or https:// address."},
                },
                "required": ["url"],
            },
            fn=navigate,
        ),
        Tool(
            name="browser_snapshot",
            description=(
                "Read the current page again: its URL, title, visible text, and numbered "
                "interactive elements. Use it after anything that changes the page "
                "without returning a snapshot, or when a click's result is unclear."
            ),
            parameters={"type": "object", "properties": {}},
            fn=snapshot,
        ),
        Tool(
            name="browser_click",
            description=(
                "Click one numbered element from the latest snapshot, then return the "
                "resulting page. Ids are only valid on the page they came from."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "id": {"type": "integer",
                           "description": "The [number] of the element in the snapshot."},
                },
                "required": ["id"],
            },
            fn=click,
        ),
        Tool(
            name="browser_type",
            description=(
                "Click into a text field or search box by its numbered id and type text "
                "into it. Set submit=true to press Enter afterwards, which usually "
                "submits a search or a form."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "id": {"type": "integer",
                           "description": "The [number] of the input in the snapshot."},
                    "text": {"type": "string", "description": "What to type."},
                    "submit": {"type": "boolean",
                               "description": "Press Enter after typing. Default false."},
                },
                "required": ["id", "text"],
            },
            fn=type_text,
        ),
        Tool(
            name="browser_press",
            description=(
                "Press one key in the focused element or the page. Useful for Escape "
                "(close a dialog, stop a load), Tab, Arrow/Page keys, and Backspace."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "key": {"type": "string",
                            "enum": ["Enter", "Tab", "Escape", "Backspace", "ArrowUp",
                                     "ArrowDown", "PageUp", "PageDown"]},
                },
                "required": ["key"],
            },
            fn=press,
        ),
        Tool(
            name="browser_scroll",
            description=(
                "Scroll down, returning the page afterwards. The snapshot already "
                "contains the whole page's text, so use this only to trigger lazy "
                "loading or to reach a fixed element."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "pages": {"type": "number",
                              "description": "How many viewports to scroll (0.25-5). Default 1."},
                },
            },
            fn=scroll,
        ),
        Tool(
            name="browser_back",
            description="Go back to the previous page and return its snapshot.",
            parameters={"type": "object", "properties": {}},
            fn=back,
        ),
    ]


def run_browser_task(
    task: str,
    *,
    provider: Provider,
    workspace: Path | str,
    config: BrowserConfig,
    chrome_executable: str,
    system_prompt: str,
    start_url: str | None = None,
    extra_tools: Sequence[Tool] = (),
    tool_names: Sequence[str] | None = None,
    announce_steps: int | None = None,
    user_id: str | None = None,
    on_event: Callable[[str, dict[str, Any]], None] | None = None,
    on_transcript: Callable[[list[dict], str, int, str | None], None] | None = None,
) -> str:
    """Browse for one task and return the sub-agent's summary.

    The browser, the tab, and the sub-agent's transcript are discarded here;
    the returned string is the only thing that reaches the caller's context.
    `on_transcript` is the escape hatch for a worklog: it receives the full
    message list before it is dropped, and must not send it to the chat.
    `tool_names` is the agent profile's list; None keeps the full set.
    """
    task = str(task or "").strip()
    if not task:
        raise BrowserError("task is empty")

    with Chrome(chrome_executable, headless=config.headless) as chrome:
        page = Page(
            chrome.page_websocket(),
            timeout=float(config.timeout_seconds),
            max_page_chars=config.custom.max_page_chars,
            user_agent=config.custom.user_agent,
            headers=config.custom.headers,
        )
        with page:
            state = {"pages": 0}
            toolbox = Toolbox(workspace, max_output=config.custom.max_page_chars + 2500)
            allowed = set(tool_names) if tool_names is not None else None
            for tool in _browser_tools(page, state):
                if allowed is None or tool.name in allowed:
                    toolbox.register(tool)
            for tool in extra_tools:
                # e.g. the main conversation's web_search, when it has one.
                if allowed is None or tool.name in allowed:
                    toolbox.register(tool)

            def forward(event: str, payload: dict[str, Any]) -> None:
                """Turn the sub-agent's trace into a few progress events.

                The main page's own events are not reused: a nested `start` or
                `final` would be drawn as if the main agent had said it. This
                is a separate, informational channel.
                """
                if on_event is None:
                    return
                if event == "tool_result":
                    first = str(payload.get("result") or "").splitlines()[0:1]
                    on_event("browser", {
                        "phase": "tool",
                        "name": payload.get("name"),
                        "detail": first[0][:160] if first else "",
                    })
                elif event == "stop":
                    on_event("browser", {"phase": "stop",
                                         "detail": payload.get("reason")})

            prompt = task
            if start_url:
                # Load it before the model's first step: the snapshot is the
                # first thing it needs anyway, and a broken URL is better
                # reported to the main agent than spent as a sub-agent step.
                opening = page.navigate(start_url)
                state["pages"] += 1
                prompt = f"{task}\n\nStart on this page (already open):\n\n{opening}"

            agent = Agent(
                provider=provider,
                toolbox=toolbox,
                system_prompt=system_prompt,
                max_steps=config.custom.max_steps,
                live_context=lambda: compose(date=now_line(), user_id=user_id,
                                             max_steps=announce_steps,
                                             scope="this task"),
                on_event=forward,
            )
            result = agent.run(prompt)
            # Measure what this cost *before* throwing it away. The report is
            # the same one /context shows: prompt, tool schemas, every page
            # snapshot and tool result the sub-agent accumulated. That number
            # is the reason this is a sub-agent, so it goes back with the
            # summary — at the bottom, and clearly marked as discarded.
            report = agent.context_report()
            used_messages = len(agent.messages)
            used_chars = report.chars
            used_tokens = report.tokens
            if on_transcript is not None:
                # The full browsing transcript: page snapshots, clicks, wrong
                # turns. It goes to the worklog, never to the main chat.
                on_transcript(result.messages, result.stop_reason,
                              result.steps, result.error)

    if result.stop_reason == "provider_error":
        raise BrowserError(f"the browsing model failed: {result.error}")

    summary = (result.text or "").strip()
    pages = state["pages"]
    if result.stop_reason == "max_steps" and not summary:
        # The budget ran out mid-browse. There is still a useful message in
        # the last thing it said, so hand that back rather than nothing.
        for message in reversed(result.messages):
            if message.get("role") == "assistant" and message.get("content"):
                summary = str(message["content"]).strip()
                break

    visited = f"{pages} page(s)" if pages else "no pages opened"
    if result.stop_reason == "max_steps":
        footer = (f"the browser agent ran out of its {config.custom.max_steps}-step budget "
                  f"after {visited}; the answer may be incomplete")
    else:
        footer = f"finished after {result.steps} step(s), {visited}"

    context = (
        f"\n\nbrowsing context: {used_messages} messages, "
        f"{used_chars:,} chars ~ {used_tokens:,} tokens "
        "(discarded; not part of this conversation)"
    )
    return compose_summary(footer, summary, context)

