"""Recover omitted camera trajectories from the published head and cam0 poses."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import h5py
import numpy as np
from .delivery import interpolate, qmatrix, transform


def repair(source, output):
    source, output = Path(source), Path(output)
    if output.exists():
        raise ValueError("Destination exists; originals must not be overwritten")
    reference = "CAMERA_HEAD_STEREO_FISHEYE_0"
    with h5py.File(source, "r") as f:
        if "camera_trajectory_repair" in f.attrs:
            raise ValueError("Already repaired")
        missing = [n for n in f["time_stamp/frame"] if "camera_extrinsics/"+n not in f]
        if not missing:
            raise ValueError("No omitted camera trajectories")
        absolute = f["time_stamp/head_state"][:]
        if not np.array_equal(absolute, f["time_stamp/frame/"+reference][:]):
            raise ValueError("Reference camera and head clocks differ")
        times = absolute - int(absolute[0])
        if np.any(np.diff(times) <= 0):
            raise ValueError("Non-increasing head timestamps")
        p, q = f["head_state/pos"][:], f["head_state/ori"][:]
        valid = f["head_state/valid"][:].astype(bool)
        valid &= np.isfinite(p).all(-1) & np.isfinite(q).all(-1)
        valid &= np.isclose(np.linalg.norm(q, axis=-1), 1, atol=1e-5)
        h = np.tile(np.eye(4), (len(p),1,1))
        h[:,:3,:3], h[:,:3,3] = qmatrix(q), p
        c = f["camera_extrinsics/"+reference][:]
        supported = valid & np.isfinite(c).all((1,2))
        if not supported.any():
            raise ValueError("No paired reference head/camera poses")
        offsets = np.linalg.inv(h[supported]) @ c[supported]
        head_camera = transform(offsets[0], "inferred head-to-reference-camera")
        spread = float(np.max(np.abs(offsets-head_camera)))
        if spread > 1e-7:
            raise ValueError("Reference head/camera transform is not constant; cannot safely recover")
        info = json.loads(f["meta_info/operator_info/hand_state"].asstr()[()])
        gap = round(float(info["max_gap_ms"])*1e6)
        arrays = {}
        counts, invalid = {}, {}
        for name in missing:
            factory = transform(f["cam2cam_extrinsic/"+name][:], name)
            target = f["time_stamp/frame/"+name][:] - int(absolute[0])
            pp, pv = interpolate(times, p, target, valid, gap)
            qq, qv = interpolate(times, q, target, valid, gap, quaternion=True)
            ok = pv & qv
            world_head = np.tile(np.eye(4), (len(target),1,1))
            world_head[:,:3,:3], world_head[:,:3,3] = qmatrix(qq), pp
            trajectory = world_head @ head_camera @ factory
            trajectory[~ok] = np.nan
            for m in trajectory[ok]:
                transform(m, name)
            arrays[name] = (trajectory, ok)
            counts[name] = {"total": len(ok), "valid": int(ok.sum())}
            invalid[name] = np.flatnonzero(~ok).tolist()
    report = {"source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
              "formula": "T_world_camera_i(t_i) = interpolate(H_head, t_i) @ T_head_cam0 @ T_cam0_camera_i",
              "time_correction": "none; input HDF5 is already time-corrected",
              "head_cam0": head_camera.tolist(), "constant_transform_max_abs_error": spread,
              "max_gap_ms": gap/1e6, "counts": counts, "invalid_rows": invalid,
              "limitations": "Reconstructed from exported head samples, not raw 120Hz mocap; no extrapolation or bridging unsupported gaps. Not physical calibration certification."}
    output.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, output)
    with h5py.File(output, "r+") as f:
        for name, (trajectory, valid) in arrays.items():
            f.create_dataset("camera_extrinsics/"+name, data=trajectory)
            f.create_dataset("provenance/camera_extrinsics_valid/"+name, data=valid)
        f.attrs["camera_trajectory_repair"] = json.dumps(report)
    output.with_suffix(".repair.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("source"); parser.add_argument("output")
    args = parser.parse_args()
    print(json.dumps(repair(args.source, args.output), indent=2))
