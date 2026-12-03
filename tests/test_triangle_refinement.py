import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import cv2
import h5py
import numpy as np

HAS_SCIPY = importlib.util.find_spec("scipy") is not None
if HAS_SCIPY:
    from scipy.spatial.transform import Rotation
    from app import triangle_refinement as tr


def synthetic_record(static=False, applied_shift=-30):
    r = tr.Recording.__new__(tr.Recording)
    r.root = Path("synthetic")
    r.applied_shift_ms = applied_shift
    r.ct = np.linspace(.2, 12.2, 360)
    raw = np.arange(0, 12.5, .005)
    r.ht = raw + applied_shift / 1000
    r.tt = r.ht.copy()
    r.hp = np.column_stack((.15*np.sin(1.2*raw), .1*np.cos(.7*raw), .08*np.sin(.4*raw)))
    angles = np.column_stack((.18*np.sin(.8*raw), .2*np.cos(1.1*raw), .25*np.sin(.6*raw)))
    if static:
        r.hp[:] = 0
        angles[:] = 0
    r.hq = Rotation.from_rotvec(angles).as_quat()
    r.hv = np.ones(len(raw), bool)
    r.hs = np.zeros(len(raw), int)
    r.ts = r.hs.copy()
    r.mp = np.tile([[-.15, -.1, 1.5], [.18, -.1, 1.5], [.02, .17, 1.5]], (len(raw), 1, 1))
    r.mv = np.ones((len(raw), 3), bool)
    r.max_gap = .05
    r.K = np.array([[420., 0, 320], [0, 420., 240], [0, 0, 1]])
    r.D = np.array([.08, -.01, .003, -.00005])
    r.width, r.height = 640, 480
    return r


def observations(r, matrix, offset, noise=0):
    uv, valid = r.project(np.arange(len(r.ct)), matrix, offset)
    assert valid.all()
    uv += np.random.default_rng(13).normal(0, noise, uv.shape)
    return np.column_stack((np.repeat(np.arange(len(r.ct)), 3), np.tile(np.arange(3), len(r.ct)), uv.reshape(-1, 2)))


