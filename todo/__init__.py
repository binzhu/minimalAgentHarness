"""Universal to-do lists for Franky.

A small, self-contained package with its own SQLite file (`todo/todos.db`):

* `models`  — enums and input validation (list type, scope, item status),
* `db`      — schema init, migrations and one connection helper,
* `service` — CRUD, access checks, scope resolution and batched reads,
* `api`     — REST dispatch for the web widget (`/api/todo/*`),
* `tools`   — thin agent-facing tool wrappers.
"""

from .models import (
    ItemStatus,
    ListType,
    Scope,
    TodoError,
    TodoForbidden,
    TodoNotFound,
)
from .service import TodoService
from .api import TodoApi

__all__ = [
    "ItemStatus",
    "ListType",
    "Scope",
    "TodoApi",
    "TodoError",
    "TodoForbidden",
    "TodoNotFound",
    "TodoService",
]
