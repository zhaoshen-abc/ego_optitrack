import unittest
from unittest.mock import PropertyMock, patch

from app.workload import wait_for_capture_idle, idle_batches
from app.recorder import Recorder


class WorkloadTests(unittest.TestCase):
    def test_source_parsing_yields_between_batches(self):
        with patch("app.workload.wait_for_capture_idle") as wait:
            self.assertEqual(list(idle_batches(range(513))), list(range(513)))
            self.assertEqual(wait.call_count, 3)

    def test_optional_work_waits_until_recording_finishes(self):
        with patch.object(Recorder, "recording", new_callable=PropertyMock, side_effect=[True, True, False]), \
                patch("app.workload.time.sleep") as sleep:
            wait_for_capture_idle()
            self.assertEqual(sleep.call_count, 2)
