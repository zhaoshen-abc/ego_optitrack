import json
from pathlib import Path
import tempfile
import unittest
import h5py
import numpy as np
from app.repair_camera_delivery import repair


class CameraRepairTests(unittest.TestCase):
    def test_recover_missing_camera_without_extrapolation_or_input_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            source, output = Path(directory)/"original.hdf5", Path(directory)/"new.hdf5"
            reference = "CAMERA_HEAD_STEREO_FISHEYE_0"
            camera = "CAMERA_HEAD_STEREO_FISHEYE_1"
            with h5py.File(source, "w") as f:
                t = np.array([0,33_000_000,66_000_000], dtype=np.int64)
                f["time_stamp/head_state"] = t
                f["time_stamp/frame/"+reference] = t
                f["time_stamp/frame/"+camera] = [0,33_000_000,66_000_000,99_000_000]
                f["head_state/pos"] = [[0,0,0],[1,0,0],[2,0,0]]
                f["head_state/ori"] = [[0,0,0,1]]*3
                f["head_state/valid"] = [True]*3
                matrices = np.tile(np.eye(4), (3,1,1)); matrices[:,0,3] = [0,1,2]
                f["camera_extrinsics/"+reference] = matrices
                factory = np.eye(4); factory[1,3] = .1
                f["cam2cam_extrinsic/"+camera] = factory
                f["meta_info/operator_info/hand_state"] = json.dumps({"max_gap_ms":50})
            original = source.read_bytes()
            result = repair(source, output)
            self.assertEqual(result["counts"][camera], {"total":4,"valid":3})
            self.assertEqual(source.read_bytes(), original)
            with h5py.File(output) as f:
                np.testing.assert_allclose(f["camera_extrinsics/"+camera][:3,:3,3], [[0,.1,0],[1,.1,0],[2,.1,0]])
                self.assertTrue(np.isnan(f["camera_extrinsics/"+camera][3]).all())
            with self.assertRaisesRegex(ValueError,"Already repaired"):
                repair(output, Path(directory)/"twice.hdf5")
