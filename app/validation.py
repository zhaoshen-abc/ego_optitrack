"""Validate generated local artifacts, separately from strict delivery acceptance."""
import argparse
import csv
import json
from pathlib import Path

from .delivery import CSV_COLUMNS, libraries, transform


def validate_episode(directory, hdf5_path=None):
    np, h5py = libraries()
    directory = Path(directory)
    files = [Path(hdf5_path)] if hdf5_path is not None else list(directory.glob("episode_*.hdf5"))
    errors, warnings = [], []
    if len(files) != 1:
        return {"errors": ["Expected one HDF5 per episode directory"], "warnings": [],
                "structural_validation_passed": False, "strict_compliant": False}

    def check(ok, message):
        if not ok:
            errors.append(message)

    def timestamps(array, message):
        check(array.dtype == np.dtype("int64") and array.ndim == 1
              and np.all(np.diff(array) > 0), message)

    with h5py.File(files[0], "r") as f:
        required = ("meta_info/num_frames", "meta_info/frame_name", "meta_info/joint_names",
                    "meta_info/joint_links", "meta_info/instruction_sub_camera",
                    "head_state/pos", "head_state/ori", "time_stamp/head_state", "time_stamp/hand_state")
        missing = [name for name in required if name not in f]
        if missing:
            return {"errors": ["Missing " + name for name in missing], "warnings": [],
                    "structural_validation_passed": False, "strict_compliant": False}
        n = int(f["meta_info/num_frames"][()])
        names = f["meta_info/frame_name"].asstr()[:].tolist()
        main = f["meta_info/instruction_sub_camera"].asstr()[()]
        check(main in names, "Primary camera absent from frame_name")
        if "time_stamp/frame/"+main not in f:
            errors.append("Primary camera timestamps missing")
            primary = np.array([], np.int64)
        else:
            primary = f["time_stamp/frame/"+main][:]
        check(len(primary) == n and n > 0, "Primary frame count mismatch")
        timestamps(primary, "Invalid primary timestamps")
        for key in ("head_state", "hand_state"):
            ts = f["time_stamp/"+key][:]
            check(np.array_equal(ts, primary) and ts.dtype == np.int64, key+" timestamp mismatch")
        hp, hq = f["head_state/pos"][:], f["head_state/ori"][:]
        valid = f["head_state/valid"][:] if "head_state/valid" in f else np.ones(n, dtype=bool)
        check(valid.shape == (n,) and valid.dtype == np.bool_, "Invalid head validity mask")
        check(hp.shape == (n,3) and hp.dtype == np.float64 and np.isfinite(hp[valid]).all()
              and np.isnan(hp[~valid]).all(), "Invalid head position")
        check(hq.shape == (n,4) and hq.dtype == np.float64 and np.isfinite(hq[valid]).all()
              and np.isnan(hq[~valid]).all()
              and np.all(np.abs(np.linalg.norm(hq[valid],axis=-1)-1) <= .001), "Invalid head orientation")
        joints = f["meta_info/joint_names"].asstr()[:].tolist()
        j = len(joints)
        if "mocap_state" in f:
            if "mocap_state/head_to_camera" in f:
                for name, matrix in f["mocap_state/head_to_camera"].items():
                    try:
                        transform(matrix[:], name)
                    except ValueError:
                        errors.append("Invalid stored head-to-camera transform: " + name)
            required_source = ["time_stamp/mocap_state", "mocap_state/segment", "mocap_state/source_row_index"]
            for group in ("head", "hand/left", "hand/right"):
                required_source.extend("mocap_state/"+group+"/"+key for key in ("pos", "ori", "valid"))
                if group != "head":
                    required_source.extend("mocap_state/"+group+"/"+key for key in ("ori_valid", "confidence_valid", "confidence_known"))
            absent = [key for key in required_source if key not in f]
            check(not absent, "Incomplete source-rate mocap schema: " + ", ".join(absent))
            if not absent:
                source_ts = f["time_stamp/mocap_state"][:]
                timestamps(source_ts, "Invalid source-rate mocap timestamps")
                m = len(source_ts)
                for key in ("segment", "source_row_index"):
                    rows = f["mocap_state/"+key][:]
                    check(rows.shape == (m,) and rows.dtype == np.int64, "Invalid mocap " + key)
                    if key == "source_row_index":
                        check(np.all(np.diff(rows) == 1), "Noncontiguous mocap source rows")
                for group in ("head", "hand/left", "hand/right"):
                    prefix = "mocap_state/"+group+"/"
                    p, q, v = [f[prefix+key][:] for key in ("pos", "ori", "valid")]
                    o = f[prefix+"ori_valid"][:] if group != "head" else v
                    shape = (m,) if group == "head" else (m,j)
                    correct = p.shape == shape+(3,) and q.shape == shape+(4,) and v.shape == o.shape == shape
                    check(correct, "Source-rate shape mismatch: " + group)
                    if not correct:
                        continue
                    check(p.dtype == q.dtype == np.float64 and v.dtype == o.dtype == np.bool_, "Source-rate dtype mismatch")
                    check(np.isfinite(p[v]).all() and np.isnan(p[~v]).all(), "Source-rate position/mask mismatch")
                    check(np.isfinite(q[o]).all() and np.isnan(q[~o]).all() and np.all(~o | v), "Source-rate orientation/mask mismatch")
                    check(np.all(np.abs(np.linalg.norm(q[o], axis=-1)-1) <= .001), "Source-rate quaternion not normalized")
                    if group != "head":
                        for key in ("confidence_valid", "confidence_known"):
                            mask = f[prefix+key][:]
                            check(mask.shape == shape and mask.dtype == np.bool_, "Source-rate confidence mask mismatch")
        check(len(set(joints)) == j and joints.count("wrist") == 1, "Invalid joint names")
        links = f["meta_info/joint_links"][:]
        check(links.ndim == 2 and links.shape[1] == 2 and links.dtype == np.int64
              and np.all((links >= 0) & (links < j)), "Invalid joint links")
        for side in ("left", "right"):
            prefix = "hand_state/"+side+"/"
            if any(prefix+k not in f for k in ("pos", "ori", "valid", "ori_valid")):
                errors.append("Incomplete hand group: " + side)
                continue
            p,q,v,o = [f[prefix+k][:] for k in ("pos", "ori", "valid", "ori_valid")]
            shapes = p.shape == (n,j,3) and q.shape == (n,j,4) and v.shape == o.shape == (n,j)
            check(shapes, "Hand shape mismatch: " + side)
            if not shapes:
                continue
            check(p.dtype == q.dtype == np.float64 and v.dtype == o.dtype == np.bool_, "Hand dtype mismatch")
            check(not np.isinf(p).any() and not np.isinf(q).any(), "Inf in hand arrays")
            check(np.isfinite(p[v]).all() and np.isnan(p[~v]).all(), "Hand position/mask mismatch")
            check(np.isfinite(q[o]).all() and np.isnan(q[~o]).all(), "Hand orientation/mask mismatch")
            check(np.all(~o | v), "ori_valid does not imply valid")
            check(np.all(np.abs(np.linalg.norm(q[o],axis=-1)-1) <= .001), "Hand quaternion not normalized")
            if joints.count("wrist") == 1:
                index = joints.index("wrist")
                check(np.array_equal(v[:,index], o[:,index]), "Wrist orientation validity mismatch")
        for name in names:
            ts_path = "time_stamp/frame/"+name
            if ts_path not in f:
                errors.append("Missing timestamps: " + name)
                continue
            ts = f[ts_path][:]
            timestamps(ts, "Camera timestamps invalid: " + name)
            for group in ("frame", "distorted_frame"):
                if group+"/"+name not in f:
                    if group == "frame":
                        warnings.append("No undistorted image URLs: " + name)
                    continue
                data = f[group+"/"+name]
                check(h5py.check_string_dtype(data.dtype) is not None and data.shape == ts.shape, "Image URL schema mismatch")
                if h5py.check_string_dtype(data.dtype) is not None:
                    refs = data.asstr()[:]
                    for ref in refs:
                        if not ref.startswith("tos://"):
                            path = (directory/ref).resolve()
                            check(directory.resolve() in path.parents and path.is_file(), "Missing/unsafe local image: " + ref)
                    if any(not ref.startswith("tos://") for ref in refs):
                        warnings.append("Local image references require TOS upload: " + name)
            if "camera_extrinsics/"+name in f:
                m = f["camera_extrinsics/"+name][:]
                check(m.shape == (len(ts),4,4) and m.dtype == np.float64, "World extrinsic shape mismatch")
                mask_path = "provenance/camera_extrinsics_valid/"+name
                mask = f[mask_path][:] if mask_path in f else np.ones(len(m), dtype=bool)
                check(mask.shape == (len(ts),) and mask.dtype == np.bool_, "World extrinsic validity mask mismatch")
                if mask.shape != (len(m),) or mask.dtype != np.bool_:
                    continue
                check(np.isnan(m[~mask]).all(), "Unsupported world extrinsics must be NaN: " + name)
                for matrix in m[mask]:
                    try:
                        transform(matrix, name)
                    except ValueError:
                        errors.append("Invalid world extrinsic: " + name)
                        break
        if "language_instruction_clips" in f:
            clips = f["language_instruction_clips"][:]
            check(clips.ndim == 2 and clips.shape[1] == 2 and clips.dtype == np.int64, "Invalid language clip schema")
            check(np.all(clips[:,0] >= 0) and np.all(clips[:,0] < clips[:,1])
                  and np.all(clips[:,1] <= n), "Invalid language clip bounds")
        if "imu/data" in f:
            for name, data in f["imu/data"].items():
                ref = data.asstr()[()]
                path = (directory/ref).resolve()
                if directory.resolve() not in path.parents or path.name != name+".csv" or not path.is_file():
                    errors.append("Invalid IMU CSV reference")
                    continue
                with open(path, newline="", encoding="utf-8") as file:
                    reader = csv.reader(file)
                    check(next(reader, None) == CSV_COLUMNS, "Invalid IMU CSV header")
                    stamps = []
                    for row in reader:
                        try:
                            if len(row) != 7 or not np.isfinite([float(x) for x in row[1:]]).all():
                                raise ValueError()
                            stamps.append(int(row[0]))
                        except ValueError:
                            errors.append("Malformed IMU CSV row")
                            break
                timestamps(np.asarray(stamps,np.int64), "Non-increasing IMU CSV timestamps")
                if bool(f["meta_info/has_imu"][()]):
                    if "provenance/imu_support_valid" in f:
                        check(f["provenance/imu_support_valid"].shape == primary.shape, "IMU support mask mismatch")
                        if not f["provenance/imu_support_valid"][:].all():
                            warnings.append("IMU does not support every video frame; see validity mask")
                    else:
                        check(bool(stamps) and stamps[0] <= primary[0] and stamps[-1] >= primary[-1], "IMU does not cover primary video")
                else:
                    warnings.append("Required IMU unavailable")
    return {"errors": list(dict.fromkeys(errors)), "warnings": list(dict.fromkeys(warnings)),
            "structural_validation_passed": not errors, "strict_compliant": False,
            "scope": "Array/mask/timestamp/local-artifact validation, not physical accuracy or TOS accessibility"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("episode", type=Path)
    args = parser.parse_args()
    result = validate_episode(args.episode)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    raise SystemExit(bool(result["errors"]))


if __name__ == "__main__":
    main()
