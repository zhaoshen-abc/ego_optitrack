import json
import tempfile
import unittest
from pathlib import Path

import h5py
import numpy as np

from app.recalibrate_delivery import update_h5


class RecalibrationTests(unittest.TestCase):
    def test_query_shift_masks_precision_and_repeat_guard(self):
        with tempfile.TemporaryDirectory() as directory:
            source, output = Path(directory)/"old.hdf5", Path(directory)/"new.hdf5"
            origin = 1796135596131848000
            times = np.array([0, 30, 60, 160, 190], dtype="int64") * 1000000 + origin
            identity = np.eye(4).tolist()
            cfg = {"camera_names": {str(i): "cam"+str(i) for i in range(4)}, "max_state_gap_ms": 50}
            sdk = {"cameras": {str(i): {"rot": np.eye(3).ravel().tolist(), "trans": [0,0,0]} for i in range(4)}}
            calibration = {"id": "he_new", "head_rigid_id": 0, "offset_ms": 45.200164003447924,
                "prior_export_offset_ms": 30.022, "existing_delivery_extra_offset_ms": 15.178164003447922,
                "T_head_cam0": identity, "cameras": {str(i): {"T_head_camera": identity} for i in range(4)}}
            with h5py.File(source, "w") as f:
                f["notes"] = json.dumps({})
                f["meta_info/operator_info/hand_state"] = json.dumps({"head_id": "0"})
                f["time_stamp/head_state"] = times
                f["head_state/pos"] = np.column_stack(((times-origin)/1e9, np.zeros((5,2))))
                f["head_state/ori"] = np.tile([0,0,0,1], (5,1))
                f["head_state/valid"] = [True,True,True,True,False]
                for i in range(4):
                    name = "cam"+str(i)
                    f["time_stamp/frame/"+name] = times + (i*1000000)
                    f["provenance/source_frame_index/"+name] = [4,5,6,7,8]
                    if i:
                        f["cam2cam_extrinsic/"+name] = identity
            report = update_h5(source, output, calibration, {"id": "he_old", "offset_ms": 30.022}, cfg, sdk)
            with h5py.File(output) as f:
                np.testing.assert_array_equal(f["head_state/valid"][:], [True,True,False,False,False])
                self.assertAlmostEqual(f["head_state/pos"][0,0], .015178164003447922, places=14)
                self.assertAlmostEqual(f["camera_extrinsics/cam1"][0,0,3], .016178164003447922, places=14)
                np.testing.assert_array_equal(f["time_stamp/head_state"][:], times)
            self.assertTrue(report["unchanged_datasets_verified"])
            with self.assertRaises(FileExistsError):
                update_h5(source, output, calibration, {"id": "he_old", "offset_ms": 30.022}, cfg, sdk)
            with self.assertRaisesRegex(ValueError, "Already recalibrated"):
                update_h5(output, Path(directory)/"twice.hdf5", calibration, {"id": "he_old", "offset_ms": 30.022}, cfg, sdk)
