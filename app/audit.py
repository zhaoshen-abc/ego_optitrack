"""Read-only audit of original session directories and single-session ZIPs.

Repeated poses are diagnostic evidence, not proof of tracking loss: a stationary
hand can legitimately repeat. Never convert these diagnostics into valid masks.
"""
import argparse
from collections import Counter
import json
import math
from pathlib import Path
import zipfile


class SessionSource:
    def __init__(self, path):
        self.path = Path(path)
        self.archive = None
        self.prefix = ""

    def __enter__(self):
        if self.path.is_file():
            self.archive = zipfile.ZipFile(self.path)
            metas = [n for n in self.archive.namelist()
                     if n.endswith("/metadata.json") or n == "metadata.json"]
            if len(metas) != 1:
                self.archive.close()
                raise ValueError("Expected exactly one session in ZIP")
            self.prefix = metas[0][:-len("metadata.json")]
        return self

    def __exit__(self, *args):
        if self.archive:
            self.archive.close()

    def open(self, name):
        if self.archive:
            return self.archive.open(self.prefix + name)
        return (self.path / name).open("rb")

    def read_json(self, name, default=None):
        try:
            with self.open(name) as f:
                return json.load(f)
        except (FileNotFoundError, KeyError):
            return default

    def rows(self, name):
        try:
            f = self.open(name)
        except (FileNotFoundError, KeyError):
            return
        with f:
            for number, line in enumerate(f, 1):
                if line.strip():
                    try:
                        yield json.loads(line)
                    except ValueError as error:
                        raise ValueError("%s:%d: %s" % (name, number, error))


def finite_vector(value, size):
    return (isinstance(value, list) and len(value) == size
            and all(isinstance(x, (int, float)) and not isinstance(x, bool)
                    and math.isfinite(x) for x in value))


