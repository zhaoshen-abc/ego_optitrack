"""Persistent timestamp-shift state, independent of spatial handeye profiles."""
from pathlib import Path
import threading
import math
from . import config, state, util

LOCK = threading.RLock()


def current():
    with LOCK:
        path = Path(config.DATA_DIR)/"time_sync.json"
        saved = util.read_json(str(path), None)
        if saved is None:
            from . import handeye
            settings = config.load_settings()
            clock = (settings.get("delivery") or {}).get("mocap_clock") or {}
            old = handeye.active() or {}
            shift = float(clock["offset_ns"])/1e6 if "offset_ns" in clock else -float(old.get("offset_ms") or 0)
            if not math.isfinite(shift):
                raise ValueError("Time synchronization offset must be finite")
            saved = {"timestamp_offset_ms": shift, "source": "legacy clock migration",
                     "handeye_id_at_migration": old.get("id"), "updated_at": util.now_iso()}
            util.write_json(str(path), saved)
        if not math.isfinite(float(saved["timestamp_offset_ms"])):
            raise ValueError("Time synchronization offset must be finite")
        state.update(time_sync=dict(saved))
        return dict(saved)


def record(value, provenance):
    # The independent state is absolute, not an extra shift on the last recording.
    shift = float(value)
    if not math.isfinite(shift):
        raise ValueError("Time synchronization offset must be finite")
    with LOCK:
        previous = current()
        saved = {"timestamp_offset_ms": shift, "source": "manual replay alignment",
                 "updated_at": util.now_iso(), "previous_timestamp_offset_ms": previous["timestamp_offset_ms"],
                 "episode": provenance}
        util.write_json(str(Path(config.DATA_DIR)/"time_sync.json"), saved)
        state.update(time_sync=dict(saved))
        return dict(saved)
