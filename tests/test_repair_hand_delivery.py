import json
from pathlib import Path
import tempfile
import unittest
import zipfile
import h5py
import numpy as np
from app.repair_hand_delivery import repair


class HandRepairTests(unittest.TestCase):
    def test_versioned_recovery_preserves_existing_values_and_rejects_reapplication(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, archive, output = root/"original.hdf5", root/"source.zip", root/"new.hdf5"
            with h5py.File(source, "w") as f:
                f["meta_info/trajectory_index"] = "test"
                f["meta_info/joint_names"] = np.array(["wrist", "thumb4"], dtype=h5py.string_dtype())
                f["provenance/source_frame_index/CAMERA_HEAD_STEREO_FISHEYE_0"] = [0,1,2]
                f["hand_state/left/valid"] = [[True,False]]*3
                f["hand_state/left/ori_valid"] = [[True,False]]*3
                f["hand_state/left/pos"] = [[[1,2,3],[np.nan]*3]]*3
                f["hand_state/left/ori"] = [[[0,0,0,1],[np.nan]*4]]*3
            original = source.read_bytes()
            frames = [{"t": t, "valid": True, "joints": [
                {"p":[1000,2000,3000],"q":[0,0,0,1]},
                {"p":[100,200,300],"q":[0,0,0,1]}]} for t in [0,.033,.066]]
            with zipfile.ZipFile(archive, "w") as z:
                for key,value in {
                    "metadata.json":{"session_uuid":"test"},
                    "hand_gt/left_hand_joints.json":{"joint_names":["LeftHand","Thumb4"],"frames":frames},
                    "rgb/frame_timestamps.json":{"cameras":[{"camera":0,"timestamps":[{"t":t} for t in [0,.033,.066]]}]},
                    "calibration/handeye.json":{"offset_ms":0},
                    "processing_report.json":{"config":{}}}.items():
                    z.writestr(key,json.dumps(value))
            result = repair(source,archive,output)
            self.assertEqual(result["recovered_counts"], {"thumb4":3})
            self.assertEqual(source.read_bytes(), original)
            with h5py.File(output) as f:
                np.testing.assert_allclose(f["hand_state/left/pos"][:,1], [[.1,.2,.3]]*3)
                np.testing.assert_array_equal(f["hand_state/left/pos"][:,0], [[1,2,3]]*3)
            with self.assertRaisesRegex(ValueError,"already applied"):
                repair(output,archive,root/"twice.hdf5")
            with self.assertRaisesRegex(ValueError,"Destination exists"):
                repair(source,archive,output)
