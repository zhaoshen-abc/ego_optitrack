import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np

from app import config, episodes
from app.avi import MjpegAviWriter


class ReplayTests(unittest.TestCase):
    def test_pose_queries_use_actual_camera_times_and_episode_calibration(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)/"task"/"episode"
            (root/"calibration").mkdir(parents=True)
            (root/"calibration/handeye.json").write_text(json.dumps({"offset_ms": 30.022}))
            with patch.object(config, "EPISODES_DIR", directory), \
                    patch.object(episodes.handeye, "active", return_value={"offset_ms": 45.2}):
                item = episodes.replay_handeye("task", "episode")
                self.assertEqual(item["offset_ms"], 30.022)
                with patch.object(episodes, "_mocap_frame", return_value={"rigids": {}, "t": 1.05}) as query:
                    pose = episodes._replay_pose({}, 1.02, item)
                    query.assert_called_once_with({}, 1.050022)
                    self.assertEqual(pose["t"], 1.02)

    def tearDown(self):
        with episodes.CACHE_LOCK:
            for entry in episodes.CACHE.values():
                for camera in entry["cams"]:
                    camera["fh"].close()
            episodes.CACHE.clear()

    def test_actual_video_index_ignores_preview_and_stale_raw_offsets(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)/"task"/"episode_000001"
            (root/"rgb").mkdir(parents=True)
            writer = MjpegAviWriter(root/"rgb/CAMERA_HEAD_STEREO_FISHEYE_0.avi", 800, 400)
            for value in (30, 220):
                ok, jpeg = cv2.imencode(".jpg", np.full((400,800,3), value, np.uint8))
                self.assertTrue(ok)
                writer.write(jpeg.tobytes())
            writer.close()
            timestamps = {"cameras": [{"camera": 0, "video": "CAMERA_HEAD_STEREO_FISHEYE_0.avi",
                "timestamps": [{"t": .02, "frame": 4}, {"t": .12, "frame": 5}]}]}
            (root/"rgb/frame_timestamps.json").write_text(json.dumps(timestamps))
            for name in ("cam0.idx.json", "cam0.preview.idx.json"):
                (root/"rgb"/name).write_text(json.dumps({"data_offset": 1, "entries": [[99999,100]]}))
            with patch.object(config, "EPISODES_DIR", directory), patch.object(episodes.handeye, "active", return_value=None), \
                    patch.object(episodes, "_mocap_frame", return_value=None) as pose_query:
                first = list(episodes.frame_message("task", "episode_000001", 0, "request1"))[0]
                second = list(episodes.frame_message("task", "episode_000001", .12, "request2"))[0]
                self.assertEqual(first["pose"]["t"], .02)
                self.assertEqual(second["pose"]["t"], .12)
                self.assertEqual([call.args[1] for call in pose_query.call_args_list], [.02, 0, .12, .12])
            def decode(message):
                return cv2.imdecode(np.frombuffer(base64.b64decode(message["image"].split(",")[1]), np.uint8), cv2.IMREAD_COLOR)
            self.assertEqual(first["frame_id"], 4)
            self.assertEqual(second["frame_id"], 5)
            self.assertEqual(decode(first).shape[1], 640)
            self.assertLess(float(decode(first).mean()), 40)
            self.assertGreater(float(decode(second).mean()), 200)

    def test_invalid_or_truncated_video_is_explicit_error(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/"bad.avi"
            path.write_bytes(b"not an avi")
            with self.assertRaisesRegex(ValueError, "Invalid replay AVI"):
                episodes._video_index(path)

    def test_timestamp_mismatch_is_not_silent_black_screen(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)/"task"/"episode_000001"
            (root/"rgb").mkdir(parents=True)
            writer = MjpegAviWriter(root/"rgb/cam0.avi", 2, 2)
            writer.write(cv2.imencode(".jpg", np.zeros((2,2,3), np.uint8))[1].tobytes())
            writer.close()
            (root/"rgb/frame_timestamps.json").write_text(json.dumps({"cameras": [{"camera": 0,
                "timestamps": [{"t":0}, {"t":1}]}]}))
            with patch.object(config, "EPISODES_DIR", directory):
                with self.assertRaisesRegex(ValueError, "count mismatch"):
                    list(episodes.frame_message("task", "episode_000001", 0))
