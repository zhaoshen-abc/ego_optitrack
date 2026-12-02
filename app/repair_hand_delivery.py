"""Versioned recovery of missing coordinates from retained camera-aligned skeleton JSON."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import zipfile
import h5py
import numpy as np
from .delivery import interpolate


def repair(source, archive, destination):
    source, archive, destination = map(Path, (source, archive, destination))
    if destination.exists():
        raise ValueError("Destination exists; original deliveries must not be overwritten")
    with zipfile.ZipFile(archive) as z:
        meta = json.loads(z.read("metadata.json"))
        joints = json.loads(z.read("hand_gt/left_hand_joints.json"))
        cameras = json.loads(z.read("rgb/frame_timestamps.json"))["cameras"]
        he = json.loads(z.read("calibration/handeye.json"))
        report = json.loads(z.read("processing_report.json"))
    cfg = report["config"]
    if cfg.get("mocap_clock"):
        raise ValueError("Custom mocap clock mapping cannot be reconstructed from derived JSON")
    if cfg.get("world_from_mocap") is not None or cfg.get("wrist_from_anatomical"):
        raise ValueError("Recovery requires original mocap world; transformed data needs explicit conversion")
    camera = next(c for c in cameras if c["camera"] == 0)
    with h5py.File(source, "r") as f:
        if f.attrs.get("hand_coordinate_repair"):
            raise ValueError("Correction already applied")
        identity = f["meta_info/trajectory_index"].asstr()[()]
        if identity != meta["session_uuid"]:
            raise ValueError("ZIP and HDF5 recording identities differ")
        names = f["meta_info/joint_names"].asstr()[...].tolist()
        normalized = ["wrist" if n.lower() == "lefthand" else n.lower() for n in joints["joint_names"]]
        if names != normalized:
            raise ValueError("Joint schemas differ")
        indices = f["provenance/source_frame_index/CAMERA_HEAD_STEREO_FISHEYE_0"][...]
        old_valid = f["hand_state/left/valid"][...]
        missing = ~old_valid.any(axis=0)
    # JSON is a nearest-mocap reconstruction on the original camera-relative clock.
    # It is not raw 120 Hz mocap and must not be represented as such.
    times = np.array([round(frame["t"]*1e9) for frame in joints["frames"]], dtype=np.int64)
    if np.any(np.diff(times) <= 0):
        raise ValueError("Non-increasing skeleton timestamps")
    target = np.array([round((camera["timestamps"][int(i)]["t"]+he["offset_ms"]/1000)*1e9) for i in indices], dtype=np.int64)
    p = np.array([[b["p"] for b in frame["joints"]] for frame in joints["frames"]])/1000
    q = np.array([[b["q"] for b in frame["joints"]] for frame in joints["frames"]])
    valid = np.isfinite(p).all(-1) & np.array([frame["valid"] for frame in joints["frames"]])[:,None]
    qnorm = np.linalg.norm(q, axis=-1)
    qvalid = valid & np.isfinite(q).all(-1) & (qnorm > .9) & (qnorm < 1.1)
    q = q / qnorm[...,None]
    pp, pv = interpolate(times, p, target, valid, 50_000_000)
    qq, qv = interpolate(times, q, target, qvalid, 50_000_000, quaternion=True)
    recovered = pv & missing[None,:]
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)
    with h5py.File(destination, "r+") as f:
        for key, values, mask in (("pos", pp, recovered), ("ori", qq, recovered & qv)):
            ds = f["hand_state/left/"+key]
            old = ds[...]; old[mask] = values[mask]; ds[...] = old
        for key, mask in (("valid", recovered), ("ori_valid", recovered & qv)):
            ds = f["hand_state/left/"+key]; ds[...] = ds[...] | mask
        f.create_dataset("hand_state/left/recovered_from_derived", data=recovered)
        f.attrs["hand_coordinate_repair"] = "derived-skeleton-v1"
        f.attrs["repair_source_h5_sha256"] = hashlib.sha256(source.read_bytes()).hexdigest()
        f.attrs["repair_source_zip_sha256"] = hashlib.sha256(archive.read_bytes()).hexdigest()
        f.attrs["repair_query_offset_ms"] = he["offset_ms"]
        f["hand_state/left/valid"].attrs["meaning"] = "usable coordinates; recovered points lack original per-point confidence"
    result = {"source_h5_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
              "source_zip_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
              "session_uuid": identity, "query_offset_ms": he["offset_ms"],
              "calibration_id": he.get("id"),
              "method": "derived JSON linear/SLERP at camera-relative t + query offset; no extrapolation, 50ms gap gate",
              "recovered_counts": {n:int(recovered[:,i].sum()) for i,n in enumerate(names) if missing[i]},
              "modified": ["hand_state/left/pos", "hand_state/left/ori", "hand_state/left/valid", "hand_state/left/ori_valid", "hand_state/left/recovered_from_derived"],
              "limitations": "Not raw mocap. Per-point confidence and tracking freshness unknown; JSON nearest-neighbor and host/device clock error remain. Not physical accuracy certification."}
    destination.with_suffix(".repair.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("source"); parser.add_argument("archive"); parser.add_argument("destination")
    args = parser.parse_args()
    print(json.dumps(repair(args.source, args.archive, args.destination), indent=2))