def timestamp_summary(values):
    diffs = [b - a for a, b in zip(values, values[1:])]
    positive = sorted(x for x in diffs if x > 0)
    return {
        "count": len(values), "first_us": values[0] if values else None,
        "last_us": values[-1] if values else None,
        "duplicates": sum(x == 0 for x in diffs),
        "backwards": sum(x < 0 for x in diffs),
        "median_interval_us": positive[len(positive) // 2] if positive else None,
        "max_interval_us": max(positive) if positive else None,
        "observed_hz": ((len(values) - 1) * 1e6 / (values[-1] - values[0])
                        if len(values) > 1 and values[-1] > values[0] else None),
    }


class HandStats:
    def __init__(self):
        self.count = self.changes = self.run = self.longest = 0
        self.previous = None
        self.run_start = self.longest_seconds = 0.0
        self.names = Counter()
        self.low = [math.inf] * 3
        self.high = [-math.inf] * 3
        self.invalid_positions = self.invalid_orientations = 0
        self.confidence_present = self.confidence_missing = 0
        self.zero_confidence = 0
        self.root_names = Counter()

    def add(self, hand, t):
        bones = hand.get("bones") or []
        self.count += 1
        self.names[tuple((b.get("id"), b.get("name")) for b in bones)] += 1
        signature = tuple((b.get("id"), b.get("name"),
                           tuple(b.get("p") or []), tuple(b.get("q") or []))
                          for b in bones)
        if signature == self.previous:
            self.run += 1
        else:
            self.changes += int(self.previous is not None)
            self.run = 1
            self.run_start = t
        self.longest = max(self.longest, self.run)
        self.longest_seconds = max(self.longest_seconds, t - self.run_start)
        self.previous = signature
        if bones:
            self.root_names[bones[0].get("name")] += 1
            pos = bones[0].get("p")
            if finite_vector(pos, 3):
                self.low = [min(a, b) for a, b in zip(self.low, pos)]
                self.high = [max(a, b) for a, b in zip(self.high, pos)]
        for bone in bones:
            self.invalid_positions += not finite_vector(bone.get("p"), 3)
            q = bone.get("q")
            self.invalid_orientations += (not finite_vector(q, 4)
                                         or abs(sum(x*x for x in q) - 1) > .002001)
            if "confidence" in bone:
                self.confidence_present += 1
                self.zero_confidence += bone["confidence"] == 0
            else:
                self.confidence_missing += 1

    def result(self):
        return {
            "frames_with_hand": self.count,
            "pose_changes": self.changes,
            "longest_exact_repeat_frames": self.longest,
            "longest_exact_repeat_seconds": self.longest_seconds,
            "root_names": dict(self.root_names),
            "root_range_mm": [b-a for a, b in zip(self.low, self.high)]
            if all(math.isfinite(x) for x in self.low + self.high) else None,
            "joint_layouts": [{"count": count, "joints": list(layout)}
                              for layout, count in self.names.items()],
            "invalid_positions": self.invalid_positions,
            "invalid_orientations": self.invalid_orientations,
            "confidence_present": self.confidence_present,
            "confidence_missing": self.confidence_missing,
            "zero_confidence": self.zero_confidence,
        }


def audit(path):
    with SessionSource(path) as source:
        meta = source.read_json("metadata.json")
        hands, tracked, mocap_ts = {}, Counter(), []
        for row in source.rows("mocap/frames.jsonl"):
            mocap_ts.append(row["ts_us"])
            for rid, rigid in (row.get("rigids") or {}).items():
                if rigid.get("track") and finite_vector(rigid.get("p"), 3):
                    tracked[rid] += 1
            for hand in row.get("hands") or []:
                if hand.get("bones"):
                    key = str(hand.get("name") or hand.get("key"))
                    hands.setdefault(key, HandStats()).add(hand, row["t"])
        imu = {"accel": [], "gyro": []}
        invalid_imu = 0
        for row in source.rows("mocap/imu.jsonl"):
            imu.setdefault(row["kind"], []).append(row["ts_us"])
            invalid_imu += not finite_vector([row.get(k) for k in ("x", "y", "z")], 3)
        accel, gyro = set(imu["accel"]), set(imu["gyro"])
        rgb = source.read_json("rgb/frame_timestamps.json", {})
        cameras = {}
        for camera in rgb.get("cameras", []):
            ts = [f["ts_us"] for f in camera.get("timestamps", [])]
            idx = source.read_json("rgb/cam%d.idx.json" % camera["camera"], {})
            summary = timestamp_summary(ts)
            summary["index_entries"] = len(idx.get("entries", []))
            cameras[str(camera["camera"])] = summary
        calibration = {}
        for name in ("camera_calibration", "camera_extrinsic", "handeye",
                     "camera_intrinsic", "extrinsic_transform"):
            value = source.read_json("calibration/%s.json" % name)
            calibration[name] = value
        bound_head = str((meta.get("rigid_roles") or {}).get("head"))
        warnings = []
        if not tracked.get(bound_head):
            warnings.append("Bound head rigid has no tracked samples; do not silently select another rigid")
        if not accel or not gyro:
            warnings.append("Missing required IMU stream")
        elif accel != gyro:
            warnings.append("Independent/unmatched accel and gyro timestamps; no interpolated CSV pairing")
        if any(s.changes == 0 for s in hands.values()):
            warnings.append("At least one complete hand pose repeats for the entire session; verify source freshness")
        if not calibration["handeye"]:
            warnings.append("No recording-time handeye.json snapshot")
        return {
            "source": str(path), "session_id": meta.get("session_id"),
            "task_name": meta.get("task_name"), "duration_seconds": meta.get("duration"),
            "rigid_roles": meta.get("rigid_roles"), "rigid_names": meta.get("rigid_names"),
            "tracked_rigid_frames": dict(tracked), "mocap": timestamp_summary(mocap_ts),
            "hands": {k: s.result() for k, s in hands.items()},
            "cameras": cameras,
            "imu": {"streams": {k: timestamp_summary(v) for k, v in imu.items()},
                    "exact_timestamp_pairs": len(accel & gyro),
                    "unpaired_accel": len(accel - gyro), "unpaired_gyro": len(gyro - accel),
                    "invalid_measurements": invalid_imu},
            "calibration": calibration, "warnings": warnings,
            "strict_delivery_validated": False,
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="+", type=Path)
    args = parser.parse_args()
    reports = [audit(path) for path in args.paths]
    print(json.dumps(reports, ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
