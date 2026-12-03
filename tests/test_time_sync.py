import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import numpy as np
from app import config, time_sync, handeye
from app.delivery import load_mocap, configuration
from test_delivery import fixture


class TimeSyncTests(unittest.TestCase):
    def test_migration_is_once_and_spatial_selection_does_not_change_state(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(config, "DATA_DIR", directory), \
                patch.object(config, "load_settings", return_value={"delivery":{}}), \
                patch.object(handeye, "active", return_value={"id":"old", "offset_ms":45.2}) as active:
            self.assertEqual(time_sync.current()["timestamp_offset_ms"], -45.2)
            active.return_value = {"id":"new", "offset_ms":12}
            self.assertEqual(time_sync.current()["timestamp_offset_ms"], -45.2)
            time_sync.record(-30.2, {"episode":"test"})
            self.assertEqual(time_sync.current()["timestamp_offset_ms"], -30.2)
            stored = json.loads(Path(directory,"time_sync.json").read_text())
            self.assertEqual(stored["previous_timestamp_offset_ms"], -45.2)

    def test_recording_snapshot_wins_over_old_handeye_offset_once(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)/"session"
            fixture(root)
            he = json.loads((root/"calibration/handeye.json").read_text())
            he["offset_ms"] = 45.2
            (root/"calibration/handeye.json").write_text(json.dumps(he))
            meta = json.loads((root/"metadata.json").read_text())
            meta["time_sync"] = {"timestamp_offset_ms":-15}
            times, *_ = load_mocap(root, meta, configuration(), [])
            original = [json.loads(line)["ts_us"]*1000 for line in (root/"mocap/frames.jsonl").read_text().splitlines()]
            np.testing.assert_array_equal(times, np.array(original)-15_000_000)
