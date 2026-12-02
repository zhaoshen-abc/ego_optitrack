import csv
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

import cv2
import h5py
import numpy as np

from app.avi import MjpegAviWriter
from app.delivery import (clock_ns, configuration, convert_pose, convert_session,
                          imu_samples, interpolate, matrixq, qmatrix)
from app.validation import validate_episode


def fixture(root):
    for name in ("rgb", "mocap", "calibration"):
        (root/name).mkdir(parents=True)
    epoch = 1795082899000000
    def js(name, value):
        (root/name).write_text(json.dumps(value), encoding="utf-8")
    js("metadata.json", {"session_id": "session_000001", "data_status": "recorded",
                         "task_name": "test", "rigid_roles": {"head": 4},
                         "rigid_names": {"0": "head"}, "fps": {"video": 30}})
    js("calibration/camera_calibration.json", {"cameras": [{"camera": 0,
        "intrinsic": {"width": 64, "height": 48, "fx": 30, "fy": 31, "cx": 30, "cy": 23},
        "distortion": {"model": "kannala_brandt4", "k1": 0, "k2": 0, "k3": 0, "k4": 0}}]})
    js("calibration/handeye.json", {"T_head_cam0": np.eye(4).tolist(), "offset_ms": 0})
    js("calibration/camera_extrinsic.json", {"cameras": {"0": {"rot": np.eye(3).ravel().tolist(), "trans": [0,0,0]}}})
    times = [epoch+i*33333 for i in range(10)]
    writer = MjpegAviWriter(str(root/"rgb/cam0.avi"), 64, 48)
    for i in range(10):
        _, jpeg = cv2.imencode(".jpg", np.full((48,64,3), i*20, np.uint8))
        writer.write(jpeg.tobytes())
    writer.close()
    js("rgb/cam0.idx.json", {"data_offset": writer.movi_data_offset, "entries": writer.entries})
    js("rgb/frame_timestamps.json", {"cameras": [{"camera": 0,
        "timestamps": [{"ts_us": t, "t": (t-epoch)/1e6} for t in times]}]})
    rows = []
    for i in range(42):
        hands = []
        for side in ("Left", "Right"):
            bones = [{"id": j, "name": n, "p": [i+j, 100, 1000], "q": [0,0,0,1], "confidence": 1}
                     for j,n in enumerate([side+"Hand", "Thumb1", "Thumb4"])]
            if side == "Left" and 15 <= i <= 20:
                bones[1]["confidence"] = 0
            hands.append({"name": side+"Hand", "track": True, "bones": bones})
        rows.append({"frame": i, "t": i/120, "ts_us": epoch+round(i*1e6/120),
                     "rigids": {"0": {"p": [i,0,1000], "q": [0,0,0,1], "track": True}}, "hands": hands})
    (root/"mocap/frames.jsonl").write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    imu = []
    for i in range(345):
        for kind, delay in (("accel", 0), ("gyro", 300)):
            imu.append({"kind": kind, "ts_us": epoch+i*1000+delay, "x": i, "y": 2, "z": 3})
    (root/"mocap/imu.jsonl").write_text("\n".join(json.dumps(r) for r in imu), encoding="utf-8")
    return times


