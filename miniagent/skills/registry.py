"""Skill definitions: one `skills/<id>/skill.json` per skill.

The folder is data, not code. Loading it checks the shape and returns a
`Skill`; a missing or broken definition is an error, never a silent skip.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from ..config import PROJECT_ROOT

SKILLS_DIR = PROJECT_ROOT / "skills"
SKILL_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
REQUIRED = ("id", "name", "description", "tool", "data_file")


class SkillError(ValueError):
    """A skill definition is missing, unreadable or malformed."""


@dataclass(frozen=True)
class Skill:
    id: str
    name: str
    description: str
    tool: str
    data_file: str
    directory: Path
    formats: tuple[str, ...] = ()
    fields: tuple[str, ...] = ()
    summary: str = ""

    def read_content(self) -> str:
        """The full skill instructions, read only when the model asks."""
        content = self.directory / "SKILL.md"
        if content.is_file():
            try:
                return content.read_text(encoding="utf-8")
            except OSError as exc:
                raise SkillError(f"cannot read {content}: {exc}") from None
        lines = [f"# {self.name}", "", self.description, "",
                 f"Tool: {self.tool}"]
        if self.formats:
            lines.append(f"Formats: {', '.join(self.formats)}")
        if self.fields:
            lines.extend(["", "Fields recorded:"] +
                         [f"- {field}" for field in self.fields])
        lines.append(f"Data: {self.index_path('<user>')}")
        return "\n".join(lines) + "\n"

    def data_dir(self, user_id: str) -> Path:
        """This skill's data folder for one user, `skills/<id>/data/<user>/`."""
        return self.directory / "data" / user_id

    def index_path(self, user_id: str) -> Path:
        return self.data_dir(user_id) / self.data_file

    def files_dir(self, user_id: str) -> Path:
        return self.data_dir(user_id) / "files"


def load_skill(skill_id: str, root: Path | str = SKILLS_DIR) -> Skill:
    """Read one `skills/<id>/skill.json`, or raise `SkillError`."""
    key = str(skill_id or "").strip()
    if not SKILL_ID.match(key):
        raise SkillError(f"invalid skill id: {skill_id!r}")
    directory = Path(root) / key
    path = directory / "skill.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise SkillError(f"no such skill: {key}") from None
    except (OSError, ValueError) as exc:
        raise SkillError(f"cannot read {path}: {exc}") from None
    if not isinstance(raw, dict):
        raise SkillError(f"{path} must be a JSON object")
    missing = [name for name in REQUIRED
               if not isinstance(raw.get(name), str) or not raw[name].strip()]
    if missing:
        raise SkillError(f"{path} is missing {', '.join(missing)}")
    if raw["id"].strip() != key:
        raise SkillError(f"{path}: id {raw['id']!r} does not match folder {key!r}")
    data_file = raw["data_file"].strip()
    if "/" in data_file or "\\" in data_file or data_file in (".", ".."):
        raise SkillError(f"{path}: data_file must be a plain file name")

    def strings(name: str) -> tuple[str, ...]:
        value = raw.get(name) or []
        if not isinstance(value, list):
            raise SkillError(f"{path}: {name} must be a list")
        return tuple(str(item).strip() for item in value if str(item).strip())

    return Skill(
        id=key,
        name=raw["name"].strip(),
        description=raw["description"].strip(),
        tool=raw["tool"].strip(),
        data_file=data_file,
        directory=directory,
        formats=strings("formats"),
        fields=strings("fields"),
        summary=(str(raw.get("summary") or raw["description"]).strip()),
    )


def list_skills(root: Path | str = SKILLS_DIR) -> tuple[Skill, ...]:
    """Every skill folder that has a `skill.json`, sorted by id."""
    base = Path(root)
    if not base.is_dir():
        return ()
    found: list[Skill] = []
    for child in sorted(base.iterdir()):
        if child.is_dir() and (child / "skill.json").is_file():
            found.append(load_skill(child.name, base))
    return tuple(found)


def index_block(skills: tuple[Skill, ...] | list[Skill]) -> str | None:
    """Small skill index for the live context: id, name and one-line summary.

    The full instructions stay on disk until the model calls `read_skill`.
    """
    if not skills:
        return None
    lines = ["[skills — available skills; call read_skill(id) for full "
             "instructions before using one]"]
    for skill in skills:
        summary = skill.summary or skill.description
        if len(summary) > 240:
            summary = summary[:239].rstrip() + "…"
        lines.append(f"- {skill.id}: {skill.name} — {summary}")
    return "\n".join(lines)


__all__ = ["SKILLS_DIR", "SKILL_ID", "Skill", "SkillError", "index_block",
           "list_skills", "load_skill"]
