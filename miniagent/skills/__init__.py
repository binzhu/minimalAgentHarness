"""Skills: small, self-contained jobs with their data in `skills/`.

A skill is one folder in the project root:

    skills/<id>/skill.json     what the skill is, its tool and data file
    skills/<id>/data/<user>/   the records and original files it owns

`registry` loads skill definitions, `tcx` parses Garmin TCX files, `store`
writes saved files and index records, and `tools` binds the agent tools.
"""

from .registry import (SKILLS_DIR, Skill, SkillError, index_block, list_skills,
                       load_skill)
from .store import SkillStore
from .tcx import lap_distance_laps, parse_tcx
from .tools import bind_skill_tools, skill_catalog

__all__ = [
    "SKILLS_DIR",
    "Skill",
    "SkillError",
    "SkillStore",
    "bind_skill_tools",
    "index_block",
    "lap_distance_laps",
    "list_skills",
    "load_skill",
    "parse_tcx",
    "skill_catalog",
]
