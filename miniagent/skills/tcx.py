"""Garmin Training Center XML (`.tcx`) parsing for the swim skill.

`parse_tcx` reads the standard TrainingCenterDatabase shape and returns plain
JSON data: every activity, its laps and the fields this app indexes. The
original file is stored beside the index record, so trackpoints and any
extension tags stay available in full even though the index keeps only their
count.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from typing import Any

TCX_ROOT = "TrainingCenterDatabase"


class TcxError(ValueError):
    """The bytes are not a usable TCX activity file."""


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _children(element: ET.Element, name: str) -> list[ET.Element]:
    return [child for child in element if _local(child.tag) == name]


def _child(element: ET.Element, name: str) -> ET.Element | None:
    for child in element:
        if _local(child.tag) == name:
            return child
    return None


def _text(element: ET.Element | None, name: str) -> str | None:
    if element is None:
        return None
    child = _child(element, name)
    if child is None or child.text is None:
        return None
    text = child.text.strip()
    return text or None


def _number(text: str | None) -> int | float | None:
    if text is None:
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    return int(value) if value.is_integer() else value


def _num_text(element: ET.Element | None, name: str) -> int | float | None:
    return _number(_text(element, name))


def _heart_rate(element: ET.Element | None, name: str) -> int | float | None:
    """`AverageHeartRateBpm/Value` and `MaximumHeartRateBpm/Value`."""
    holder = _child(element, name) if element is not None else None
    return _num_text(holder, "Value")


def _extra(element: ET.Element, known: set[str]) -> dict[str, str]:
    """Simple child text values not covered by a named field."""
    out: dict[str, str] = {}
    for child in element:
        name = _local(child.tag)
        if name in known or len(child):
            continue
        if child.text and child.text.strip():
            out[name] = child.text.strip()
    return out


def _trackpoints(track: ET.Element) -> list[dict[str, Any]]:
    points: list[dict[str, Any]] = []
    for point in _children(track, "Trackpoint"):
        item: dict[str, Any] = {}
        time = _text(point, "Time")
        if time is not None:
            item["time"] = time
        position = _child(point, "Position")
        if position is not None:
            lat = _num_text(position, "LatitudeDegrees")
            lon = _num_text(position, "LongitudeDegrees")
            if lat is not None or lon is not None:
                item["position"] = {"latitude_degrees": lat,
                                    "longitude_degrees": lon}
        for name, key in (("AltitudeMeters", "altitude_meters"),
                          ("DistanceMeters", "distance_meters"),
                          ("Cadence", "cadence")):
            value = _num_text(point, name)
            if value is not None:
                item[key] = value
        hr = _heart_rate(point, "HeartRateBpm")
        if hr is not None:
            item["heart_rate_bpm"] = hr
        sensor = _text(point, "SensorState")
        if sensor is not None:
            item["sensor_state"] = sensor
        extensions = _child(point, "Extensions")
        if extensions is not None:
            ext: dict[str, Any] = {}
            for node in extensions.iter():
                name = _local(node.tag)
                if name == "Extensions" or len(node) or node.text is None:
                    continue
                text = node.text.strip()
                if not text:
                    continue
                number = _number(text)
                ext[name] = number if number is not None else text
            if ext:
                item["extensions"] = ext
        if item:
            points.append(item)
    return points


def _lap(lap: ET.Element) -> dict[str, Any]:
    known = {"TotalTimeSeconds", "DistanceMeters", "MaximumSpeed", "Calories",
             "Intensity", "Cadence", "TriggerMethod", "AverageHeartRateBpm",
             "MaximumHeartRateBpm", "Notes", "Track"}
    tracks = _children(lap, "Track")
    points = [point for track in tracks for point in _trackpoints(track)]
    result: dict[str, Any] = {}
    start = lap.attrib.get("StartTime")
    if start:
        result["start_time"] = start.strip()
    for name, key in (("TotalTimeSeconds", "total_time_seconds"),
                      ("DistanceMeters", "distance_meters"),
                      ("MaximumSpeed", "maximum_speed"),
                      ("Calories", "calories")):
        value = _num_text(lap, name)
        if value is not None:
            result[key] = value
    for name, key in (("Intensity", "intensity"), ("Cadence", "cadence"),
                      ("TriggerMethod", "trigger_method"),
                      ("Notes", "notes")):
        value = _text(lap, name)
        if value is not None:
            result[key] = value
    avg_hr = _heart_rate(lap, "AverageHeartRateBpm")
    if avg_hr is not None:
        result["average_heart_rate_bpm"] = avg_hr
    max_hr = _heart_rate(lap, "MaximumHeartRateBpm")
    if max_hr is not None:
        result["maximum_heart_rate_bpm"] = max_hr
    if points:
        result["trackpoint_count"] = len(points)
        result["trackpoints"] = points
    extra = _extra(lap, known)
    if extra:
        result["extra"] = extra
    return result


def _activity(activity: ET.Element) -> dict[str, Any]:
    known = {"Id", "Lap", "Notes", "Training", "Creator", "Calories",
             "Sport"}
    result: dict[str, Any] = {}
    sport = activity.attrib.get("Sport")
    if sport:
        result["sport"] = sport.strip()
    activity_id = _text(activity, "Id")
    if activity_id is not None:
        result["id"] = activity_id
    calories = _num_text(activity, "Calories")
    if calories is not None:
        result["calories"] = calories
    notes = _text(activity, "Notes")
    if notes is not None:
        result["notes"] = notes
    laps = [_lap(lap) for lap in _children(activity, "Lap")]
    if laps:
        result["laps"] = laps
        result["lap_count"] = len(laps)
        total = sum(lap.get("trackpoint_count", 0) for lap in laps)
        if total:
            result["trackpoint_count"] = total
    creator = _child(activity, "Creator")
    if creator is not None:
        creator_name = _text(creator, "Name")
        if creator_name is not None:
            result["creator"] = {"name": creator_name,
                                 "version": _text(creator, "Version")}
    extra = _extra(activity, known)
    if extra:
        result["extra"] = extra
    return result


def parse_tcx(data: bytes | str) -> dict[str, Any]:
    """Parse one TCX document into a JSON-safe dict of every activity.

    Raises `TcxError` when the input is not XML or has no TCX root.
    """
    raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
    if not raw.strip():
        raise TcxError("TCX file is empty")
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise TcxError(f"not valid XML: {exc}") from None
    if _local(root.tag) != TCX_ROOT:
        raise TcxError(
            f"not a TCX file: root element is {_local(root.tag)!r}, "
            f"expected {TCX_ROOT!r}")
    activities: list[dict[str, Any]] = []
    for container in _children(root, "Activities"):
        activities.extend(_activity(item)
                          for item in _children(container, "Activity"))
    if not activities:
        raise TcxError("TCX file has no Activity entries")
    result: dict[str, Any] = {"activities": activities}
    creator = root.attrib.get("creator")
    if creator:
        result["creator"] = creator.strip()
    return result


YARDS_PER_METER = 0.9144


def lap_distance_laps(laps: list[dict[str, Any]], *,
                      distance_unit: str = "meters") -> list[dict[str, Any]]:
    """Reinterpret TCX lap distances for the swim-record path only.

    The user's watch exports YARDS in the `<DistanceMeters>` tag. When
    `distance_unit` is "yards", each lap carrying `distance_meters` gets the
    raw value as `distance_yards` (the primary number) plus a derived
    `distance_meters = round(yards * 0.9144)`. Any other unit leaves laps
    unchanged. Returns new lap dicts; the input is not mutated.
    """
    if distance_unit != "yards":
        return laps
    result: list[dict[str, Any]] = []
    for lap in laps:
        item = dict(lap)
        yards = item.pop("distance_meters", None)
        if yards is not None:
            item["distance_yards"] = yards
            item["distance_meters"] = round(yards * YARDS_PER_METER)
        result.append(item)
    return result


__all__ = ["TCX_ROOT", "TcxError", "YARDS_PER_METER", "lap_distance_laps",
           "parse_tcx"]
