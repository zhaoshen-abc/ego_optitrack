import copy
import json
from pathlib import Path
import tempfile
import time
import unittest
import queue
import threading
from unittest.mock import patch

import cv2
import numpy as np

from app import config, recorder


class RecorderTests(unittest.TestCase):
    def test_ingress_gaps_and_overflow_are_separate(self):
        r = recorder.Recorder()
        r.mode = "recording"
        entered, release = threading.Event(), threading.Event()
        def write(*args):
            entered.set()
            release.wait(5)
        r.add_camera = write
        r.enqueue_sample("camera", 0, b"jpeg", None, 1, 1, 1)
        self.assertTrue(entered.wait(2))
        r.enqueue_sample("camera", 0, b"jpeg", None, 3, 3, 3)
        with patch.object(r.write_queue, "put_nowait", side_effect=queue.Full):
            r.enqueue_sample("camera", 0, b"jpeg", None, 4, 4, 4)
        release.set()
        r.write_queue.join()
        self.assertEqual(r.io_stats["source_frame_id_gaps"]["camera0"], 1)
        self.assertEqual(r.io_stats["accepted"]["camera0"], 2)
        self.assertEqual(r.io_stats["overflow"]["camera0"], 1)
        self.assertEqual(r.io_stats["camera_bytes"]["camera0"], 8)
        self.assertEqual(r.io_stats["write_attempts"]["camera0"], 2)
        self.assertIn("camera0", r.io_stats["max_write_ms_by_source"])
        r.mode = "idle"

    def test_number_not_reused_after_directory_deleted(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(config, "EPISODES_DIR", directory), patch.object(config, "ensure_dirs"):
            _, first = recorder.next_episode("test", "EGO-4B-01")
            _, second = recorder.next_episode("test", "EGO-4B-01")
            self.assertTrue(first.startswith("episode_000001_"))
            self.assertTrue(second.startswith("episode_000002_"))

    def test_lightweight_stop_and_counter_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            r = recorder.Recorder()
            settings = copy.deepcopy(config.DEFAULT_SETTINGS)
            with patch.object(config, "EPISODES_DIR", directory), \
                    patch.object(config, "DATA_DIR", directory), \
                    patch.object(config, "ensure_dirs"), \
                    patch.object(config, "load_settings", return_value=settings), \
                    patch("app.state.get_state", return_value={"rigids": [
                        {"id": 0, "name": "head"}, {"id": 7, "name": "三角铁"}]}), \
                    patch("app.handeye.active_id", return_value=None), \
                    patch("app.handeye.snapshot_to", return_value=None), \
                    patch("app.postprocess.enqueue", return_value={"state": "queued"}) as enqueue, \
                    patch("app.analysis.analyze_session", return_value="pass") as analysis:
                sid = r.start({"id": "task", "name": "test"}, "operator", "subject", "device")
                now = time.time()
                frame = {"frame": 1, "host": now, "ts_us": round(now*1e6), "rigids": {
                    "7": {"p": [1,2,3], "q": [0,0,0,1], "track": True,
                          "markers": [[1,2,3],[4,5,6],[7,8,9]]}}, "hands": []}
                r.add_mocap(frame)
                r.add_imu("accel", 1,2,3, frame["ts_us"], 1, now)
                _, jpeg = cv2.imencode(".jpg", np.zeros((48,64,3),np.uint8))
                r.add_camera(0, jpeg.tobytes(), jpeg.tobytes(), 1, frame["ts_us"], now)
                r.enqueue_sample("camera", 0, jpeg.tobytes(), None, 2, frame["ts_us"]+33333, now)
                r.enqueue_sample("mocap", dict(frame, frame=2, host=time.time(), ts_us=frame["ts_us"]+10000))
                original = recorder.finish_avi

                def finish(*args):
                    original(*args)
                    # A subsequent recording can reset these after the stop lock is released.
                    r.mocap_count = 999
                    r.imu_count = 999
                    r.t_offset = 999

                with patch.object(recorder, "finish_avi", side_effect=finish):
                    result = r.stop()
                self.assertLess(result["duration"], 1)
                analysis.assert_called_once(); enqueue.assert_called_once()
                root = Path(directory)/"test"/sid
                meta = json.loads((root/"metadata.json").read_text())
                self.assertEqual(meta["frames"]["mocap"], 2)
                self.assertEqual(meta["frames"]["imu"], 1)
                self.assertEqual(meta["frames"]["camera"]["0"], 2)
                self.assertEqual(meta["capture_build"], config.CAPTURE_BUILD)
                self.assertEqual(meta["rigid_names"], {"0": "head"})
                self.assertEqual(meta["capture_io"]["accepted"]["camera0"], 1)
                rows = [json.loads(line) for line in (root/"mocap/frames.jsonl").read_text().splitlines()]
                self.assertEqual([row["frame"] for row in rows], [1,2])
                triangle = json.loads((root/"triangle_iron_pose.json").read_text())
                self.assertEqual(len(triangle["samples"]), 2)
                self.assertEqual(meta["triangle_iron_samples"], 2)
                self.assertEqual(triangle["samples"][0]["position"], [1,2,3])
                self.assertTrue((root/"calibration/delivery_config.json").is_file())


if __name__ == "__main__":
    unittest.main()
