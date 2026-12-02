"""Yield optional disk/CPU work while the collector is recording."""
import time


def wait_for_capture_idle():
    from .recorder import RECORDER
    while RECORDER.recording:
        time.sleep(0.1)
