import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

from app import config, postprocess, tos_upload, util


class UploadTests(unittest.TestCase):
    def test_unified_identity_conflict_refuses_data_upload(self):
        with tempfile.TemporaryDirectory() as directory:
            output = self.output(directory)
            (output/"metadata.json").write_text(json.dumps({"session_uuid": "local"}))
            error = RuntimeError("already exists")
            error.status_code = 409
            self.client.put_object.side_effect = error
            self.client.get_object.return_value.read.return_value = b'{"session_uuid":"other"}'
            tos_upload.enqueue(output)
            result = tos_upload.wait(output, 5)
            self.assertEqual(result["state"], "failed")
            self.assertIn("refusing overwrite", result["error"])
            self.client.upload_file.assert_not_called()

    def setUp(self):
        credentials = patch.multiple(config, TOS_ACCESS_KEY="test-access-key",
                                     TOS_SECRET_KEY="test-secret-key")
        credentials.start()
        self.addCleanup(credentials.stop)
        enabled = patch.object(config, "TOS_ENABLED", True)
        enabled.start()
        self.addCleanup(enabled.stop)
        sdk = MagicMock()
        self.client = sdk.TosClientV2.return_value
        mocked = patch.dict("sys.modules", {"tos": sdk})
        mocked.start()
        self.addCleanup(mocked.stop)

    def output(self, directory):
        output = Path(directory) / "deliveries" / "episode_1" / "job_1"
        output.mkdir(parents=True)
        (output / "processing_report.json").write_text("{}")
        (output / "nested").mkdir()
        (output / "nested" / "data.hdf5").write_bytes(b"test")
        return output

    def test_upload_preserves_relative_paths_and_excludes_state(self):
        with tempfile.TemporaryDirectory() as directory:
            output = self.output(directory)
            tos_upload.enqueue(output)
            result = tos_upload.wait(output, 5)
            self.assertEqual(result["state"], "completed")
            self.assertEqual(result["files_done"], 2)
            keys = [call.kwargs["key"] for call in self.client.upload_file.call_args_list]
            self.assertEqual(set(keys), {
                config.TOS_PREFIX + "/episode_1/job_1/nested/data.hdf5",
                config.TOS_PREFIX + "/episode_1/job_1/processing_report.json"})
            self.assertTrue(all(call.kwargs["enable_checkpoint"]
                                for call in self.client.upload_file.call_args_list))
            tos_upload.enqueue(output)
            self.assertEqual(self.client.upload_file.call_count, 2)

    def test_failure_isolated_redacted_and_retry_skips_completed_file(self):
        with tempfile.TemporaryDirectory() as directory, patch("app.tos_upload.time.sleep"):
            output = self.output(directory)
            self.client.upload_file.side_effect = [None] + [RuntimeError(config.TOS_SECRET_KEY)] * 3
            tos_upload.enqueue(output)
            result = tos_upload.wait(output, 5)
            self.assertEqual(result["state"], "failed")
            self.assertEqual(result["files_done"], 1)
            self.assertNotIn(config.TOS_SECRET_KEY, json.dumps(result))
            self.client.upload_file.side_effect = None
            tos_upload.enqueue(output)
            self.assertEqual(tos_upload.wait(output, 5)["state"], "completed")
            self.assertEqual(self.client.upload_file.call_count, 5)

    def test_dedup_and_postprocess_status(self):
        ready, release = threading.Event(), threading.Event()
        def upload(**kwargs):
            ready.set()
            release.wait(5)
        self.client.upload_file.side_effect = upload
        with tempfile.TemporaryDirectory() as directory:
            output = self.output(directory)
            root = Path(directory) / "source"
            util.write_json(str(root / "processing.json"), {"state": "completed", "output": str(output)})
            try:
                tos_upload.enqueue(output)
                self.assertTrue(ready.wait(5))
                self.assertEqual(tos_upload.enqueue(output)["state"], "running")
                self.assertEqual(postprocess.status(root)["upload"]["state"], "running")
            finally:
                release.set()
                tos_upload.wait(output, 5)
            self.assertEqual(self.client.upload_file.call_count, 2)

    def test_recovery_ignores_partial_exports(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(config, "EXPORT_DIR", directory):
            output = self.output(directory)
            (output.parent / "partial").mkdir()
            staging = output.parent / "job_2.staging-interrupted"
            staging.mkdir()
            (staging / "processing_report.json").write_text("{}")
            self.assertEqual(tos_upload.recover(), 1)
            self.assertEqual(tos_upload.wait(output, 5)["state"], "completed")
            self.assertEqual(tos_upload.recover(), 0)

    def test_disabled_does_not_create_state(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(config, "TOS_ENABLED", False):
            output = self.output(directory)
            self.assertEqual(tos_upload.enqueue(output)["state"], "disabled")
            self.assertFalse((output / "tos_upload.json").exists())
            self.client.upload_file.assert_not_called()

    def test_delivery_completion_dispatches_upload_without_blocking(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "episode"
            util.write_json(str(root / "metadata.json"),
                            {"data_status": "recorded", "quality_status": "pass"})
            request = {"job_id": "job_1", "config": {"enabled": True}}
            report = {"warnings": [], "episodes": [1], "strict_compliant": False}
            with patch.object(config, "EXPORT_DIR", directory), \
                    patch("app.delivery.convert_session", return_value=report), \
                    patch("app.tos_upload.enqueue") as enqueue:
                postprocess._run(str(root), request)
                result = postprocess.status(root)
                self.assertEqual(result["state"], "completed")
                enqueue.assert_called_once_with(result["output"])

    def test_delivery_failure_does_not_upload(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "episode"
            util.write_json(str(root / "metadata.json"),
                            {"data_status": "recorded", "quality_status": "pass"})
            with patch("app.delivery.convert_session", side_effect=ValueError("bad export")), \
                    patch("app.tos_upload.enqueue") as enqueue:
                postprocess._run(str(root), {"job_id": "job_1", "config": {"enabled": True}})
                self.assertEqual(postprocess.status(root)["stage"], "quality_only")
                enqueue.assert_not_called()


if __name__ == "__main__":
    unittest.main()