@unittest.skipUnless(HAS_SCIPY, "Optional refinement requires scipy")
class TriangleRefinementTests(unittest.TestCase):
    def test_initial_requires_offset_and_checks_inverse(self):
        with self.assertRaisesRegex(ValueError, "offset_ms"):
            tr.initial_calibration({"T_head_cam0": np.eye(4).tolist()})
        bad = np.eye(4)
        bad[0, 3] = .1
        with self.assertRaisesRegex(ValueError, "not inverses"):
            tr.initial_calibration(dict(T_head_cam0=np.eye(4).tolist(), T_cam0_head=bad.tolist(), offset_ms=0))
        matrix, offset = tr.initial_calibration(dict(T_cam0_head=bad.tolist(), offset_ms=0))
        np.testing.assert_allclose(matrix, np.linalg.inv(bad))
        self.assertEqual(offset, 0)
        bad[0, 0] = -1
        with self.assertRaisesRegex(ValueError, "SO"):
            tr.rigid_matrix(bad)

    def test_window_checks_internal_invalidity_gap_and_segment(self):
        times = np.arange(10)*.01
        valid = np.ones(10, bool)
        seg = np.zeros(10)
        self.assertTrue(tr.covered_window(times, valid, seg, np.array([.045]), .025, .05)[0])
        valid[4] = False
        self.assertFalse(tr.covered_window(times, valid, seg, np.array([.045]), .025, .05)[0])
        valid[:] = True
        seg[4:] = 1
        self.assertFalse(tr.covered_window(times, valid, seg, np.array([.045]), .025, .05)[0])
        self.assertFalse(tr.covered_window(times, valid, None, np.array([-.01]), .025, .05)[0])
        self.assertFalse(tr.covered_window(np.array([0., .1]), np.ones(2, bool), None, np.array([.05]), .01, .05)[0])

    def test_delivered_shift_does_not_change_raw_query_offset(self):
        a, b = synthetic_record(applied_shift=-30), synthetic_record(applied_shift=-45.2)
        ua, va = a.project([40, 100, 200], np.eye(4), 26)
        ub, vb = b.project([40, 100, 200], np.eye(4), 26)
        np.testing.assert_allclose(ua, ub, atol=1e-10)
        np.testing.assert_array_equal(va, vb)

    def test_detector_center_and_rejections(self):
        config = tr.RefinementConfig()
        image = np.full((100, 100), 20, np.uint8)
        cv2.circle(image, (53, 48), 4, 240, -1)
        result = tr.detect_ball(image, np.array([50., 50.]), config)
        self.assertIsNotNone(result)
        np.testing.assert_allclose(result["xy"], [53, 48], atol=.3)
        self.assertIsNone(tr.detect_ball(image, np.array([2., 2.]), config))
        self.assertIsNone(tr.detect_ball(np.zeros_like(image), np.array([50., 50.]), config))
        image[:] = 20
        cv2.circle(image, (43, 50), 4, 240, -1)
        cv2.circle(image, (57, 50), 4, 240, -1)
        self.assertIsNone(tr.detect_ball(image, np.array([50., 50.]), config))
        image[:] = 20
        cv2.line(image, (40, 50), (60, 50), 240, 2)
        self.assertIsNone(tr.detect_ball(image, np.array([50., 50.]), config))

    def test_joint_fit_recovers_known_transform_and_clock(self):
        r = synthetic_record()
        truth = np.eye(4)
        truth[:3, :3] = Rotation.from_rotvec([.005, -.01, .007]).as_matrix()
        truth[:3, 3] = [.01, -.02, .005]
        obs = observations(r, truth, 15, noise=.03)
        config = tr.RefinementConfig()
        result, report = tr.fit_observations([r], [obs], np.eye(4), 35, config)
        self.assertEqual(report["status"], "passed", report)
        self.assertEqual(report["jacobian_rank"], 7)
        matrix, offset = result
        self.assertAlmostEqual(offset, 15, delta=.2)
        np.testing.assert_allclose(matrix[:3, 3], truth[:3, 3], atol=.0005)
        angle = (Rotation.from_matrix(matrix[:3, :3]).inv()*Rotation.from_matrix(truth[:3, :3])).magnitude()
        self.assertLess(np.rad2deg(angle), .03)
        train, test = tr.split_observations([r], [obs], config)
        self.assertFalse(set(train[0][:, 0]) & set(test[0][:, 0]))
        # Held-out corruption cannot influence the fitted parameters.
        corrupted = obs.copy()
        corrupted[np.isin(obs[:, 0], test[0][:, 0]), 2:] += 20
        other, review = tr.fit_observations([r], [corrupted], np.eye(4), 35, config)
        np.testing.assert_allclose(other[0], matrix)
        self.assertAlmostEqual(other[1], offset)
        self.assertEqual(review["status"], "needs_review")
        self.assertIn("heldout_error_too_large", review["reasons"])

    def test_static_motion_and_insufficient_data_do_not_pass(self):
        r = synthetic_record(static=True)
        obs = observations(r, np.eye(4), 15)
        _, report = tr.fit_observations([r], [obs], np.eye(4), 35, tr.RefinementConfig())
        self.assertIn("insufficient_observability", report["reasons"])
        self.assertNotEqual(report["status"], "passed")
        candidate, report = tr.fit_observations([r], [obs[:6]], np.eye(4), 35, tr.RefinementConfig())
        self.assertIsNone(candidate)
        self.assertEqual(report["status"], "failed")

    def test_multiple_recordings_with_different_export_shifts(self):
        a = synthetic_record(applied_shift=-30)
        b = synthetic_record(applied_shift=-45.2)
        a.root, b.root = Path("a"), Path("b")
        matrix = np.eye(4)
        matrix[:3, 3] = [.01, -.02, .005]
        obs = [observations(r, matrix, 15, .03) for r in (a, b)]
        candidate, report = tr.fit_observations([a, b], obs, np.eye(4), 35, tr.RefinementConfig())
        self.assertEqual(report["status"], "passed", report)
        self.assertAlmostEqual(candidate[1], 15, delta=.2)
        self.assertLess(report["independent_offset_spread_ms"], .01)

    def test_recording_loader_without_hand_datasets_and_unknown_clock(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "record.hdf5"
            absolute = np.arange(5, dtype=np.int64)*10_000_000 + 1_700_000_000_000_000_000
            prefix = "camera_params/" + tr.CAMERA + "/"
            with h5py.File(path, "w") as f:
                f["time_stamp/frame/" + tr.CAMERA] = absolute[1:4]
                f["time_stamp/mocap_state"] = absolute
                f["mocap_state/head/pos"] = np.zeros((5, 3))
                f["mocap_state/head/ori"] = np.tile([0, 0, 0, 1.], (5, 1))
                f["mocap_state/head/valid"] = np.ones(5, bool)
                f["distorted_camera_intrinsics/" + tr.CAMERA] = [[420, 0, 320], [0, 420, 240], [0, 0, 1]]
                f[prefix + "distortion_model"] = "equidistant"
                f[prefix + "distortion_coeffs"] = np.zeros(4)
                f[prefix + "width"], f[prefix + "height"] = 640, 480
            with self.assertRaisesRegex(ValueError, "Unknown applied"):
                tr.Recording(root)
            with h5py.File(path, "r+") as f:
                f.attrs["mocap_timestamp_offset_ms"] = -30
            payload = dict(schema="triangle-iron-pose-v1", position_unit="mm", quaternion_order="xyzw",
                           samples=[dict(timestamp_ns=int(t), rigid_id="8", tracking_valid=True,
                                         position=[0, 0, 1500], orientation=[0, 0, 0, 1],
                                         markers=[[-100, 0, 1500], [100, 0, 1500], [0, 100, 1500]]) for t in absolute])
            tr.write_json(root / "triangle_iron_pose.json", payload)
            (root / (tr.CAMERA + ".avi")).touch()
            r = tr.Recording(root)
            self.assertEqual(r.triangle_id, "8")
            self.assertEqual(r.applied_shift_ms, -30)
            np.testing.assert_allclose(r.ht, [-.01, 0, .01, .02, .03])
            np.testing.assert_allclose(r.tt, [-.04, -.03, -.02, -.01, 0])
            payload["samples"] += [dict(s, rigid_id="9") for s in payload["samples"]]
            tr.write_json(root / "triangle_iron_pose.json", payload)
            with self.assertRaisesRegex(ValueError, "specify triangle_id"):
                tr.Recording(root)
            self.assertEqual(tr.Recording(root, "9").triangle_id, "9")
            payload["mocap_clock_mapping_at_export"] = {"scale_ppm": 1}
            tr.write_json(root / "triangle_iron_pose.json", payload)
            with self.assertRaisesRegex(ValueError, "clock drift"):
                tr.Recording(root, "9")

    def test_api_failure_output_and_input_safety(self):
        initial = dict(T_head_cam0=np.eye(4).tolist(), offset_ms=0)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "input"
            root.mkdir()
            with self.assertRaisesRegex(ValueError, "outside"):
                tr.refine([root], initial, root / "out")
            output = Path(directory) / "out"
            with self.assertRaisesRegex(ValueError, "exactly one"):
                tr.refine([root], initial, output)
            self.assertTrue((output / "failure.json").exists())
            self.assertFalse((output / "refined_calibration.json").exists())
            with self.assertRaises(FileExistsError):
                tr.refine([root], initial, output)
            self.assertEqual(list(root.iterdir()), [])

    def test_api_writes_import_artifact_only_on_pass(self):
        initial = dict(T_head_cam0=np.eye(4).tolist(), offset_ms=35)
        r = synthetic_record()
        r.inputs = []
        r.triangle_id = "8"
        truth = np.eye(4)
        truth[:3, 3] = [.01, -.02, .005]
        obs = observations(r, truth, 15, .02)
        def fake_collect(record, matrix, offset, config, output):
            output.mkdir()
            return obs, dict(record=str(record.root))
        with tempfile.TemporaryDirectory() as directory, patch.object(tr, "Recording", return_value=r), patch.object(tr, "collect", side_effect=fake_collect):
            output = Path(directory) / "pass"
            report = tr.refine([Path(directory) / "input"], initial, output)
            self.assertEqual(report["status"], "passed")
            payload = tr.read_json(output / "refined_calibration.json")
            from app.handeye import _parse
            parsed = _parse(json.dumps(payload))
            self.assertEqual(parsed["offset_ms"], payload["offset_ms"])
            self.assertFalse(payload["activated"])
            self.assertTrue(payload["recommended_for_import"])
            self.assertAlmostEqual(payload["offset_ms"], 15, delta=.2)
            self.assertAlmostEqual(payload["delivered_query_offsets"][0]["query_offset_ms"], -15, delta=.2)
            with patch.object(tr, "fit_observations", return_value=((truth, 15.), dict(status="needs_review", reasons=["test"]))):
                other = Path(directory) / "review"
                tr.refine([Path(directory) / "input"], initial, other)
                self.assertTrue((other / "candidate_calibration.json").exists())
                self.assertFalse((other / "refined_calibration.json").exists())


if __name__ == "__main__":
    unittest.main()
