"""Bind skill tools to a chat's Toolbox.

Today there is one skill tool, `record_swim`. It takes an uploaded `.tcx`
attachment id (or a workspace path), parses the file, saves the original and
appends the index record under `skills/swim/data/<user>/`.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Callable

from ..agent.tools import Tool, Toolbox, ToolError
from ..config import (
    DEFAULT_TOOLS_PATH,
    ConfigError,
    SkillsSettings,
    load_tool_schemas,
)
from .registry import SKILLS_DIR, SkillError, index_block, list_skills
from .store import SkillStore
from .tcx import TcxError, lap_distance_laps, parse_tcx

# The attachment store uses 16 hexadecimal characters as an id.
_ATTACHMENT_ID = re.compile(r"^[0-9a-f]{16}$")

# Lap fields that add up across laps to one session total.
_SUM_FIELDS = frozenset({"total_time_seconds", "distance_meters",
                          "distance_yards", "calories", "trackpoint_count"})

# Field names `get_swims(field=...)` accepts, with their aliases: the first
# entry of each tuple is the lap key, the rest are accepted spellings.
_FIELD_ALIASES: tuple[tuple[str, ...], ...] = (
    ("distance_yards", "distance_yards", "yards", "yd"),
    ("distance_meters", "distance_meters", "distance", "m"),
)


def _field_alias(key: str) -> str:
    for group in _FIELD_ALIASES:
        if key.lower() in group:
            return group[0]
    return key


def _number(value: Any) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _session_field(record: dict[str, Any], field: str) -> Any:
    """One field for one session: activity value, summed lap value or list."""
    activities = record.get("activities") or []
    if not activities:
        return None
    activity = activities[0]
    if field in activity:
        return activity[field]
    wanted: list[Any] = []
    for lap in activity.get("laps") or []:
        if field in lap:
            wanted.append(lap[field])
    if not wanted:
        return None
    if field in _SUM_FIELDS and all(
            isinstance(value, (int, float)) and not isinstance(value, bool)
            for value in wanted):
        return sum(wanted)
    return wanted[0] if len(wanted) == 1 else wanted


def _sessions_text(records: list[dict[str, Any]], user_id: str,
                   limit: int) -> str:
    shown = list(reversed(records))[:limit]
    lines = [f"Swim records for {user_id}: {len(records)} session(s), "
             f"newest {len(shown)} shown."]
    for record in shown:
        activity = (record.get("activities") or [{}])[0]
        when = record.get("activity_id") or "?"
        head = f"- {when}"
        if record.get("sport"):
            head += f" — {record['sport']}"
        lines.append(head)
        if "calories" in activity:
            lines.append(f"  calories: {_number(activity['calories'])}")
        for index, lap in enumerate(activity.get("laps") or [], start=1):
            parts = []
            for key, label in (("total_time_seconds", "time"),
                               ("distance_meters", "distance"),
                               ("calories", "calories"),
                               ("average_heart_rate_bpm", "avg hr"),
                               ("maximum_speed", "max speed")):
                if key in lap:
                    parts.append(f"{label} {_number(lap[key])}")
            if parts:
                lines.append(f"  lap {index}: {', '.join(parts)}")
        if record.get("raw_file"):
            lines.append(f"  file: {record['raw_file']}")
    return "\n".join(lines)


def _field_text(records: list[dict[str, Any]], field: str,
                user_id: str, limit: int) -> str:
    rows: list[tuple[str, Any]] = []
    for record in records:
        value = _session_field(record, field)
        if value is not None:
            rows.append((str(record.get("activity_id") or "?"), value))
    if not rows:
        known = sorted({key for record in records
                        for activity in record.get("activities") or []
                        for lap in activity.get("laps") or []
                        for key in lap})
        return (f"No swim records have field {field!r} for {user_id}. "
                f"Lap fields seen: {', '.join(known) or 'none'}.")
    lines = [f"Swim trend for {user_id}, field {field}, newest first "
             f"({min(len(rows), limit)} of {len(rows)}):"]
    for when, value in rows[::-1][:limit]:
        if isinstance(value, list):
            shown = ", ".join(_number(item) for item in value)
        else:
            shown = _number(value)
        lines.append(f"- {when}: {shown}")
    return "\n".join(lines)


def _summary(result: dict[str, Any], store: SkillStore) -> str:
    record = result["record"]
    status = result["status"]
    path = result["path"]
    if status == "exists":
        return (f"Already recorded: activity {record.get('activity_id') or '?'} "
                f"is in {path}.")
    lines = [f"Recorded swim data for {record.get('user')}."]
    if record.get("sport"):
        lines.append(f"Sport: {record['sport']}")
    if record.get("activity_id"):
        lines.append(f"Activity id: {record['activity_id']}")
    for activity in record.get("activities") or []:
        if "calories" in activity:
            lines.append(f"Calories: {_number(activity['calories'])}")
        laps = activity.get("laps") or []
        for index, lap in enumerate(laps, start=1):
            parts = []
            if "total_time_seconds" in lap:
                parts.append(f"{_number(lap['total_time_seconds'])} s")
            if "distance_yards" in lap and "distance_meters" in lap:
                parts.append(f"{_number(lap['distance_yards'])} yd / "
                             f"{_number(lap['distance_meters'])} m")
            elif "distance_meters" in lap:
                parts.append(f"{_number(lap['distance_meters'])} m")
            if "calories" in lap:
                parts.append(f"{_number(lap['calories'])} cal")
            if "average_heart_rate_bpm" in lap:
                parts.append(f"avg hr {_number(lap['average_heart_rate_bpm'])} bpm")
            suffix = f" — {', '.join(parts)}" if parts else ""
            lines.append(f"Lap {index}:{suffix}")
        if activity.get("trackpoint_count"):
            lines.append(f"Trackpoints: {activity['trackpoint_count']}")
    lines.append(f"Saved original: {record['raw_file']}")
    lines.append(f"Index: {path}")
    return "\n".join(lines)


def bind_skill_tools(
    toolbox: Toolbox,
    *,
    user_id: str,
    settings: SkillsSettings,
    skills_root: Path | str = SKILLS_DIR,
    resolve_attachment: Callable[[str], tuple[Path, str] | None] | None = None,
    workspace: Path | str | None = None,
    allowed: frozenset[str] | None = None,
    schemas_path: str | Path | None = None,
) -> None:
    """Register (or replace) the skill tools the config allows."""
    if not settings.enabled:
        return
    path = Path(schemas_path) if schemas_path is not None else DEFAULT_TOOLS_PATH
    specs = {spec["name"]: spec for spec in load_tool_schemas(path)}
    store = SkillStore(skills_root)
    name = "record_swim"
    swim_on = bool(settings.swim)

    def register(tool_name: str, fn: Any) -> None:
        if allowed is not None and tool_name not in allowed:
            return
        spec = specs.get(tool_name)
        if spec is None:
            raise ConfigError(f"tool {tool_name!r} is missing from {path}")
        tool = Tool(
            name=tool_name,
            description=spec["description"],
            parameters=spec["parameters"],
            fn=fn,
        )
        if toolbox.get(tool_name) is None:
            toolbox.register(tool)
        else:
            toolbox.replace(tool)

    def read_skill(skill_id: str) -> str:
        try:
            skill = store.skill(skill_id)
        except SkillError as exc:
            raise ToolError(str(exc)) from None
        if skill.id == "swim" and not swim_on:
            raise ToolError("skill 'swim' is turned off on this server")
        return skill.read_content()

    register("read_skill", read_skill)
    def _resolve(source: str) -> tuple[Path, str]:
        text = str(source or "").strip()
        if not text:
            raise ToolError("source must be an attachment id or a .tcx path")
        if _ATTACHMENT_ID.match(text) and resolve_attachment is not None:
            found = resolve_attachment(text)
            if found is None:
                raise ToolError(f"no uploaded attachment with id {text!r}")
            return found[0], found[0].name
        if workspace is None:
            raise ToolError("no workspace to resolve a file path")
        root = Path(workspace).resolve()
        target = Path(text)
        if not target.is_absolute():
            target = root / target
        target = target.resolve()
        if target != root and root not in target.parents:
            raise ToolError(f"path is outside the workspace: {source!r}")
        if not target.is_file():
            raise ToolError(f"no such file: {source!r}")
        return target, target.name

    def record_swim(source: str) -> str:
        try:
            target, name_hint = _resolve(source)
            raw = target.read_bytes()
            parsed = parse_tcx(raw)
            if settings.swim_distance_unit == "yards":
                for activity in parsed.get("activities") or []:
                    if activity.get("laps"):
                        activity["laps"] = lap_distance_laps(
                            activity["laps"], distance_unit="yards")
            result = store.save("swim", user_id, raw, parsed,
                                source_name=name_hint)
        except (TcxError, SkillError, OSError) as exc:
            raise ToolError(str(exc)) from None
        return _summary(result, store)

    def get_swims(limit: int = 10, field: str | None = None) -> str:
        try:
            wanted = max(1, min(int(limit), 50))
        except (TypeError, ValueError):
            raise ToolError("limit must be an integer") from None
        try:
            records = store.records("swim", user_id)
        except SkillError as exc:
            raise ToolError(str(exc)) from None
        if not records:
            return (f"No swim records yet for {user_id}. Upload a .tcx "
                    "file and call record_swim first.")
        key = str(field or "").strip()
        if key:
            return _field_text(records, _field_alias(key), user_id, wanted)
        return _sessions_text(records, user_id, wanted)

    if swim_on:
        register(name, record_swim)
        register("get_swims", get_swims)


def skill_catalog(settings: SkillsSettings,
                  skills_root: Path | str = SKILLS_DIR) -> str | None:
    """The small skill index for live context, honouring the on/off switches.

    Only id, name and a one-line summary are injected. Full instructions are
    read by the model through `read_skill` when it needs them.
    """
    if not settings.enabled:
        return None
    skills = list_skills(skills_root)
    if not settings.swim:
        skills = [skill for skill in skills if skill.id != "swim"]
    return index_block(skills)


__all__ = ["bind_skill_tools", "skill_catalog"]
