"""Yield optional disk/CPU work while the collector is recording."""
import time


def wait_for_capture_idle():
    from .recorder import RECORDER
    while RECORDER.recording:
        time.sleep(0.1)


def idle_batches(items, batch_size=256):
    """Cooperatively pause CPU-heavy source parsing between bounded batches."""
    for index, item in enumerate(items):
        if index % batch_size == 0:
            wait_for_capture_idle()
        yield item
