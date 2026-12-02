import ctypes as C
import unittest
import threading
from unittest.mock import MagicMock, patch

from app.sensors.camera import CameraSource, CamEncoder
from app import config


class CameraTests(unittest.TestCase):
    def test_preview_throttle_never_throttles_recording(self):
        recorder = MagicMock(capturing=True)
        with patch("app.sensors.camera.RECORDER", recorder), \
                patch("app.sensors.camera.Hub.clients", [object()]), \
                patch("app.sensors.camera.time.monotonic", side_effect=[1., 1.01, 1.3]):
            encoder = CamEncoder(0)
            for fid in range(3):
                encoder.submit(b"\xff\xd8raw", fid, fid, float(fid))
            self.assertEqual(recorder.enqueue_sample.call_count, 3)
            self.assertEqual(len(encoder.queue), 1)
            self.assertEqual(encoder.queue[0][1], 2)

    def test_preview_lock_contention_does_not_block_sdk_submission(self):
        recorder = MagicMock(capturing=True)
        lock = threading.Lock()
        lock.acquire()
        with patch("app.sensors.camera.RECORDER", recorder), patch("app.sensors.camera.Hub.lock", lock):
            encoder = CamEncoder(0)
            encoder.submit(b"\xff\xd8raw", 1, 1, 1.)
            self.assertFalse(encoder.queue)
            recorder.enqueue_sample.assert_called_once()
        lock.release()

    def test_raw_recording_does_not_wait_for_preview(self):
        recorder = MagicMock()
        with patch("app.sensors.camera.RECORDER", recorder), \
                patch("app.sensors.camera.encode_jpeg") as encode, \
                patch("app.sensors.camera.Hub.clients", []):
            encoder = CamEncoder(0)
            raw = b"\xff\xd8raw"
            encoder.submit(raw, 10, 200, 3.0)
            recorder.enqueue_sample.assert_called_once_with("camera", 0, raw, None, 10, 200, 3.0)
            encode.assert_not_called()
            self.assertFalse(encoder.queue)

    def test_sdk_frames_are_released_when_handler_fails(self):
        source = CameraSource()
        cam = MagicMock()
        cam._err.side_effect = lambda: C.c_void_p()
        cam.frameset_count.return_value = 1
        cam.frameset_at.return_value = 20
        cam.frame_type.return_value = config.CAMERAS[0][1]
        with patch.object(source, "_handle_video", side_effect=RuntimeError("bad frame")):
            with self.assertRaisesRegex(RuntimeError, "bad frame"):
                source._consume_frameset(cam, 10, [], 0, {})
        self.assertEqual([call.args[0] for call in cam.del_frame.call_args_list], [20, 10])
