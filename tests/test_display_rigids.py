import copy
import io
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app import config, recorder, state
from app.rigids import display_only, recorded_markers
from app.sensors.mocap import MocapSource


class DisplayRigidTests(unittest.TestCase):
    def test_optional_triangle_export_preserves_missing_tracking_and_source_indices(self):
        from app.delivery import export_triangle_iron
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root/"mocap").mkdir()
            path = root/"mocap/frames.jsonl"
            rows = [{"frame": i, "ts_us": i*1000} for i in range(3)]
            path.write_text("\n".join(json.dumps(row) for row in rows))
            self.assertEqual(export_triangle_iron(root, root, 0, 3, {}), 0)
            self.assertFalse((root/"triangle_iron_pose.json").exists())
            rows[1]["triangle_iron"] = {"7": {"track": False}}
            path.write_text("\n".join(json.dumps(row) for row in rows))
            self.assertEqual(export_triangle_iron(root, root, 1, 2, {"offset_ns": 123}), 1)
            payload = json.loads((root/"triangle_iron_pose.json").read_text())
            sample = payload["samples"][0]
            self.assertEqual(sample["source_row_index"], 1)
            self.assertEqual(sample["timestamp_ns"], 1000000)
            self.assertFalse(sample["tracking_valid"])
            self.assertIsNone(sample["position"])
            self.assertEqual(payload["mocap_clock_mapping_at_export"], {"offset_ns": 123})

    def test_explicit_asset_marker_ids_override_encoded_id_assumption(self):
        source = MocapSource()
        source._apply_assets({"rigidBodies": [{"Id":8,"Name":"三角铁","MarkerIds":[101,205,309]}]})
        body = SimpleNamespace(Id=8,IsTrack=True,qx=0,qy=0,qz=0,qw=1,X=1,Y=2,Z=3)
        raw = SimpleNamespace(rigidBodys=[body], markers=[
            SimpleNamespace(Id=mid,X=x,Y=2,Z=3) for mid,x in [(309,3),(101,1),(205,2)]])
        rigid = source._rigid_map(raw)["8"]
        self.assertEqual(rigid["markers"],[[1,2,3],[2,2,3],[3,2,3]])
        self.assertEqual(rigid["marker_ids"],[101,205,309])
        self.assertEqual(recorded_markers(source._markers(raw), {"8"}, set(rigid["marker_ids"])), [])

    def test_rigid_owned_markers_and_untracked_individual_point(self):
        source = MocapSource()
        source.rigids,source.names=[8],{8:"三角铁"}
        body = SimpleNamespace(Id=8,IsTrack=True,qx=0,qy=0,qz=0,qw=1,X=1,Y=2,Z=3,
            Markers=[SimpleNamespace(Id=mid,X=1,Y=2,Z=3,IsTrack=mid!=2) for mid in (1,2,3)])
        rigid = source._rigid_map(SimpleNamespace(rigidBodys=[body],markers=[]))["8"]
        self.assertEqual(rigid["markers"],[[1,2,3],None,[1,2,3]])
        self.assertEqual(rigid["marker_source"],"rigid-owned-markers")

    def test_explicit_owner_and_missing_association_diagnostics(self):
        source = MocapSource()
        source.rigids,source.names=[8],{8:"三角铁"}
        body = SimpleNamespace(Id=8,IsTrack=True,qx=0,qy=0,qz=0,qw=1,X=1,Y=2,Z=3)
        raw = SimpleNamespace(rigidBodys=[body],markers=[
            SimpleNamespace(Id=501,RigidBodyId=8,MarkerIndex=2,X=10,Y=20,Z=30)])
        rigid=source._rigid_map(raw)["8"]
        self.assertEqual(rigid["markers"],[None,None,[10,20,30]])
        self.assertEqual(rigid["marker_source"],"explicit-owner")
        rigid=source._rigid_map(SimpleNamespace(rigidBodys=[body],markers=[SimpleNamespace(Id=123,X=1,Y=2,Z=3)]))["8"]
        self.assertTrue(rigid["track"])
        self.assertNotIn("markers",rigid)
        self.assertEqual(rigid["marker_diagnostics"]["source"],"unassociated")
        self.assertEqual(rigid["marker_diagnostics"]["raw_ids"],[123])

    def test_matching_and_marker_scope(self):
        self.assertTrue(display_only(" 三角铁 "))
        self.assertFalse(display_only("三角铁工装2"))
        markers = [[20700,1,2,3], [20702,4,5,6], [20000,7,8,9], [17,1,2,3]]
        self.assertEqual(recorded_markers(markers, {"7"}), markers[2:])

    def test_live_pose_keeps_helper_but_recording_excludes_it(self):
        source = MocapSource()
        source.rigids, source.names = [0, 7], {0: "head", 7: "三角铁"}
        bodies = [SimpleNamespace(Id=i, IsTrack=True, qx=0,qy=0,qz=0,qw=1,X=1,Y=2,Z=3) for i in (0,7)]
        markers = [SimpleNamespace(Id=i,X=1,Y=2,Z=3) for i in (20000,20700,20701,20702)]
        raw = SimpleNamespace(rigidBodys=bodies, markers=markers)
        live = source._rigid_map(raw)
        self.assertTrue(live["7"]["display_only"])
        self.assertEqual(live["7"]["name"], "三角铁")
        self.assertEqual(len(live["7"]["markers"]), 3)
        before = copy.deepcopy(live)
        r = recorder.Recorder()
        r.mode = "recording"
        r.start_host = 1.0
        r.mocap_fh = io.StringIO()
        frame = {"frame":1,"host":2,"ts_us":2000000,"rigids":live,
                 "markers":source._markers(raw),"hands":[{"name":"leftHand"}]}
        r.add_mocap(frame, source.names)
        written = json.loads(r.mocap_fh.getvalue())
        self.assertNotIn("7", written["rigids"])
        self.assertEqual(written["triangle_iron"]["7"]["p"], live["7"]["p"])
        self.assertEqual(written["triangle_iron"]["7"]["markers"], live["7"]["markers"])
        self.assertEqual(written["rigids"]["0"], {"p":[1,2,3],"q":[0,0,0,1],"track":True,"markers":[[1,2,3],None,None]})
        self.assertEqual(written["markers"], [[20000,1,2,3]])
        self.assertEqual(written["hands"],frame["hands"])
        self.assertEqual(live,before,"Filtering must not mutate the live projection data")
        r.mode = "idle"

    def test_tagged_helper_is_excluded_even_without_asset_names(self):
        r = recorder.Recorder()
        r.mode = "recording"; r.start_host = 1; r.mocap_fh = io.StringIO()
        r.add_mocap({"frame":1,"host":2,"ts_us":2000000,"rigids":{"9":{"name":"三角铁","track":False}}}, {})
        self.assertEqual(json.loads(r.mocap_fh.getvalue())["rigids"], {})
        r.mode = "idle"

    def test_helper_cannot_be_bound_as_recorded_role(self):
        r = recorder.Recorder()
        settings = dict(config.DEFAULT_SETTINGS, left_hand_rigid=7)
        with patch("app.handeye.active_id", return_value=None), \
                patch.object(config,"load_settings",return_value=settings), \
                patch.object(state,"get_state",return_value={"rigids":[{"id":7,"name":"三角铁"}]}):
            with self.assertRaisesRegex(ValueError,"三角铁"):
                r.start({"name":"task"},"operator","subject","device")
        self.assertEqual(r.mode,"idle")
