"""Bind the Gmail tools to one user's connected mailbox.

Both tools act only on the signed-in user's own token: `gmail_search` finds
past mail and `gmail_attachment` lists or downloads one message's attachments.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from ..agent.tools import Tool, Toolbox, ToolError
from ..config import (
    DEFAULT_TOOLS_PATH,
    ConfigError,
    GmailSettings,
    load_tool_schemas,
)
from ..server.oauth import OAuthError
from .accounts import GmailAccounts
from .api import GmailClient, GmailError
from .attachments import (
    decode_attachment,
    human_size,
    list_attachments,
    resolve_attachment,
    save_attachment,
)
from .message import parse_message
from .search import search_mail

NOT_CONNECTED = (
    "Gmail is not connected for this user. Ask them to open the "
    "chat drawer and click the Gmail icon to connect their mailbox.")


def bind_gmail_tools(toolbox: Toolbox, accounts: GmailAccounts, *,
                     user_id: str, settings: GmailSettings,
                     attachments_dir: str | Path,
                     allowed: frozenset[str] | None = None,
                     schemas_path: str | Path | None = None,
                     client_factory: Callable[[str], Any] | None = None,
                     ) -> None:
    """Register (or replace) `gmail_search` and `gmail_attachment`.

    `allowed` is the agent profile's tool list; None means every tool. The
    tools are registered even while the mailbox is not connected, so a user
    who connects Gmail after the chat was built can use them at once; each
    call checks the token and reports clearly when it is missing.
    `client_factory` exists for tests; the normal path builds a `GmailClient`
    from the user's stored token.
    """
    path = Path(schemas_path) if schemas_path is not None else DEFAULT_TOOLS_PATH
    specs = {spec["name"]: spec for spec in load_tool_schemas(path)}
    # Last listing per message id. Gmail can re-issue attachment ids between
    # calls, so the earlier list maps an old id to the part's position.
    recent: dict[str, list] = {}

    def remember(mid: str, notes: list) -> None:
        recent.pop(mid, None)
        recent[mid] = notes
        while len(recent) > 32:
            recent.pop(next(iter(recent)))

    def make_client() -> Any:
        if client_factory is not None:
            return client_factory(user_id)
        store = accounts.store(user_id)
        return GmailClient(store.access_token, store.expire_access)

    def require_connected() -> None:
        if not accounts.connected(user_id):
            raise ToolError(NOT_CONNECTED)

    def gmail_search(query: str, max_results: int | None = None) -> str:
        require_connected()
        cap = settings.search.max_results
        try:
            wanted = 5 if max_results is None else int(max_results)
        except (TypeError, ValueError):
            raise ToolError("max_results must be an integer") from None
        limit = max(1, min(wanted, cap))
        try:
            return search_mail(
                make_client(), query,
                max_results=limit,
                body_chars=settings.search.body_chars,
            )
        except ValueError as exc:
            raise ToolError(str(exc)) from None
        except (GmailError, OAuthError) as exc:
            raise ToolError(f"Gmail search failed: {exc}") from None

    def gmail_attachment(message_id: str,
                         attachment_id: str | None = None) -> str:
        require_connected()
        mid = str(message_id or "").strip()
        if not mid:
            raise ToolError("message_id must not be empty")
        try:
            client = make_client()
            raw = client.get_message(mid)
            notes = list_attachments(raw)
            try:
                subject = parse_message(raw).subject or "(no subject)"
            except ValueError:
                subject = "(no subject)"
            if attachment_id is None or not str(attachment_id).strip():
                remember(mid, notes)
                return _format_listing(mid, subject, notes)
            wanted = str(attachment_id).strip()
            info = resolve_attachment(notes, recent.get(mid) or [], wanted)
            if info is None:
                raise ToolError(
                    f"Message {mid} has no attachment with id {wanted!r}. "
                    "Call gmail_attachment with only message_id to list "
                    "the attachments.")
            remember(mid, notes)
            limit = settings.attachment.max_mb * 1024 * 1024
            if info.size > limit:
                raise ToolError(
                    f'"{info.filename}" is {human_size(info.size)}, over the '
                    f"gmail.attachment.max_mb limit of "
                    f"{settings.attachment.max_mb} MB")
            data = decode_attachment(
                client.get_attachment(mid, info.attachment_id))
            if len(data) > limit:
                raise ToolError(
                    f'"{info.filename}" is {human_size(len(data))}, over the '
                    f"gmail.attachment.max_mb limit of "
                    f"{settings.attachment.max_mb} MB")
            saved = save_attachment(attachments_dir, mid, info, data)
            return _format_saved(mid, saved)
        except ValueError as exc:
            raise ToolError(str(exc)) from None
        except (GmailError, OAuthError) as exc:
            raise ToolError(f"Gmail attachment failed: {exc}") from None

    implementations = {
        "gmail_search": gmail_search,
        "gmail_attachment": gmail_attachment,
    }
    for name, fn in implementations.items():
        if allowed is not None and name not in allowed:
            continue
        spec = specs.get(name)
        if spec is None:
            raise ConfigError(f"tool {name!r} is missing from {path}")
        tool = Tool(
            name=name,
            description=spec["description"],
            parameters=spec["parameters"],
            fn=fn,
        )
        if toolbox.get(name) is None:
            toolbox.register(tool)
        else:
            toolbox.replace(tool)


def _format_listing(mid: str, subject: str, notes: list) -> str:
    if not notes:
        return f'Message {mid} ("{subject}") has no attachments.'
    lines = [f'Message {mid} ("{subject}"): '
             f"{len(notes)} attachment(s)"]
    for index, item in enumerate(notes, start=1):
        lines.append(f"[{index}] {item.filename} | {item.mime} | "
                     f"{human_size(item.size)}")
        lines.append(f"    attachment_id: {item.attachment_id}")
    return "\n".join(lines)


def _format_saved(mid: str, saved: Any) -> str:
    label = saved.filename.replace("[", "(").replace("]", ")")
    return "\n".join([
        f'Downloaded "{saved.filename}" ({human_size(saved.size)}) '
        f"from message {mid}.",
        f"Give the user this markdown link: "
        f"[{label}](/gmail/attachment/{saved.key})",
        f"Saved file: {saved.path}",
    ])


__all__ = ["bind_gmail_tools"]
