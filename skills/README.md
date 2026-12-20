# Skills

A skill is one small, self-contained job Franky can do with files a user
gives it. All skill data lives in this folder, so a skill can be reviewed,
copied or removed as one unit.

```
skills/
  <skill>/
    skill.json        # index entry: id, name, summary, tool, data file
    SKILL.md          # full instructions, read only when needed
    data/             # runtime data, one folder per user (gitignored)
      <user>/
        files/        # original uploaded files, kept unchanged
        <index>.jsonl # one line per recorded item
```

## How a skill is loaded

1. **Index in live context.** On every request Franky gets a short list of
   skills: id, name and the `summary` line from `skill.json`. The full
   `SKILL.md` is not sent.
2. **Read on demand.** When a task matches a skill, Franky calls
   `read_skill(skill_id)` to load that skill's full `SKILL.md`.
3. **Tools stay bound.** The skill's tool (for example `record_swim`) is
   offered when the skill is enabled. Its schema is the short tool hint; the
   detailed rules live in `SKILL.md`.

The index is `miniagent/skills/registry.py:index_block`. Only the summary
line goes into live context, so adding more skills adds one line each.

`@skills/<skill>/data/` is runtime data like `users/` and `groups/`: it is
gitignored, but `data/.gitkeep` keeps the folder. Records are saved per user,
so one user never sees another user's data.

## Adding a skill

1. Make `skills/<id>/skill.json` with at least `id`, `name`, `description`,
   `tool` and `data_file`. Add a short `summary` for the index and put the
   full instructions in `skills/<id>/SKILL.md`.
2. Add a tool implementation in `miniagent/skills/tools.py` and its schema in
   `config/tools.json`.
3. Add the tool name to `OPTIONAL_TOOLS` in `miniagent/agent/tools.py`.
   Register it in `miniagent/skills/tools.py` and list it in `SKILL.md`.
4. Add tests under `tests/miniagent/skills/`.

Turn skills off with `skills.enabled: false` in `config/server.json`, or turn
one skill off with its own block, for example `skills.swim.enabled: false`.

## `swim` — swim data recording

Accepts an uploaded `.tcx` file (Garmin Training Center XML, as written by
Mi Fitness and similar watches). The file itself is saved unchanged under
`data/<user>/files/`, so nothing in it is lost. A second, small index record
goes to `data/<user>/swims.jsonl`: activity sport, activity id / start time,
calories, every lap's time, distance, calories, heart rate, cadence, speed and
notes, plus the trackpoint count. This is a hybrid of "map the data" and
"save the file": the raw file keeps everything, the index makes the numbers
cheap to query.

The tools are `record_swim(source)`, which saves a session, and `get_swims()`, which reads the user's sessions or a newest-first trend of one field
(for example `get_swims(field="distance_meters")`). `source` is the
`attachment_id` shown in the header of an uploaded TCX attachment, or a
workspace path to a `.tcx` file. Recording the same activity id again does not
add a duplicate record.
