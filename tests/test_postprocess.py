import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from app import config, postprocess
from app import episodes, util
from concurrent.futures import ThreadPoolExecutor
from app.layout import control_path
from test_delivery import fixture


class JobTests(unittest.TestCase):
    def test_queued_conversion_can_be_deleted(self):
        ready, release = threading.Event(), threading.Event()
        def block():
            ready.set()
            release.wait(5)
        with tempfile.TemporaryDirectory() as directory, ThreadPoolExecutor(max_workers=1) as pool:
            root = Path(directory)/"task"/"episode_000001_20261202T120000_device"
            util.write_json(str(root/"metadata.json"), {"data_status": "recorded"})
            blocker = pool.submit(block)
            self.assertTrue(ready.wait(5))
            try:
                with patch.object(config, "EPISODES_DIR", directory), patch.object(config, "ensure_dirs"), \
                        patch.object(postprocess, "_POOL", pool), patch("app.postprocess._run") as run:
                    postprocess.enqueue(root)
                    queued = postprocess._FUTURES[str(root.resolve())]
                    episodes.delete_episode("task", root.name)
                    self.assertTrue(queued.cancelled())
                    self.assertFalse(root.exists())
                    run.assert_not_called()
            finally:
                release.set()
                blocker.result(timeout=5)

    def setUp(self):
        disabled = patch.object(config, "TOS_ENABLED", False)
        disabled.start()
        self.addCleanup(disabled.stop)

    def test_job_deduplication_completion_and_review_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)/"session_000001"; fixture(root)
            ready, release = threading.Event(), threading.Event()

            def analysis(path, meta):
                ready.set()
                release.wait(5)
                current = json.loads((root/"metadata.json").read_text())
                current["review"] = {"status": "valid"}
                (root/"metadata.json").write_text(json.dumps(current))
                return "pass"

            with patch.object(config, "EXPORT_DIR", str(Path(directory)/"exports")), \
                    patch("app.analysis.analyze_session", side_effect=analysis):
                first = postprocess.enqueue(root, {"images": False})
                self.assertTrue(ready.wait(5))
                self.assertTrue(postprocess.busy(root))
                second = postprocess.enqueue(root, {"images": True})
                self.assertEqual(first["job_id"], second["job_id"])
                release.set()
                result = postprocess.wait(root, timeout=10)
                self.assertEqual(result["state"], "completed")
                self.assertTrue(Path(result["output"]).is_dir())
                meta = json.loads(control_path(root, "metadata.json").read_text())
                self.assertEqual(meta["review"]["status"], "valid")

    def test_failure_persisted_and_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)/"session_000001"; fixture(root)
            with patch.object(config, "EXPORT_DIR", str(Path(directory)/"exports")), \
                    patch("app.analysis.analyze_session", return_value="pass"):
                postprocess.enqueue(root, {"images": False, "strict": True})
                failed = postprocess.wait(root, timeout=10)
                self.assertEqual(failed["stage"], "quality_only")
                self.assertIn("delivery_error", failed)
                postprocess.enqueue(root, {"images": False})
                completed = postprocess.wait(root, timeout=10)
                self.assertEqual(completed["state"], "completed")
                self.assertNotEqual(failed["job_id"], completed["job_id"])

    def test_restart_recovers_queued_job(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)/"task"/"episode_000001"; fixture(root)
            (root/"processing.json").write_text(json.dumps({"state": "running", "config": {"images": False}}))
            with patch.object(config, "EPISODES_DIR", directory), \
                    patch.object(config, "EXPORT_DIR", str(Path(directory)/"exports")), \
                    patch("app.analysis.analyze_session", return_value="pass"):
                self.assertEqual(postprocess.recover(), 1)
                result = postprocess.wait(root, timeout=10)
                self.assertEqual(result["state"], "completed")


if __name__ == "__main__":
    unittest.main()
