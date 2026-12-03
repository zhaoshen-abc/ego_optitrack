import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import cv2
import h5py
import numpy as np
from app import config, episodes
from app.avi import MjpegAviWriter
from app.delivery_replay import replay_query, pose, load_triangle, triangle_poses


class PublishedReplayTests(unittest.TestCase):
    def test_triangle_uses_published_file_current_offset_and_independent_marker_validity(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(load_triangle(root, 0), {})
            payload = {"schema": "triangle-iron-pose-v1", "position_unit": "mm", "quaternion_order": "xyzw",
                "mocap_clock_mapping_at_export": {"offset_ns": -30_000_000},
                "world_from_mocap": [[1,0,0,1],[0,1,0,0],[0,0,1,0],[0,0,0,1]],
                "samples": [{"rigid_id": "0", "timestamp_ns": 1_000_000_000+i*10_000_000,
                    "position": [i*10,0,1000], "orientation": [0,0,0,1], "tracking_valid": False,
                    "markers": [[i*10,0,1000],None,[0,30,1000]], "segment": 0} for i in range(3)]}
            (root/"triangle_iron_pose.json").write_text(json.dumps(payload))
            triangle = load_triangle(root, -15)
            data = {"triangle": triangle, "max_gap_ns": 50_000_000}
            result = triangle_poses(data, np.array([990_000_000], dtype=np.int64))
            rigid = result["triangle_iron:0"]
            self.assertFalse(rigid["track"])
            self.assertIsNone(rigid["p"])
            np.testing.assert_allclose(rigid["markers"][0], [1005,0,1000])
            self.assertIsNone(rigid["markers"][1])
            np.testing.assert_allclose(rigid["markers"][2], [1000,30,1000])
            times = triangle["0"]["times"]
            arrays = {"time_stamp/mocap_state": times}
            for group in ("head", "hand/left", "hand/right"):
                shape = (3,) if group == "head" else (3,1)
                arrays["mocap_state/"+group+"/pos"] = np.zeros(shape+(3,))
                arrays["mocap_state/"+group+"/ori"] = np.tile([0.,0.,0.,1.], shape+(1,))
                arrays["mocap_state/"+group+"/valid"] = np.ones(shape, dtype=bool)
            data.update(base=int(times[0]), arrays=arrays, joints=["wrist"])
            shifted = pose(data, .005, offset_ms=5)["rigids"]["triangle_iron:0"]
            np.testing.assert_allclose(shifted["markers"][0], [1000,0,1000])
            self.assertEqual(triangle_poses(data, np.array([984_000_000], dtype=np.int64)), {})
            triangle["0"]["segments"][1:] = 1
            self.assertEqual(triangle_poses(data, np.array([990_000_000], dtype=np.int64)), {})

    def test_source_rate_states_survive_primary_gap_but_not_mocap_invalidity(self):
        times = np.arange(9, dtype=np.int64)*8_333_333 + 1_000_000_000
        arrays = {"time_stamp/mocap_state": times, "mocap_state/segment": np.zeros(9, dtype=np.int64),
                  "time_stamp/head_state": times[[0,8]], "time_stamp/hand_state": times[[0,8]]}
        for group in ("head", "hand/left", "hand/right"):
            shape = (9,) if group == "head" else (9,2)
            arrays["mocap_state/"+group+"/pos"] = np.ones(shape+(3,))
            arrays["mocap_state/"+group+"/ori"] = np.tile([0.,0.,0.,1.], shape+(1,))
            arrays["mocap_state/"+group+"/valid"] = np.ones(shape, dtype=bool)
        data = {"base": int(times[0]), "arrays": arrays, "joints": ["wrist", "thumb4"]}
        # A secondary camera frame falls halfway through the missing CAM0 frame.
        result = pose(data, .0333335)
        self.assertEqual(len(result["hands"][0]["bones"]), 2)
        self.assertTrue(result["rigids"]["0"]["track"])
        arrays["mocap_state/segment"][5:] = 1
        self.assertEqual(len(pose(data, .0375)["hands"][0]["bones"]), 0)
        arrays["mocap_state/hand/left/valid"][4] = False
        self.assertEqual(len(pose(data, .0333335)["hands"][0]["bones"]), 0)
        self.assertEqual(len(pose(data, -.001)["hands"][0]["bones"]), 0)
        arrays["mocap_state/segment"][:] = 0
        arrays["time_stamp/mocap_state"][5:] += 100_000_000
        self.assertEqual(len(pose(data, .07)["hands"][1]["bones"]), 0)

    def test_microsecond_endpoint_snap_does_not_bridge_gap_or_extrapolate(self):
        times = np.array([1_000_000_000,1_066_666_667], dtype=np.int64)
        self.assertEqual(replay_query(times, np.array([1_000_003_000]))[0], times[0])
        self.assertEqual(replay_query(times, np.array([1_033_333_333]))[0], 1_033_333_333)
        self.assertEqual(replay_query(times, np.array([999_999_000]))[0], 999_999_000)
        self.assertEqual(replay_query(times, np.array([1_066_669_667]))[0], 1_066_669_667)
    def test_replay_uses_only_published_files_and_does_not_apply_offset_again(self):
        name = "CAMERA_HEAD_STEREO_FISHEYE_0"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)/"task"/"episode"
            (root/"rgb").mkdir(parents=True)
            (root/"source_manifest.json").write_text(json.dumps({"recording_metadata": {"session_uuid":"test"}}))
            with h5py.File(root/"episode.hdf5", "w") as f:
                ts = np.array([1_000_000_000, 1_033_333_333], dtype=np.int64)
                f["time_stamp/frame/"+name] = ts
                f["time_stamp/head_state"] = ts
                f["time_stamp/hand_state"] = ts
                f["meta_info/joint_names"] = np.array(["wrist", "thumb4"], dtype=h5py.string_dtype())
                f["head_state/pos"] = [[0,0,0],[0,0,0]]
                f["head_state/ori"] = [[0,0,0,1],[0,0,0,1]]
                f["head_state/valid"] = [True, True]
                for side in ("left", "right"):
                    f["hand_state/"+side+"/pos"] = [[[0,0,1],[.1,0,1]],[[0,0,1],[.2,0,1]]]
                    f["hand_state/"+side+"/ori"] = np.tile([0,0,0,1], (2,2,1))
                    f["hand_state/"+side+"/valid"] = [[True,False],[True,True]]
                f["camera_extrinsics/"+name] = np.tile(np.eye(4), (2,1,1))
                f["distorted_camera_intrinsics/"+name] = np.eye(3)
                f["camera_params/"+name+"/distortion_model"] = "equidistant"
                f["camera_params/"+name+"/distortion_coeffs"] = [.1,.2,.3,.4]
            writer = MjpegAviWriter(root/"rgb"/(name+".avi"), 2,2)
            for _ in range(2):
                writer.write(cv2.imencode(".jpg", np.zeros((2,2,3), np.uint8))[1].tobytes())
            writer.close()
            with patch.object(config, "EPISODES_DIR", directory), \
                    patch.object(episodes, "control_path", side_effect=AssertionError("hidden state read")):
                timeline = episodes.timeline("task", "episode")
                self.assertEqual(len(timeline["times"]), 2)
                first = list(episodes.frame_message("task", "episode", 0))[0]
                second = list(episodes.frame_message("task", "episode", timeline["times"][1]))[0]
                self.assertEqual(len(first["pose"]["hands"][0]["bones"]), 1)
                self.assertEqual(len(second["pose"]["hands"][0]["bones"]), 2)
                self.assertEqual(second["pose"]["hands"][0]["bones"][1]["p"], [200,0,1000])
                self.assertEqual(first["pose"]["projection"]["distortion"]["k4"], .4)
            with episodes.CACHE_LOCK:
                for camera in episodes.CACHE.pop(("task", "episode"))["cams"]:
                    camera["fh"].close()
