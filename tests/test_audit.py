import unittest
import json
from pathlib import Path
import tempfile
import zipfile

from app.audit import HandStats, SessionSource, finite_vector, timestamp_summary


class AuditTests(unittest.TestCase):
    def test_timestamp_discontinuities(self):
        summary = timestamp_summary([10, 20, 20, 15, 30])
        self.assertEqual(summary["duplicates"], 1)
        self.assertEqual(summary["backwards"], 1)
        self.assertEqual(summary["max_interval_us"], 15)

    def test_empty_timestamps(self):
        self.assertIsNone(timestamp_summary([])["observed_hz"])

    def test_finite_vector(self):
        self.assertFalse(finite_vector([0, float("nan"), 0], 3))
        self.assertFalse(finite_vector([True, 0, 0], 3))
        self.assertTrue(finite_vector([0, 1, 2], 3))

    def test_finger_changes_with_stationary_root(self):
        stats = HandStats()
        root = {"id": 0, "name": "Hand", "p": [0, 0, 0], "q": [0, 0, 0, 1]}
        finger = {"id": 1, "name": "Tip", "p": [1, 0, 0], "q": [0, 0, 0, 1]}
        for t in (0, 1, 2):
            stats.add({"bones": [root, finger]}, t)
        finger = dict(finger, p=[2, 0, 0])
        stats.add({"bones": [root, finger]}, 3)
        result = stats.result()
        self.assertEqual(result["pose_changes"], 1)
        self.assertEqual(result["longest_exact_repeat_seconds"], 2)
        self.assertEqual(result["root_range_mm"], [0, 0, 0])

    def test_archive_without_extraction(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session.zip"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("session_1/metadata.json", json.dumps({"id": 1}))
                archive.writestr("session_1/mocap/frames.jsonl", '{"t":1}\n')
            with SessionSource(path) as source:
                self.assertEqual(source.read_json("metadata.json"), {"id": 1})
                self.assertEqual(list(source.rows("mocap/frames.jsonl")), [{"t": 1}])
                self.assertEqual(list(source.rows("mocap/imu.jsonl")), [])
            self.assertEqual(list(Path(directory).iterdir()), [path])

    def test_reject_multi_session_archive(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sessions.zip"
            with zipfile.ZipFile(path, "w") as archive:
                for name in ("a", "b"):
                    archive.writestr(name + "/metadata.json", "{}")
            with self.assertRaises(ValueError):
                with SessionSource(path):
                    pass


if __name__ == "__main__":
    unittest.main()
