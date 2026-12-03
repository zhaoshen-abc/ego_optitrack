import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import config, handeye


class HandeyeTests(unittest.TestCase):
    def test_explicit_candidate_id_import_never_activates_or_overwrites(self):
        raw = {"id": "he_triangle_image_20261203", "T_head_cam0": handeye._IDENT,
               "offset_ms": 26.00895353419544, "activated": False}
        with tempfile.TemporaryDirectory() as directory, patch.object(config, "DATA_DIR", directory), \
                patch.object(config, "save_settings") as save, patch.object(handeye, "active_id") as active:
            text = json.dumps(raw)
            record = handeye.import_item("candidate", text, item_id=raw["id"])
            self.assertEqual(record["id"], raw["id"])
            self.assertFalse(record["activated"])
            self.assertEqual(handeye.import_item("candidate", text, item_id=raw["id"]), record)
            raw["offset_ms"] += 1
            with self.assertRaisesRegex(ValueError, "refusing overwrite"):
                handeye.import_item("candidate", json.dumps(raw), item_id=raw["id"])
            self.assertEqual(handeye.get(raw["id"]), record)
            save.assert_not_called(); active.assert_not_called()

    def test_full_precision_and_metadata(self):
        raw = json.loads(handeye._DEFAULT_PATH.read_text())
        parsed = handeye._parse(json.dumps(raw))
        self.assertEqual(parsed["T_head_cam0"], raw["T_head_cam0"])
        self.assertEqual(parsed["heldout_after"], raw["heldout_after"])
        with tempfile.TemporaryDirectory() as directory, patch.object(config, "DATA_DIR", directory):
            imported = handeye.import_item("test", json.dumps(raw))
            self.assertEqual(imported["T_head_cam0"], raw["T_head_cam0"])
            self.assertEqual(imported["remaining_limitations"], raw["remaining_limitations"])

    def test_once_only_default_rollout_preserves_operator_choice(self):
        settings = {"handeye_active": "he_previous", "head_rigid": 7}
        def save(patch):
            settings.update(patch)
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(config, "DATA_DIR", directory), \
                patch.object(config, "load_settings", side_effect=lambda: dict(settings)), \
                patch.object(config, "save_settings", side_effect=save):
            sync_path = Path(directory)/"time_sync.json"
            sync_path.write_text('{"timestamp_offset_ms": -37.5}')
            original_sync = sync_path.read_bytes()
            selected = handeye.active_id()
            self.assertEqual(selected, "he_triangle_image_20261203")
            self.assertEqual(settings["head_rigid"], 0)
            self.assertEqual(settings["handeye_previous_active"], "he_previous")
            active = handeye.active()
            self.assertTrue(active["activated"])
            self.assertFalse(active["physical_accuracy_certified"])
            self.assertEqual(active["activation"]["previous_head_rigid"], 7)
            self.assertEqual(active["activation"]["authorization"], "Explicit user authorization 2026-12-03")
            self.assertEqual(sync_path.read_bytes(), original_sync)
            handeye.select(None)
            self.assertIsNone(handeye.active_id())
            self.assertTrue(Path(directory, "handeye", selected + ".json").exists())

    def test_bad_rotation_and_nonfinite_rejected(self):
        with self.assertRaises(ValueError):
            handeye._parse(json.dumps({"T_head_cam0": [[2,0,0,0],[0,1,0,0],[0,0,1,0],[0,0,0,1]]}))
        with self.assertRaises(ValueError):
            handeye._parse(json.dumps({"T_head_cam0": handeye._IDENT, "offset_ms": float("nan")}))
