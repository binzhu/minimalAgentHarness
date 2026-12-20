# Swim data recording

Record one swim session from a `.tcx` file (Garmin Training Center XML, as
written by Mi Fitness and similar watches).

## When to use it

Use this skill when the user uploads a `.tcx` file, or asks to record a swim
session from one.

## How

1. The uploaded `.tcx` appears in the chat as a TCX attachment. Its text starts
   with a header that shows the `attachment_id`.
2. Call `record_swim` with:
   - `source`: the `attachment_id` from that header, or
   - a workspace path to a `.tcx` file when the user points at one.
3. The tool saves the original file unchanged under
   `skills/swim/data/<user>/files/` and appends one JSON line per session to
   `skills/swim/data/<user>/swims.jsonl`.
4. Report the recorded values back to the user in plain words.

Recording the same activity id again does not add a duplicate.

## Reading swim data

When the user asks about their swim data, trends or totals, call `get_swims`:

- `get_swims()` returns the newest sessions with calories and every lap value.
- `get_swims(field="distance_meters")` returns a newest-first trend of one
  field. Common fields: `distance_meters`, `total_time_seconds`, `calories`,
  `average_heart_rate_bpm`, `maximum_speed`, `cadence`.
- `limit` (1-50, default 10) caps how many sessions come back.

Lap fields that add up (`distance_meters`, `total_time_seconds`, `calories`)
are summed across laps for the session trend; other lap fields show their
values per lap.

## What is recorded

Everything in the file:
- activity: `sport`, `id` (start time), `calories`, `notes`, creator
- every lap: `start_time`, `total_time_seconds`, `distance_meters`, `calories`,
  `maximum_speed`, `intensity`, `cadence`, `trigger_method`,
  `average_heart_rate_bpm`, `maximum_heart_rate_bpm`, `notes`, trackpoint count
- any other simple activity or lap field (kept under `extra`)
- trackpoints: time, position, altitude, distance, heart rate, cadence,
  sensor state and extension values (speed, watts, run cadence) — the index
  keeps the count; the saved original file keeps the full track.

The raw file keeps every byte. The index file makes the numbers cheap to read
without loading the whole XML.

## Data files

- `skills/swim/data/<user>/swims.jsonl` — one JSON record per session.
- `skills/swim/data/<user>/files/<hash>.tcx` — the original upload.
