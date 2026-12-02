import copy
import io
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app import config, recorder, state
from app.rigids import display_only, recorded_markers
from app.sensors.mocap import MocapSource


class DisplayRigidTests(unittest.TestCase):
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
