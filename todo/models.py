"""Models and validation for the todo feature.

Lists have a `list_type` (purpose) and a `scope` (who shares them). Items are
either `open` or `done`. All values are stored as plain strings; the enums
below are the single source of truth for what is allowed.
"""

from __future__ import annotations

from enum import Enum
from typing import Any


class TodoError(ValueError):
    """A bad todo request. The API turns this into HTTP 400."""


class TodoNotFound(TodoError):
    """The list or item does not exist (or is not visible to this user)."""


class TodoForbidden(TodoError):
    """The list exists, but this user is not on its access list."""


class ListType(str, Enum):
    todo = "todo"
    shopping = "shopping"
    travel = "travel"
    project = "project"
    other = "other"


class Scope(str, Enum):
    personal = "personal"
    family = "family"


class ItemStatus(str, Enum):
    open = "open"
    done = "done"


LIST_TYPES = tuple(item.value for item in ListType)
SCOPES = tuple(item.value for item in Scope)
STATUSES = tuple(item.value for item in ItemStatus)


def parse_list_type(value: Any, default: ListType = ListType.todo) -> ListType:
    if value is None or str(value).strip() == "":
        return default
    text = str(value).strip().lower()
    try:
        return ListType(text)
    except ValueError:
        raise TodoError(
            f"unknown list_type {value!r}; use one of {', '.join(LIST_TYPES)}"
        ) from None


def parse_scope(value: Any, default: Scope | None = Scope.personal) -> Scope:
    if value is None or str(value).strip() == "":
        if default is None:
            raise TodoError(f"scope is required; use one of {', '.join(SCOPES)}")
        return default
    text = str(value).strip().lower()
    try:
        return Scope(text)
    except ValueError:
        raise TodoError(
            f"unknown scope {value!r}; use one of {', '.join(SCOPES)}"
        ) from None


def parse_status(value: Any, default: ItemStatus = ItemStatus.open) -> ItemStatus:
    if value is None or str(value).strip() == "":
        return default
    text = str(value).strip().lower()
    try:
        return ItemStatus(text)
    except ValueError:
        raise TodoError(
            f"unknown status {value!r}; use one of {', '.join(STATUSES)}"
        ) from None


def parse_title(value: Any, field: str = "title") -> str:
    text = str(value or "").strip()
    if not text:
        raise TodoError(f"{field} is required")
    return text[:500]


def parse_notes(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text[:4000] if text else None


def parse_reminder_id(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text[:200] if text else None


def parse_position(value: Any) -> int:
    if isinstance(value, bool):
        raise TodoError("position must be an integer")
    try:
        return int(value)
    except (TypeError, ValueError):
        raise TodoError(f"position must be an integer, got {value!r}") from None


def parse_user_ids(value: Any) -> list[str] | None:
    """A list of non-empty user ids, in order and without duplicates."""
    if value is None:
        return None
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        raise TodoError("user_ids must be a list of user ids")
    ids: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise TodoError("user_ids must contain strings")
        user_id = item.strip().lower()
        if not user_id:
            continue
        if user_id not in ids:
            ids.append(user_id)
    return ids