class NumericalTests(unittest.TestCase):
    def test_epoch_precision(self):
        np.testing.assert_array_equal(clock_ns([1795082899000001,1795082899000002]),
                                      [1795082899000001000,1795082899000002000])

    def test_no_extrapolation_and_gap(self):
        values, valid = interpolate(np.array([0,10,100]), [[0,0,0],[10,0,0],[100,0,0]],
                                    [-1,0,5,10,50,100,101], [True,True,True], 20)
        np.testing.assert_array_equal(valid, [False,True,True,True,False,True,False])
        np.testing.assert_allclose(values[2], [5,0,0])
        self.assertTrue(np.isnan(values[4]).all())

    def test_invalid_and_segments(self):
        _, valid = interpolate([0,10,20], [[0,0,0]]*3, [5,10,15], [True,False,True], 30)
        self.assertFalse(valid.any())
        _, valid = interpolate([0,10], [[0,0,0]]*2, [5], [True,True], 30, segments=[0,1])
        self.assertFalse(valid[0])

    def test_shortest_arc_slerp(self):
        q, valid = interpolate([0,10], [[0,0,0,1],[0,0,0,-1]], [5], [True,True], 20, True)
        self.assertTrue(valid[0]); np.testing.assert_allclose(q[0], [0,0,0,1])
        q, _ = interpolate([0,10], [[0,0,0,1],[0,0,1,0]], [5], [True,True], 20, True)
        np.testing.assert_allclose(q[0], [0,0,2**-.5,2**-.5])

    def test_rotation_and_local_offset(self):
        world = np.eye(4); world[:3,:3] = [[0,-1,0],[1,0,0],[0,0,1]]
        np.testing.assert_allclose(qmatrix(matrixq(world[:3,:3])), world[:3,:3], atol=1e-12)
        local = np.eye(4); local[0,3] = .1
        p,q = convert_pose(np.array([[1.,0,0]]), np.array([[0.,0,0,1]]), world, local)
        np.testing.assert_allclose(p, [[0,1.1,0]], atol=1e-12)

    def test_imu_intersection_only(self):
        rows = [{"kind": k, "ts_us": t, "x": t, "y": 2, "z": 3}
                for k,ts in (("accel", [0,10,20]), ("gyro", [-1,5,15,25])) for t in ts]
        ts,a,g,report = imu_samples(rows, configuration({"max_imu_gap_ms": 1}))
        np.testing.assert_array_equal(ts, [5000,15000])
        np.testing.assert_allclose(a[:,0], [5,15])
        self.assertEqual(report["discarded_target_rows"], 2)

    def test_imu_invalid_point_not_bridged(self):
        rows = [{"kind": k, "ts_us": t, "x": float("nan") if k=="accel" and t==10 else t, "y": 0, "z": 0}
                for k,ts in (("accel", [0,10,20,30]), ("gyro", [0,5,10,15,20,25,30])) for t in ts]
        ts,_,_,report = imu_samples(rows, configuration({"max_imu_gap_ms": 1}))
        np.testing.assert_array_equal(ts, [0,20000,25000,30000])
        self.assertEqual(report["valid_intervals_ns"], [[0,0],[20000,30000]])


