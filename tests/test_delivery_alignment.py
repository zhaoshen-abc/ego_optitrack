import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import unittest
import h5py
import numpy as np
from unittest.mock import patch
from app.delivery import convert_session, configuration
from app.delivery_alignment import correct, offset_ns
from app.delivery_replay import load, pose
from app import config, episodes, tos_upload, util, time_sync
from app.layout import control_path
from test_delivery import fixture


class AlignmentTests(unittest.TestCase):
    def make_delivery(self, directory):
        source = Path(directory)/"source"
        fixture(source)
        rgb = json.loads((source/"rgb/frame_timestamps.json").read_text())
        calib = json.loads((source/"calibration/camera_calibration.json").read_text())
        ext = json.loads((source/"calibration/camera_extrinsic.json").read_text())
        for i in (1,2,3):
            rgb["cameras"].append(dict(rgb["cameras"][0], camera=i))
            calib["cameras"].append(dict(calib["cameras"][0], camera=i))
            ext["cameras"][str(i)] = {"rot": np.eye(3).ravel().tolist(), "trans": [i*50,0,0]}
            shutil.copyfile(source/"rgb/cam0.avi", source/("rgb/cam%d.avi" % i))
        for name, value in (("rgb/frame_timestamps.json", rgb), ("calibration/camera_calibration.json", calib),
                            ("calibration/camera_extrinsic.json", ext)):
            (source/name).write_text(json.dumps(value))
        convert_session(source, Path(directory)/"out", {"video_format": "avi", "preserve_recording": True})
        return Path(directory)/"out/episode_0000"

    def test_offset_bounds(self):
        for invalid in (-501, 501, float("nan"), float("inf"), True, None, "bad"):
            with self.assertRaises(ValueError): offset_ns(invalid)
        self.assertEqual(offset_ns(-500), -500_000_000)

    def test_confirmation_invalidates_checkpoint_and_blocks_active_upload(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(config, "DATA_DIR", directory):
            root = self.make_delivery(directory)
            _, data = load(root)
            with patch.object(config, "EPISODES_DIR", directory), patch.object(config, "ensure_dirs"), \
                    patch.object(episodes, "exists", return_value=True), \
                    patch.object(tos_upload, "_ACTIVE", {str(root.resolve())}):
                checkpoint = control_path(root, "tos_upload.json")
                util.write_json(str(checkpoint), {"state":"completed"})
                with self.assertRaisesRegex(RuntimeError, "正在上传"):
                    episodes.confirm_alignment("out", "episode_0000", 15, data["revision"])
                self.assertTrue(checkpoint.exists())
            with patch.object(config, "EPISODES_DIR", directory), patch.object(config, "ensure_dirs"), \
                    patch.object(episodes, "exists", return_value=True):
                time_sync.record(123, {"episode":"another"})
                result = episodes.confirm_alignment("out", "episode_0000", 15, data["revision"])
                self.assertEqual(result["total_ms"], 15)
                self.assertEqual(result["time_sync"]["timestamp_offset_ms"], 15)
                self.assertEqual(time_sync.current()["timestamp_offset_ms"], 15)
                self.assertEqual(json.loads(checkpoint.read_text())["state"], "needs_upload")
                self.assertEqual(json.loads((root/"source_manifest.json").read_text())["manual_alignment"]["delta_ms"], 15)
                unchanged = Path(data["hdf5_path"]).read_bytes()
                time_sync.record(77, {"episode":"another"})
                recorded = episodes.confirm_alignment("out", "episode_0000", 0, result["revision"])
                self.assertEqual(recorded["time_sync"]["timestamp_offset_ms"], 15)
                self.assertEqual(recorded["report"]["modified_datasets"], [])
                self.assertEqual(Path(data["hdf5_path"]).read_bytes(), unchanged)

    def test_preview_matches_saved_states_and_all_camera_poses(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.make_delivery(directory)
            _, old = load(root)
            hdf = Path(old["hdf5_path"])
            original = hdf.read_bytes()
            names = configuration()["camera_names"]
            previews = {i: pose(old, .133332, names[str(i)], 15) for i in range(4)}
            report, validation = correct(root, 15, old["revision"], Path(directory)/"backups")
            self.assertFalse(validation["errors"])
            self.assertEqual(Path(report["backup"]).read_bytes(), original)
            self.assertEqual(report["source_sha256"], hashlib.sha256(original).hexdigest())
            _, new = load(root)
            np.testing.assert_array_equal(new["arrays"]["time_stamp/mocap_state"], old["arrays"]["time_stamp/mocap_state"]+15_000_000)
            for key, value in old["arrays"].items():
                if key.startswith(("time_stamp/frame/", "cam2cam_extrinsic/")):
                    np.testing.assert_array_equal(new["arrays"][key], value)
            self.assertFalse(new["arrays"]["head_state/valid"][0])
            for i in range(4):
                saved = pose(new, .133332, names[str(i)])
                np.testing.assert_allclose(saved["hands"][0]["bones"][0]["p"], previews[i]["hands"][0]["bones"][0]["p"])
                np.testing.assert_allclose(saved["projection"]["world_camera"]["p"], previews[i]["projection"]["world_camera"]["p"])
            with self.assertRaisesRegex(ValueError, "changed"):
                correct(root, 15, old["revision"], Path(directory)/"backups")
            self.assertEqual(new["alignment_total_ms"], 15)
            # Large correction can invalidate every image; stored rigid offsets allow undo.
            correct(root, 500, new["revision"], Path(directory)/"backups")
            _, shifted = load(root)
            self.assertFalse(shifted["arrays"]["head_state/valid"].any())
            correct(root, -500, shifted["revision"], Path(directory)/"backups")
            _, undone = load(root)
            np.testing.assert_array_equal(undone["arrays"]["time_stamp/mocap_state"], new["arrays"]["time_stamp/mocap_state"])

    def test_failed_validation_keeps_original(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.make_delivery(directory)
            _, data = load(root)
            original = Path(data["hdf5_path"]).read_bytes()
            with patch("app.validation.validate_episode", return_value={"errors": ["bad"]}):
                with self.assertRaisesRegex(ValueError, "validation"):
                    correct(root, -15, data["revision"], Path(directory)/"backups")
            self.assertEqual(Path(data["hdf5_path"]).read_bytes(), original)

    def test_legacy_promotes_samples_without_claiming_raw_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.make_delivery(directory)
            _, data = load(root)
            with h5py.File(data["hdf5_path"], "r+") as f:
                del f["mocap_state"]
                del f["time_stamp/mocap_state"]
            _, data = load(root)
            report, validation = correct(root, -15, data["revision"], Path(directory)/"backups")
            self.assertFalse(validation["errors"])
            self.assertTrue(report["legacy_promoted"])
            _, new = load(root)
            np.testing.assert_array_equal(new["arrays"]["time_stamp/mocap_state"], data["arrays"]["time_stamp/head_state"]-15_000_000)
