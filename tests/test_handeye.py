import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import config, handeye


class HandeyeTests(unittest.TestCase):
    def test_full_precision_and_metadata(self):
        raw = json.loads(handeye._DEFAULT_PATH.read_text())
        parsed = handeye._parse(json.dumps(raw))
        self.assertEqual(parsed["T_head_cam0"], raw["T_head_cam0"])
        self.assertEqual(parsed["held_out"], raw["held_out"])
        with tempfile.TemporaryDirectory() as directory, patch.object(config, "DATA_DIR", directory):
            imported = handeye.import_item("test", json.dumps(raw))
            self.assertEqual(imported["T_head_cam0"], raw["T_head_cam0"])
            self.assertEqual(imported["limits"], raw["limits"])

    def test_once_only_default_rollout_preserves_operator_choice(self):
        settings = {"handeye_active": "he_previous", "head_rigid": 7}
        def save(patch):
            settings.update(patch)
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(config, "DATA_DIR", directory), \
                patch.object(config, "load_settings", side_effect=lambda: dict(settings)), \
                patch.object(config, "save_settings", side_effect=save):
            selected = handeye.active_id()
            self.assertEqual(selected, "he_ego641_vio_20261202")
            self.assertEqual(settings["head_rigid"], 0)
            self.assertEqual(settings["handeye_previous_active"], "he_previous")
            active = handeye.active()
            self.assertTrue(active["activated"])
            self.assertFalse(active["physical_accuracy_certified"])
            self.assertEqual(active["activation"]["previous_head_rigid"], 7)
            handeye.select(None)
            self.assertIsNone(handeye.active_id())
            self.assertTrue(Path(directory, "handeye", selected + ".json").exists())

    def test_bad_rotation_and_nonfinite_rejected(self):
        with self.assertRaises(ValueError):
            handeye._parse(json.dumps({"T_head_cam0": [[2,0,0,0],[0,1,0,0],[0,0,1,0],[0,0,0,1]]}))
        with self.assertRaises(ValueError):
            handeye._parse(json.dumps({"T_head_cam0": handeye._IDENT, "offset_ms": float("nan")}))