class ConversionTests(unittest.TestCase):
    def test_failed_compaction_retains_original_capture(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)/"episode_000001"; fixture(root)
            original = (root/"rgb/cam0.avi").read_bytes()
            with self.assertRaises(ValueError):
                convert_session(root, root, {"unified_directory": True, "compact_directory": True, "strict": True})
            self.assertEqual((root/"rgb/cam0.avi").read_bytes(), original)
            self.assertTrue((root/"mocap/imu.jsonl").is_file())
            self.assertFalse(list(root.parent.glob("*.raw-backup")))

    def test_compact_payload_matches_reference_and_retains_replay_state(self):
        from app.layout import state_root
        from app import episodes, config
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)/"episodes"/"task"/"episode_000001_20261202T113459_ego-4b-01"
            fixture(root)
            original = (root/"rgb/cam0.avi").read_bytes()
            with patch.object(config, "EPISODES_DIR", str(root.parent.parent)), patch.object(config, "ensure_dirs"):
                convert_session(root, root, {"unified_directory": True, "compact_directory": True})
                names = {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()}
                self.assertEqual(names, {root.name+".hdf5", "images_manifest.json", "source_manifest.json",
                                        "validation_report.json", "imu/IMU_HEAD_0.csv",
                                        "rgb/CAMERA_HEAD_STEREO_FISHEYE_0.avi"})
                self.assertEqual((root/"rgb/CAMERA_HEAD_STEREO_FISHEYE_0.avi").read_bytes(), original)
                self.assertTrue(episodes.exists("task", root.name))
                self.assertTrue(episodes.timeline("task", root.name)["times"])
                message = episodes.frame_message("task", root.name, 0)
                self.assertIsNotNone(message)
                self.assertFalse((root/"mocap").exists())
                self.assertTrue(state_root(root).is_dir())
                episodes.delete_episode("task", root.name)
                self.assertFalse(root.exists())
                self.assertFalse(state_root(root).exists())

    def test_unified_preserves_raw_video_and_invalid_ranges(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)/"episode_000001"; times = fixture(root)
            video = (root/"rgb/cam0.avi").read_bytes()
            rows = [json.loads(line) for line in (root/"mocap/frames.jsonl").read_text().splitlines()]
            for row in rows[10:20]:
                row["rigids"]["0"]["track"] = False
            (root/"mocap/frames.jsonl").write_text("\n".join(json.dumps(row) for row in rows))
            cfg = {"unified_directory": True, "preserve_recording": True, "video_format": "avi"}
            report = convert_session(root, root, cfg)
            self.assertEqual(len(report["episodes"]), 1)
            self.assertEqual(report["selected_primary_frames"], 10)
            self.assertEqual((root/"rgb/cam0.avi").read_bytes(), video)
            self.assertFalse(list(root.glob("episode_*/")))
            with h5py.File(root/"episode_data.hdf5") as f:
                np.testing.assert_array_equal(f["time_stamp/head_state"][:], np.array(times)*1000)
                self.assertFalse(f["head_state/valid"][:].all())
                self.assertFalse(f["provenance/imu_support_valid"][0])
                name = "CAMERA_HEAD_STEREO_FISHEYE_0"
                poses = f["camera_extrinsics/"+name][:]
                supported = f["provenance/camera_extrinsics_valid/"+name][:]
                self.assertEqual(poses.shape, (10,4,4))
                self.assertTrue(supported.any())
                self.assertFalse(supported.all())
                self.assertTrue(np.isnan(poses[~supported]).all())
                self.assertTrue(np.isfinite(poses[supported]).all())
            self.assertFalse(validate_episode(root)["errors"])
            convert_session(root, root, cfg)
            self.assertEqual((root/"rgb/cam0.avi").read_bytes(), video)

    def test_complete_conversion_and_source_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)/"session"; times = fixture(root)
            before = {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
                      for p in root.rglob("*") if p.is_file()}
            output = Path(directory)/"delivery"
            report = convert_session(root, output, {"image_width": 32, "preserve_recording": False,
                                                    "video_format": "images", "undistorted_images": True})
            self.assertFalse(report["strict_compliant"])
            self.assertEqual(len(report["episodes"]), 1)
            ep = output/"episode_0000"
            with h5py.File(ep/"episode_0000.hdf5") as f:
                n = int(f["meta_info/num_frames"][()])
                self.assertEqual(n, 9)  # first image precedes the gyro overlap
                self.assertEqual(f["hand_state/left/pos"].shape, (n,3,3))
                valid = f["hand_state/left/valid"][:]
                pos = f["hand_state/left/pos"][:]
                self.assertTrue(np.isnan(pos[~valid]).all())
                self.assertTrue(valid[:,1].all())
                self.assertFalse(f["hand_state/left/confidence_valid"][:,1].all())
                np.testing.assert_array_equal(f["time_stamp/head_state"][:], np.array(times[1:])*1000)
                source_ts = f["time_stamp/mocap_state"][:]
                self.assertGreater(len(source_ts), n)
                self.assertTrue((np.diff(source_ts) < 9_000_000).all())
                indices = f["mocap_state/source_row_index"][:]
                raw = [json.loads(line) for line in (root/"mocap/frames.jsonl").read_text().splitlines()]
                np.testing.assert_array_equal(source_ts, [raw[i]["ts_us"]*1000 for i in indices])
                self.assertEqual(f["mocap_state/hand/left/pos"].shape, (len(source_ts),3,3))
                self.assertEqual(f["mocap_state"].attrs["quaternion_order"], "xyzw")
                name = f["meta_info/frame_name"].asstr()[0]
                k = f["camera_intrinsics/"+name][:]
                self.assertEqual(k[0,0], k[1,1]); self.assertEqual(k[0,2], 15.5)
                self.assertEqual(len(f["frame/"+name]), n)
                cap = cv2.VideoCapture(str(ep/f["video_link/"+name].asstr()[()]))
                self.assertEqual(int(cap.get(cv2.CAP_PROP_FRAME_COUNT)), n); cap.release()
            with open(ep/"imu/IMU_HEAD_0.csv", newline="") as file:
                rows = list(csv.reader(file))
                self.assertEqual(len(rows[0]), 7)
                ts = [int(row[0]) for row in rows[1:]]
                self.assertTrue(all(a<b for a,b in zip(ts,ts[1:])))
            after = {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
                     for p in root.rglob("*") if p.is_file()}
            self.assertEqual(before, after)
            with self.assertRaises(FileExistsError):
                convert_session(root, output)

    def test_atomic_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)/"session"; fixture(root)
            output = Path(directory)/"delivery"
            with self.assertRaises(ValueError):
                convert_session(root, output, {"strict": True, "images": False})
            self.assertFalse(output.exists())
            self.assertFalse(list(Path(directory).glob("delivery.staging-*")))

    def test_single_session_zip(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)/"session"; fixture(root)
            archive = Path(directory)/"session.zip"
            with zipfile.ZipFile(archive, "w") as z:
                for file in root.rglob("*"):
                    if file.is_file():
                        z.write(file, "session/"+str(file.relative_to(root)))
            report = convert_session(archive, Path(directory)/"delivery", {"images": False})
            self.assertEqual(report["source"], str(archive))
            self.assertIn("!/rgb/", next(iter(report["episodes"][0]["cameras"].values()))["source_video"])

    def test_validation_detects_corrupt_mask(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)/"session"; fixture(root)
            output = Path(directory)/"delivery"
            convert_session(root, output, {"images": False})
            ep = output/"episode_0000"
            with h5py.File(ep/"episode_0000.hdf5", "r+") as f:
                f["hand_state/left/pos"][0,0] = [np.nan]*3
            self.assertIn("Hand position/mask mismatch", validate_episode(ep)["errors"])


if __name__ == "__main__":
    unittest.main()
