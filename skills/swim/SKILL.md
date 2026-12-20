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
  field. Common fields: `distance_meters`, `distance_yards`,
  `total_time_seconds`, `calories`, `average_heart_rate_bpm`,
  `maximum_speed`, `cadence`. The `distance` alias works for
  `distance_meters` (and `yards` for `distance_yards`).
- `limit` (1-50, default 10) caps how many sessions come back.

Lap fields that add up (`distance_meters`, `distance_yards`,
`total_time_seconds`, `calories`) are summed across laps for the session
trend; other lap fields show their values per lap.

## Distance units

The user's watch does not measure distance in meters: the user enters each
lap's distance in YARDS, and the watch exports those numbers in TCX with
meters labels. So the raw TCX `DistanceMeters` lap value is actually yards.

The server setting `skills.swim.distance_unit` controls how recording
interprets it:

- `"meters"` (default): the raw value is stored as `distance_meters` only.
- `"yards"`: each lap distance is stored as `distance_yards` (the raw value,
  the primary number) and `distance_meters` is derived as
  `round(distance_yards * 0.9144)`.

Trackpoint distances are untouched either way. The record report and session
views show both units when both are present, e.g. "500 yd / 457 m".

## What is recorded

Everything in the file:
- activity: `sport`, `id` (start time), `calories`, `notes`, creator
- every lap: `start_time`, `total_time_seconds`, `distance_meters` (and
  `distance_yards` when `distance_unit` is `"yards"`), `calories`,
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
