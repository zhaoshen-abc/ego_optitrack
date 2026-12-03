import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

from app import config, postprocess, tos_upload, util
from app import episodes
from app.layout import state_root


class UploadTests(unittest.TestCase):
    def test_priority_reorders_paused_worker_and_does_not_start_uploads(self):
        with tempfile.TemporaryDirectory() as directory:
            outputs = [self.output(Path(directory)/name) for name in ("first", "second", "third")]
            order = []
            self.client.upload_file.side_effect = lambda **kw: order.append(Path(kw["file_path"]).relative_to(directory).parts[0])
            tos_upload.set_paused(True)
            try:
                for output in outputs:
                    tos_upload.enqueue(output)
                tos_upload.enqueue(outputs[1], priority=True)
                result = tos_upload.enqueue(outputs[2], priority=True)
                self.assertGreater(result["priority"], tos_upload.status(outputs[1])["priority"])
                self.assertTrue(tos_upload.control_status()["paused"])
                self.client.upload_file.assert_not_called()
            finally:
                tos_upload.set_paused(False)
                for output in outputs:
                    self.assertEqual(tos_upload.wait(output, 5)["state"], "completed")
            self.assertEqual(order, ["third", "third", "second", "second", "first", "first"])
            calls = self.client.upload_file.call_count
            self.assertEqual(tos_upload.enqueue(outputs[2], priority=True)["state"], "completed")
            self.assertEqual(self.client.upload_file.call_count, calls)

    def test_priority_does_not_interrupt_active_upload(self):
        ready, release = threading.Event(), threading.Event()
        with tempfile.TemporaryDirectory() as directory:
            outputs = [self.output(Path(directory)/name) for name in ("first", "second", "third")]
            order = []
            def upload(**kw):
                name = Path(kw["file_path"]).relative_to(directory).parts[0]
                order.append(name)
                if name == "first":
                    ready.set()
                    release.wait(5)
            self.client.upload_file.side_effect = upload
            try:
                tos_upload.enqueue(outputs[0])
                self.assertTrue(ready.wait(5))
                active_event = tos_upload._CANCEL_EVENTS[str(outputs[0].resolve())]
                tos_upload.enqueue(outputs[1])
                tos_upload.enqueue(outputs[2], priority=True)
                self.assertFalse(active_event.is_set())
                self.assertEqual(tos_upload.enqueue(outputs[0], priority=True)["state"], "running")
            finally:
                release.set()
                for output in outputs:
                    tos_upload.wait(output, 5)
            self.assertEqual(order, ["first", "first", "third", "third", "second", "second"])

    def test_recovery_preserves_saved_priority_order(self):
        with tempfile.TemporaryDirectory() as directory:
            roots = [Path(directory)/"task"/name for name in ("first", "second", "third")]
            for root, priority in zip(roots, (0, 20, 30)):
                util.write_json(str(root/"tos_upload.json"), {"state": "queued", "priority": priority})
            with patch.object(config, "EPISODES_DIR", directory), patch.object(tos_upload, "enqueue") as enqueue:
                self.assertEqual(tos_upload.recover(queued_only=True), 3)
                self.assertEqual([call.args[0] for call in enqueue.call_args_list], [roots[2], roots[1], roots[0]])

    def test_delete_cancels_queued_upload_and_does_not_resurrect_directory(self):
        ready, release = threading.Event(), threading.Event()
        def upload(**kwargs):
            ready.set()
            release.wait(5)
        self.client.upload_file.side_effect = upload
        with tempfile.TemporaryDirectory() as directory:
            first = self.output(directory)
            root = Path(directory)/"episodes"/"task"/"episode_000002_20261202T120000_device"
            util.write_json(str(root/"metadata.json"), {"data_status": "recorded"})
            util.write_json(str(root/"processing_report.json"), {})
            with patch.object(config, "EPISODES_DIR", str(root.parent.parent)), patch.object(config, "ensure_dirs"):
                try:
                    tos_upload.enqueue(first)
                    self.assertTrue(ready.wait(5))
                    tos_upload.enqueue(root)
                    queued = tos_upload._FUTURES[str(root.resolve())]
                    self.assertEqual(tos_upload.status(root)["state"], "queued")
                    with self.assertRaisesRegex(RuntimeError, "正在上传"):
                        with tos_upload.deletion_guard(first):
                            self.fail("active upload must be protected")
                    episodes.delete_episode("task", root.name)
                    self.assertTrue(queued.cancelled())
                    self.assertFalse(root.exists())
                    self.assertFalse(state_root(root).exists())
                finally:
                    release.set()
                    tos_upload.wait(first, 5)
                self.assertFalse(root.exists())
                self.assertEqual(self.client.upload_file.call_count, 2)

    def test_worker_waiting_for_capture_is_queued_and_can_be_deleted(self):
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import PropertyMock
        from app.recorder import Recorder
        with tempfile.TemporaryDirectory() as directory, ThreadPoolExecutor(max_workers=1) as pool:
            root = Path(directory)/"episodes"/"task"/"episode_000003"
            util.write_json(str(root/"metadata.json"), {"data_status": "recorded"})
            util.write_json(str(root/"processing_report.json"), {})
            with patch.object(config, "EPISODES_DIR", str(root.parent.parent)), patch.object(config, "ensure_dirs"), \
                    patch.object(tos_upload, "_POOL", pool), \
                    patch.object(Recorder, "recording", new_callable=PropertyMock, return_value=True):
                tos_upload.enqueue(root)
                future = tos_upload._FUTURES[str(root.resolve())]
                self.assertEqual(tos_upload.status(root)["state"], "queued")
                episodes.delete_episode("task", root.name)
                if not future.cancelled():
                    future.result(timeout=5)
                self.assertFalse(root.exists())
                self.assertFalse(state_root(root).exists())
                self.client.upload_file.assert_not_called()

    def test_compact_upload_exact_payload_and_changed_file_is_reuploaded(self):
        from app.delivery import convert_session
        from test_delivery import fixture
        import shutil
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)/"episodes"/"task"/"episode_000001_20261202T113459_device"
            fixture(output)
            mocap = output/"mocap/frames.jsonl"
            rows = [json.loads(line) for line in mocap.read_text().splitlines()]
            for row in rows:
                row["triangle_iron"] = {"7": {"p": [1,2,3], "q": [0,0,0,1],
                    "track": True, "markers": [[1,2,3],None,[4,5,6]]}}
            mocap.write_text("\n".join(json.dumps(row) for row in rows)+"\n")
            metadata = json.loads((output/"metadata.json").read_text())
            metadata["session_uuid"] = "recording-one"
            (output/"metadata.json").write_text(json.dumps(metadata))
            timestamps = json.loads((output/"rgb/frame_timestamps.json").read_text())
            for i in range(1,4):
                for suffix in ("avi", "idx.json"):
                    shutil.copyfile(output/("rgb/cam0."+suffix), output/("rgb/cam%d." % i+suffix))
                timestamps["cameras"].append(dict(timestamps["cameras"][0], camera=i))
            (output/"rgb/frame_timestamps.json").write_text(json.dumps(timestamps))
            convert_session(output, output, {"unified_directory": True, "compact_directory": True})
            expected = {p.relative_to(output).as_posix() for p in output.rglob("*") if p.is_file()}
            self.assertEqual(len(expected), 10)
            triangle = json.loads((output/"triangle_iron_pose.json").read_text())
            self.assertEqual(triangle["position_unit"], "mm")
            self.assertEqual(triangle["samples"][0]["position"], [1,2,3])
            self.assertEqual(triangle["samples"][0]["markers"], [[1,2,3],None,[4,5,6]])
            self.assertEqual(triangle["samples"][0]["timestamp_ns"], rows[0]["ts_us"]*1000)
            from app.delivery_replay import load, pose
            _, replay = load(output)
            self.assertIn("7", replay["triangle"])
            rigid = pose(replay, 0)["rigids"]["triangle_iron:7"]
            self.assertEqual(rigid["markers"], [[1,2,3],None,[4,5,6]])
            tos_upload.enqueue(output)
            self.assertEqual(tos_upload.wait(output, 10)["state"], "completed")
            keys = {call.kwargs["key"] for call in self.client.upload_file.call_args_list}
            self.assertEqual(keys, {config.TOS_PREFIX+"/task/"+output.name+"/"+name for name in expected})
            self.assertEqual({p.relative_to(output).as_posix() for p in output.rglob("*") if p.is_file()}, expected)
            self.client.upload_file.reset_mock()
            manifest = output/"images_manifest.json"
            manifest.write_text(manifest.read_text()+"\n")
            tos_upload.enqueue(output)
            self.assertEqual(tos_upload.wait(output, 10)["state"], "completed")
            self.assertEqual(self.client.upload_file.call_count, 1)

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
        running = patch.object(tos_upload, "_PAUSED", False)
        running.start()
        self.addCleanup(running.stop)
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
            tos_upload.wait(output, 5)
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
        with tempfile.TemporaryDirectory() as directory, patch.object(config, "EPISODES_DIR", str(Path(directory)/"deliveries")):
            output = self.output(directory)
            (output.parent / "partial").mkdir()
            staging = output.parent / "job_2.staging-interrupted"
            staging.mkdir()
            (staging / "processing_report.json").write_text("{}")
            self.assertEqual(tos_upload.recover(queued_only=True), 0)
            self.assertFalse((output / "tos_upload.json").exists())
            self.assertEqual(tos_upload.recover(), 1)
            self.assertEqual(tos_upload.wait(output, 5)["state"], "completed")
            self.assertEqual(tos_upload.recover(), 0)
            util.write_json(str(output/"tos_upload.json"), {"state":"needs_upload"})
            self.assertEqual(tos_upload.recover(), 0)
            self.assertEqual(tos_upload.recover(queued_only=True), 0)

    def test_disabled_does_not_create_state(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(config, "TOS_ENABLED", False):
            output = self.output(directory)
            self.assertEqual(tos_upload.enqueue(output)["state"], "disabled")
            self.assertFalse((output / "tos_upload.json").exists())
            self.client.upload_file.assert_not_called()

    def test_delivery_completion_does_not_start_upload(self):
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
                enqueue.assert_not_called()

    def test_pause_finishes_current_file_and_resume_skips_it(self):
        with tempfile.TemporaryDirectory() as directory:
            output = self.output(directory)
            self.client.upload_file.side_effect = lambda **kwargs: tos_upload.set_paused(True)
            tos_upload.enqueue(output)
            result = tos_upload.wait(output, 5)
            self.assertEqual(result["state"], "paused")
            self.assertEqual(result["files_done"], 1)
            self.assertEqual(tos_upload.control_status()["active"], 0)
            self.client.upload_file.side_effect = None
            tos_upload.set_paused(False)
            tos_upload.enqueue(output)
            self.assertEqual(tos_upload.wait(output, 5)["state"], "completed")
            self.assertEqual(self.client.upload_file.call_count, 2)

    def test_paused_queue_does_not_upload_and_can_be_deleted(self):
        with tempfile.TemporaryDirectory() as directory:
            output = self.output(directory)
            tos_upload.set_paused(True)
            tos_upload.enqueue(output)
            future = tos_upload._FUTURES[str(output.resolve())]
            with tos_upload.deletion_guard(output):
                import shutil
                shutil.rmtree(output)
            if not future.cancelled():
                future.result(timeout=5)
            self.client.upload_file.assert_not_called()
            self.assertFalse(output.exists())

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
