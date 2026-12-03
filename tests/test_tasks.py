import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
from app import config, tasks, util


class TaskCountTests(unittest.TestCase):
    def test_targets_and_existing_local_counts(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(config, "TASKS_FILE", str(Path(directory)/"tasks.json")), \
                patch.object(config, "EPISODES_DIR", str(Path(directory)/"episodes")), patch.object(config, "ensure_dirs"):
            task = tasks.create_task({"name":"test", "target_count":10})
            self.assertNotIn("target_duration", task)
            for i, status in enumerate(("recorded", "recording", "interrupted")):
                root = Path(config.EPISODES_DIR)/"job"/("episode_%06d" % i)
                util.write_json(str(root/"metadata.json"), {"task_id":task["id"], "duration":2,
                    "data_status":status, "quality_status":"fail"})
            progress = tasks.list_tasks()[0]["progress"]
            self.assertEqual(progress["episodes"], 3)
            self.assertEqual(progress["target"], 10)
            shutil.rmtree(Path(config.EPISODES_DIR)/"job/episode_000001")
            self.assertEqual(tasks.list_tasks()[0]["progress"]["episodes"], 2)
            self.assertEqual(tasks.update_task(task["id"], {"target_count":20})["target_count"], 20)
            for invalid in (None, 0, -1, 1.5, True, "bad"):
                with self.assertRaises(ValueError):
                    tasks.create_task({"name":"invalid", "target_count":invalid})

    def test_legacy_duration_target_conversion(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(config, "TASKS_FILE", str(Path(directory)/"tasks.json")):
            util.write_json(config.TASKS_FILE, {"tasks":[{"id":"TASK-0001", "name":"old",
                "target_duration":125, "duration_per_session":60}]})
            self.assertEqual(tasks.get_task("TASK-0001")["target_count"], 3)
            tasks.update_task("TASK-0001", {"target_count":4})
            stored = json.loads(Path(config.TASKS_FILE).read_text())["tasks"][0]
            self.assertNotIn("target_duration", stored)
