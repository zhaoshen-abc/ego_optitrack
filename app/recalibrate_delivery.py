"""Version an existing delivery using a full-precision hand-eye JSON.

Run: python -m app.recalibrate_delivery SOURCE --calibration JSON --out NEW_DIRECTORY
Original files, timestamps, AVI and source-frame provenance are never modified.
"""
import argparse
import hashlib
import json
import shutil
from pathlib import Path

import h5py
import numpy as np

from .delivery import interpolate, qmatrix
from .handeye import _parse


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def update_h5(source, output, calibration, old, cfg, sdk):
    delta_ms = calibration["offset_ms"] - old["offset_ms"]
    if not np.isclose(delta_ms, calibration["existing_delivery_extra_offset_ms"], atol=1e-12, rtol=0):
        raise ValueError("Extra offset disagrees with calibration provenance")
    delta_ms = calibration["existing_delivery_extra_offset_ms"]
    if calibration["prior_export_offset_ms"] != old["offset_ms"]:
        raise ValueError("Old delivery offset mismatch")
    with h5py.File(source, "r") as f:
        notes = json.loads(f["notes"][()])
        if "recalibration" in notes:
            raise ValueError("Already recalibrated: refuse repeated query correction")
        head_id = json.loads(f["meta_info/operator_info/hand_state"][()])["head_id"]
        if int(head_id) != calibration["head_rigid_id"]:
            raise ValueError("Head rigid ID mismatch")
        absolute = f["time_stamp/head_state"][:]
        if absolute.dtype != np.dtype("int64") or np.any(np.diff(absolute) <= 0):
            raise ValueError("Expected strictly increasing int64 nanoseconds")
        origin = int(absolute[0])
        times = absolute - origin
        pos, ori = f["head_state/pos"][:], f["head_state/ori"][:]
        valid = np.isfinite(pos).all(axis=1) & np.isfinite(ori).all(axis=1)
        norms = np.linalg.norm(ori, axis=1)
        valid &= np.isclose(norms, 1, atol=1e-5)
        if "head_state/valid" in f:
            valid &= f["head_state/valid"][:]
        gap = int(cfg["max_state_gap_ms"] * 1e6)
        # Subtract integer origin before float conversion: preserve sub-ms query precision.
        def sample(target):
            query = (target - origin).astype(float) + delta_ms * 1e6
            p, pv = interpolate(times, pos, query, valid, gap)
            q, qv = interpolate(times, ori, query, valid, gap, quaternion=True)
            ok = pv & qv
            p[~ok], q[~ok] = np.nan, np.nan
            return p, q, ok
        p, q, ok = sample(absolute)
        arrays = {"head_state/pos": p, "head_state/ori": q, "head_state/valid": ok}
        invalid = {"head_state": np.flatnonzero(~ok).tolist()}
        primary = cfg["camera_names"]["0"]
        names = list(f["time_stamp/frame"])
        if set(names) != set(cfg["camera_names"].values()):
            raise ValueError("Camera naming mismatch")
        for index, name in cfg["camera_names"].items():
            if "provenance/source_frame_index/" + name not in f:
                raise ValueError("Missing original AVI source-frame provenance")
            factory = np.eye(4)
            rigid = sdk["cameras"][index]
            factory[:3, :3] = np.asarray(rigid["rot"]).reshape(3, 3)
            factory[:3, 3] = np.asarray(rigid["trans"]) / 1000
            stored = np.eye(4) if name == primary else f["cam2cam_extrinsic/" + name][:]
            if not np.allclose(stored, factory, atol=1e-10, rtol=0):
                raise ValueError("Factory transform direction/unit mismatch: " + name)
            head_camera = np.asarray(calibration["T_head_cam0"]) @ stored
            if not np.allclose(head_camera, calibration["cameras"][index]["T_head_camera"], atol=1e-6, rtol=0):
                raise ValueError("Candidate four-camera transform mismatch: " + name)
            cp, cq, supported = sample(f["time_stamp/frame/" + name][:])
            mats = np.tile(np.eye(4), (len(cp), 1, 1))
            mats[:, :3, :3], mats[:, :3, 3] = qmatrix(cq), cp
            mats = mats @ head_camera
            mats[~supported] = np.nan
            arrays["camera_extrinsics/" + name] = mats
            arrays["provenance/camera_extrinsics_valid/" + name] = supported
            invalid[name] = np.flatnonzero(~supported).tolist()
    report = {"old_calibration_id": old["id"], "new_calibration_id": calibration["id"],
              "old_offset_ms": old["offset_ms"], "full_query_offset_ms": calibration["offset_ms"],
              "extra_query_offset_ms": delta_ms, "source_h5_sha256": sha256(source),
              "head_formula": "H_new(t) = interpolate(H_old, t + extra_query_offset)",
              "camera_formula": "H_old(t_i + extra_query_offset) @ T_head_cam0_new @ T_cam0_cam_i",
              "quaternion_order": "xyzw", "invalid_indices": invalid, "cropped_rows": [],
              "modified_datasets": list(arrays) + ["notes"], "timestamps_and_source_indices_preserved": True,
              "hands": "Unchanged: original raw clock/tracking provenance unavailable for independent verification",
              "avi_lookup": "Use provenance/source_frame_index, not H5 row number; AVI unchanged"}
    # Exclusive creation protects both original and previously generated versions.
    with open(source, "rb") as src, open(output, "xb") as dst:
        shutil.copyfileobj(src, dst)
    with h5py.File(output, "r+") as f:
        for name, values in arrays.items():
            if name in f:
                f[name][:] = values
            else:
                parent, leaf = name.rsplit("/", 1)
                f.require_group(parent).create_dataset(leaf, data=values)
        notes["recalibration"] = report
        del f["notes"]
        f["notes"] = json.dumps(notes, ensure_ascii=False)
    # Compare every untouched dataset, including video links, IMU and factory extrinsics.
    with h5py.File(source, "r") as src, h5py.File(output, "r") as dst:
        def check(name, obj):
            if isinstance(obj, h5py.Dataset) and name not in report["modified_datasets"]:
                a, b = obj[()], dst[name][()]
                equal = np.array_equal(a, b, equal_nan=True) if obj.dtype.kind in "fc" else np.array_equal(a, b)
                if not equal:
                    raise ValueError("Unexpected dataset modification: " + name)
        src.visititems(check)
    report["output_h5_sha256"] = sha256(output)
    report["unchanged_datasets_verified"] = True
    return report


