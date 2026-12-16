"""Bind the records tools (`save_record`, `get_records`) to a Toolbox."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..agent.tools import Tool, Toolbox, ToolError
from ..config import DEFAULT_TOOLS_PATH, ConfigError, load_tool_schemas
from .store import RecordStore


def _num(value: float) -> str:
    if float(value).is_integer():
        return str(int(value))
    return f"{value:.4f}".rstrip("0").rstrip(".")


def _value(record: dict[str, Any]) -> str:
    if record.get("value_num") is not None:
        text = _num(record["value_num"])
    else:
        text = str(record.get("value_text") or "")
    unit = record.get("unit")
    return f"{text} {unit}" if unit else text


def _change(amount: float, unit: str | None) -> str:
    sign = "+" if amount > 0 else ""
    text = f"{sign}{_num(amount)}"
    return f"{text} {unit}" if unit else text


def _entity_lines(entities: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for entity in entities:
        aliases = ", ".join(entity.get("aliases") or []) or "none"
        display = entity.get("display") or entity["name"]
        lines.append(
            f"- {entity['name']} ({entity.get('kind')}): {display} "
            f"— aliases: {aliases}")
    return lines


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes"}
    return bool(value)


def bind_record_tools(toolbox: Toolbox, store: RecordStore,
                      schemas_path: str | Path | None = None, *,
                      allowed: frozenset[str] | None = None) -> None:
    """Register (or replace) `save_record` and `get_records`.

    `allowed` is the agent profile's tool list; None means every tool.
    """
    path = Path(schemas_path) if schemas_path is not None else DEFAULT_TOOLS_PATH
    specs = {spec["name"]: spec for spec in load_tool_schemas(path)}

    def save_record(entity: str, attribute: str, value: Any,
                    unit: str | None = None, date: str | None = None,
                    note: str | None = None, kind: str | None = None,
                    alias: str | None = None) -> str:
        try:
            result = store.add(entity, attribute, value, unit=unit, date=date,
                               note=note, kind=kind, alias=alias)
        except ValueError as exc:
            raise ToolError(str(exc)) from None
        if result["status"] == "need_entity":
            lines = [f'No entity match for "{result["input"]}".',
                     "Known entities:"]
            lines.extend(_entity_lines(result["entities"]))
            lines.append(
                f'Call save_record again with entity set to one of these names '
                f'and alias="{result["input"]}". To create a new entity, call '
                'again with the phrase as entity and pass kind.')
            return "\n".join(lines)
        record = result["record"]
        target = result["entity"]
        if result["created"]:
            head = (f"Created entity {target['name']} ({target['kind']}) "
                    f"and saved: {record['attribute']} = {_value(record)} "
                    f"({record['date']}).")
        else:
            head = (f"Saved under {target['name']}: {record['attribute']} = "
                    f"{_value(record)} ({record['date']}).")
        lines = [head]
        if result["alias_added"] and result.get("alias_saved"):
            lines.append(f'Alias saved: "{result["alias_saved"]}".')
        if result["alias_conflict"]:
            lines.append(f'Note: "{result["input"]}" is already an alias of '
                         f'{result["alias_conflict"]}; not added here.')
        previous = result.get("previous")
        if previous is not None:
            line = f"Previous: {_value(previous)} on {previous['date']}"
            if result.get("change") is not None:
                line += f", change {_change(result['change'], record['unit'])}"
            lines.append(line + ".")
        return "\n".join(lines)

    def get_records(entity: str, attribute: str | None = None,
                    history: bool = False, limit: int = 10) -> str:
        try:
            if _as_bool(history):
                result = store.history(entity, attribute=attribute, limit=limit)
            else:
                result = store.latest(entity, attribute=attribute)
        except ValueError as exc:
            raise ToolError(str(exc)) from None
        status = result["status"]
        if status == "unknown_entity":
            lines = [f'No records for entity "{result["input"]}".',
                     "Known entities:"]
            lines.extend(_entity_lines(result["entities"]))
            lines.append("Call again with one of these names.")
            return "\n".join(lines)
        target = result["entity"]
        name = target["name"]
        display = target.get("display") or name
        if status == "no_records":
            return f"No records saved yet for {name} ({display})."
        if status == "unknown_attribute":
            known = ", ".join(result["attributes"]) or "none"
            return (f"No records for {name} / {result['attribute']}. "
                    f"Known attributes: {known}.")
        records = result["records"]
        if not _as_bool(history):
            lines = [f"{name} ({display}) — latest:"]
            for record in records:
                line = (f"- {record['attribute']}: {_value(record)} "
                        f"({record['date']})")
                if record.get("note"):
                    line += f" — {record['note']}"
                lines.append(line)
            return "\n".join(lines)
        label = attribute if attribute else "all attributes"
        lines = [f"{name} ({display}) — {label} history, newest first:"]
        for record in records:
            line = (f"- {record['date']} {record['attribute']}: "
                    f"{_value(record)}")
            change = record.get("change")
            if change is not None:
                line += f" (change {_change(change, record.get('unit'))})"
            if record.get("note"):
                line += f" — {record['note']}"
            lines.append(line)
        return "\n".join(lines)

    implementations = {
        "save_record": save_record,
        "get_records": get_records,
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


__all__ = ["bind_record_tools"]
