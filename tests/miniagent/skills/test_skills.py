"""Skills: TCX parsing, upload format, storage index and tool binding.

Run with:

    python3 -m unittest tests.miniagent.skills.test_skills -v
"""

from __future__ import annotations

import base64
import json
import tempfile
import unittest
from pathlib import Path

from miniagent.agent.tools import Toolbox
from miniagent.attachments import UploadStore, capabilities
from miniagent.config import SkillsSettings, load_server_config
from miniagent.config import ConfigError
from miniagent.skills import (SkillStore, bind_skill_tools, index_block,
                              lap_distance_laps, parse_tcx, skill_catalog)
from miniagent.skills.registry import load_skill

SAMPLE = (
    "<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>"
    '<TrainingCenterDatabase creator="Mi Fitness" version="1.0" '
    'xmlns="http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2" '
    'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
    '<Activities><Activity Sport="Lactate threshold test">'
    '<Id>2025-12-30T21:24:03.000Z</Id><Calories>189</Calories>'
    '<Lap><TotalTimeSeconds>766</TotalTimeSeconds>'
    '<DistanceMeters>500</DistanceMeters><Calories>175</Calories></Lap>'
    '</Activity></Activities></TrainingCenterDatabase>'
)


def _data_url(text: str, mime: str = "application/vnd.garmin.tcx+xml") -> str:
    encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
    return f"data:{mime};base64,{encoded}"


class SwimSkillTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.root = self.tmp / "skills"
        skill_dir = self.root / "swim"
        skill_dir.mkdir(parents=True)
        (skill_dir / "skill.json").write_text(
            Path("skills/swim/skill.json").read_text(encoding="utf-8"),
            encoding="utf-8")
        (skill_dir / "SKILL.md").write_text(
            Path("skills/swim/SKILL.md").read_text(encoding="utf-8"),
            encoding="utf-8")

    def test_parse_sample_records_every_field(self) -> None:
        parsed = parse_tcx(SAMPLE.encode("utf-8"))
        activity = parsed["activities"][0]
        self.assertEqual(parsed["creator"], "Mi Fitness")
        self.assertEqual(activity["sport"], "Lactate threshold test")
        self.assertEqual(activity["id"], "2025-12-30T21:24:03.000Z")
        self.assertEqual(activity["calories"], 189)
        lap = activity["laps"][0]
        self.assertEqual(lap["total_time_seconds"], 766)
        self.assertEqual(lap["distance_meters"], 500)
        self.assertEqual(lap["calories"], 175)

    def test_tcx_upload_format_is_registered(self) -> None:
        store = UploadStore(self.tmp / "uploads")
        result = store.save_data_url(_data_url(SAMPLE), "swim.tcx")
        self.assertEqual(result["kind"], "document")
        self.assertEqual(result["ext"], "tcx")
        self.assertEqual(result["summary"], "TCX activity")
        self.assertEqual(store.name(result["id"]), "swim.tcx")
        caps = capabilities()
        kinds = [doc["kind"] for doc in caps["documents"]]
        self.assertIn("tcx", kinds)

    def test_store_saves_raw_file_and_index_without_duplicates(self) -> None:
        store = SkillStore(self.root)
        parsed = parse_tcx(SAMPLE)
        raw = SAMPLE.encode("utf-8")
        first = store.save("swim", "alice", raw, parsed, "swim.tcx")
        self.assertEqual(first["status"], "saved")
        self.assertTrue((self.root / "swim" / "data" / "alice" /
                         first["record"]["raw_file"]).is_file())
        again = store.save("swim", "alice", raw, parsed, "swim.tcx")
        self.assertEqual(again["status"], "exists")
        records = store.records("swim", "alice")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["sport"], "Lactate threshold test")
        self.assertEqual(
            records[0]["activities"][0]["laps"][0]["distance_meters"], 500)

    def test_record_swim_tool_uses_attachment_id(self) -> None:
        uploads = UploadStore(self.tmp / "uploads")
        saved = uploads.save_data_url(_data_url(SAMPLE), "swim.tcx")
        box = Toolbox(self.tmp)
        bind_skill_tools(
            box, user_id="alice", settings=SkillsSettings(),
            skills_root=self.root,
            resolve_attachment=uploads.file, workspace=self.tmp,
            schemas_path="config/tools.json",
        )
        out = box.call("record_swim", json.dumps({"source": saved["id"]}))
        self.assertIn("Recorded swim data for alice.", out)
        self.assertIn("Sport: Lactate threshold test", out)
        self.assertIn("Calories: 189", out)
        self.assertIn("766 s", out)
        self.assertIn("500 m", out)
        again = box.call("record_swim", json.dumps({"source": saved["id"]}))
        self.assertIn("Already recorded", again)

    def test_get_swims_reads_sessions_and_field_trend(self) -> None:
        uploads = UploadStore(self.tmp / "uploads")
        saved = uploads.save_data_url(_data_url(SAMPLE), "swim.tcx")
        box = Toolbox(self.tmp)
        bind_skill_tools(
            box, user_id="alice", settings=SkillsSettings(),
            skills_root=self.root,
            resolve_attachment=uploads.file, workspace=self.tmp,
            schemas_path="config/tools.json",
        )
        empty = box.call("get_swims", "{}")
        self.assertIn("No swim records yet for alice", empty)
        box.call("record_swim", json.dumps({"source": saved["id"]}))
        sessions = box.call("get_swims", "{}")
        self.assertIn("1 session(s)", sessions)
        self.assertIn("Lactate threshold test", sessions)
        self.assertIn("lap 1: time 766, distance 500, calories 175", sessions)
        trend = box.call("get_swims", json.dumps({"field": "distance_meters"}))
        self.assertIn("Swim trend for alice, field distance_meters", trend)
        self.assertIn("- 2025-12-30T21:24:03.000Z: 500", trend)
        missing = box.call("get_swims", json.dumps({"field": "nope"}))
        self.assertIn("No swim records have field 'nope'", missing)
        self.assertIn("distance_meters", missing)

    def test_yards_distance_unit_derives_meters_at_record_time(self) -> None:
        # The generic parser keeps the raw meters-labelled value.
        laps = parse_tcx(SAMPLE)["activities"][0]["laps"]
        self.assertEqual(laps[0]["distance_meters"], 500)
        self.assertNotIn("distance_yards", laps[0])
        # Under "yards" the raw value is the primary number; meters derive.
        yards = lap_distance_laps(laps, distance_unit="yards")
        self.assertEqual(yards[0]["distance_yards"], 500)
        self.assertEqual(yards[0]["distance_meters"], 457)
        # "meters" (default) leaves the lap untouched.
        meters = lap_distance_laps(laps, distance_unit="meters")
        self.assertEqual(meters[0]["distance_meters"], 500)
        self.assertNotIn("distance_yards", meters[0])

    def test_record_swim_yards_setting_indexes_both_units(self) -> None:
        uploads = UploadStore(self.tmp / "uploads")
        saved = uploads.save_data_url(_data_url(SAMPLE), "swim.tcx")
        box = Toolbox(self.tmp)
        bind_skill_tools(
            box, user_id="alice",
            settings=SkillsSettings(swim_distance_unit="yards"),
            skills_root=self.root,
            resolve_attachment=uploads.file, workspace=self.tmp,
            schemas_path="config/tools.json",
        )
        out = box.call("record_swim", json.dumps({"source": saved["id"]}))
        self.assertIn("500 yd / 457 m", out)
        records = SkillStore(self.root).records("swim", "alice")
        lap = records[0]["activities"][0]["laps"][0]
        self.assertEqual(lap["distance_yards"], 500)
        self.assertEqual(lap["distance_meters"], 457)
        trend = box.call("get_swims", json.dumps({"field": "distance_yards"}))
        self.assertIn("field distance_yards", trend)
        self.assertIn("- 2025-12-30T21:24:03.000Z: 500", trend)

    def test_record_swim_default_meters_setting_unchanged(self) -> None:
        uploads = UploadStore(self.tmp / "uploads")
        saved = uploads.save_data_url(_data_url(SAMPLE), "swim.tcx")
        box = Toolbox(self.tmp)
        bind_skill_tools(
            box, user_id="alice", settings=SkillsSettings(),
            skills_root=self.root,
            resolve_attachment=uploads.file, workspace=self.tmp,
            schemas_path="config/tools.json",
        )
        out = box.call("record_swim", json.dumps({"source": saved["id"]}))
        self.assertIn("500 m", out)
        self.assertNotIn("yd", out)
        records = SkillStore(self.root).records("swim", "alice")
        lap = records[0]["activities"][0]["laps"][0]
        self.assertEqual(lap["distance_meters"], 500)
        self.assertNotIn("distance_yards", lap)

    def test_distance_unit_config_setting(self) -> None:
        cfg = self.tmp / "server.json"
        cfg.write_text(json.dumps({"skills": {"swim": {"distance_unit":
                                                        "yards"}}}),
                       encoding="utf-8")
        loaded = load_server_config(cfg)
        self.assertEqual(loaded.skills.swim_distance_unit, "yards")
        self.assertTrue(loaded.skills.swim)
        cfg.write_text("{}", encoding="utf-8")
        self.assertEqual(load_server_config(cfg).skills.swim_distance_unit,
                         "meters")
        cfg.write_text(json.dumps({"skills": {"swim": {"distance_unit":
                                                        "furlongs"}}}),
                       encoding="utf-8")
        with self.assertRaises(ConfigError):
            load_server_config(cfg)

    def test_swim_skill_can_be_turned_off(self) -> None:
        box = Toolbox(self.tmp)
        bind_skill_tools(
            box, user_id="alice", settings=SkillsSettings(swim=False),
            skills_root=self.root, schemas_path="config/tools.json",
        )
        self.assertIsNone(box.get("record_swim"))

    def test_index_is_short_and_full_content_is_on_demand(self) -> None:
        skill = load_skill("swim", self.root)
        block = index_block((skill,))
        self.assertIn("- swim: Swim data recording —", block)
        self.assertIn("read_skill", block)
        self.assertNotIn("## How", block)
        box = Toolbox(self.tmp)
        bind_skill_tools(
            box, user_id="alice", settings=SkillsSettings(),
            skills_root=self.root, schemas_path="config/tools.json",
        )
        out = box.call("read_skill", json.dumps({"skill_id": "swim"}))
        self.assertIn("# Swim data recording", out)
        self.assertIn("## How", out)
        self.assertIn("swims.jsonl", out)
        missing = box.call("read_skill", json.dumps({"skill_id": "nope"}))
        self.assertTrue(missing.startswith("ERROR:"), missing)

    def test_catalog_respects_swim_switch(self) -> None:
        self.assertIn("- swim:", skill_catalog(SkillsSettings(), self.root))
        self.assertIsNone(skill_catalog(SkillsSettings(swim=False), self.root))
        self.assertIsNone(skill_catalog(SkillsSettings(enabled=False),
                                        self.root))

    def test_registry_and_config(self) -> None:
        skill = load_skill("swim", self.root)
        self.assertEqual(skill.tool, "record_swim")
        self.assertEqual(skill.data_file, "swims.jsonl")
        cfg = self.tmp / "server.json"
        cfg.write_text(json.dumps({"skills": {"enabled": True,
                                              "swim": {"enabled": False}}}),
                       encoding="utf-8")
        loaded = load_server_config(cfg)
        self.assertTrue(loaded.skills.enabled)
        self.assertFalse(loaded.skills.swim)


if __name__ == "__main__":
    unittest.main()