def build(source, calibration_path, output):
    source, output = Path(source).resolve(), Path(output).resolve()
    if output == source or source in output.parents:
        raise ValueError("Output must be a separate new version directory")
    calibration = _parse(Path(calibration_path).read_text(encoding="utf-8"))
    old = _parse((source / "calibration/handeye.json").read_text(encoding="utf-8"))
    cfg = read_json(source / "delivery_config.json")
    processing = read_json(source / "processing_report.json")
    if cfg.get("primary_camera") != 0 or cfg.get("mocap_clock") or cfg.get("camera_clock"):
        raise ValueError("Unsupported clock/reference mapping")
    if cfg.get("world_from_mocap") or cfg.get("head_from_anatomical"):
        raise ValueError("Expected untransformed head-ring world poses")
    if int(processing["head_rigid_id"]) != calibration["head_rigid_id"]:
        raise ValueError("Processing report head ID mismatch")
    sdk = read_json(source / "calibration/camera_extrinsic.json")
    if sdk["reference"] != "cam0" or "mm" not in sdk["note"] or "source→cam0" not in sdk["note"]:
        raise ValueError("SDK direction/units not verified")
    h5s = list(source.rglob("*.hdf5"))
    if not h5s:
        raise ValueError("No delivery H5 found")
    hashes = {str(p.relative_to(source)): sha256(p) for p in source.rglob("*") if p.is_file()}
    shutil.copytree(source, output)
    reports = []
    for h5 in h5s:
        out = output / h5.relative_to(source)
        out.unlink()  # Only the freshly copied output, never the input.
        reports.append(update_h5(h5, out, calibration, old, cfg, sdk))
    shutil.copyfile(calibration_path, output / "calibration/handeye.json")
    R = np.asarray(calibration["T_head_cam0"])[:3, :3]
    report = {"schema": "ego-delivery-recalibration-v1", "source_directory": str(source),
              "input_sha256": hashes, "calibration_sha256": sha256(calibration_path),
              "episodes": reports, "physical_accuracy_certified": False,
              "held_out": calibration["held_out"], "limits": calibration["limits"] + [
                  "Visual baseline: 4.29 mm / 0.776 deg; VIO: 8.42 mm / 1.007 deg, 241 held-out frames.",
                  "VIO segment offset maximum spread approximately 0.567 ms; independent gyro stability failed.",
                  "Original 120 Hz mocap and tracking validity unavailable; not physical accuracy certification."],
              "transform_validation": {"det_R": float(np.linalg.det(R)),
                  "orthogonality_error": float(np.max(np.abs(R.T @ R - np.eye(3)))),
                  "inverse_error": float(np.max(np.abs(np.asarray(calibration["T_head_cam0"]) @
                      np.asarray(calibration["T_cam0_head"]) - np.eye(4))))}}
    processing["recalibration"] = report
    processing["validation_requires_recheck"] = "New validity masks must be honored; original structural validation is historical"
    (output / "processing_report.json").write_text(json.dumps(processing, ensure_ascii=False, indent=2), encoding="utf-8")
    (output / "recalibration_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    shutil.copyfile(__file__, output / "recalibrate_delivery.py")
    for name, digest in hashes.items():
        if sha256(source / name) != digest:
            raise ValueError("Original input changed: " + name)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--calibration", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    report = build(args.source, args.calibration, args.out)
    print(json.dumps({"output": str(args.out), "episodes": report["episodes"]}, indent=2))


if __name__ == "__main__":
    main()
