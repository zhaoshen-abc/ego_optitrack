"""Manual timestamp correction for published mocap states, never camera clocks."""
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import uuid
import h5py
import numpy as np
from .delivery import interpolate, qmatrix, transform


def offset_ns(value):
    if isinstance(value, bool):
        raise ValueError("Offset must be a number within +/-500 ms")
    try:
        value = float(value)
    except (TypeError, ValueError):
        raise ValueError("Offset must be a number within +/-500 ms") from None
    if not math.isfinite(value) or abs(value) > 500:
        raise ValueError("Offset must be a number within +/-500 ms")
    return round(value*1e6)


def revision(path):
    stat = Path(path).stat()
    return "%s:%s" % (stat.st_mtime_ns, stat.st_size)


def camera_locals(data):
    if "camera_locals" in data:
        return data["camera_locals"]
    a = data["arrays"]
    head_ts = a["time_stamp/head_state"]
    names = [key[len("time_stamp/frame/"):] for key in a if key.startswith("time_stamp/frame/")]
    if all("mocap_state/head_to_camera/"+n in a for n in names):
        data["camera_locals"] = {n: transform(a["mocap_state/head_to_camera/"+n], n) for n in names}
        return data["camera_locals"]
    primary = data.get("primary_camera")
    candidates = ([primary] if primary in names else []) + names
    reference = next((n for n in candidates if np.array_equal(a["time_stamp/frame/"+n], head_ts)
                      and "camera_extrinsics/"+n in a), None)
    if reference is None:
        raise ValueError("No paired primary head/camera poses; cannot safely correct alignment")
    h = np.tile(np.eye(4), (len(head_ts),1,1))
    h[:,:3,:3], h[:,:3,3] = qmatrix(a["head_state/ori"]), a["head_state/pos"]
    c = a["camera_extrinsics/"+reference]
    ok = a["head_state/valid"] & np.isfinite(c).all((1,2)) & np.isfinite(h).all((1,2))
    if not ok.any():
        raise ValueError("No valid paired head/camera poses")
    offsets = np.linalg.inv(h[ok]) @ c[ok]
    local = transform(offsets[0], "head to reference camera")
    if np.max(np.abs(offsets-local)) > 1e-6:
        raise ValueError("Head/camera transform is not constant")
    primary = primary or reference
    def factory(name):
        return np.eye(4) if name == primary else transform(a["cam2cam_extrinsic/"+name], name)
    factory_ref = factory(reference)
    data["camera_locals"] = {n: local @ np.linalg.inv(factory_ref) @
                            factory(n) for n in names}
    return data["camera_locals"]


def aligned_query(times, target, delta_ns=0):
    query = np.asarray(target, dtype=np.int64)-delta_ns
    if not len(times):
        return query
    hi = np.minimum(np.searchsorted(times, query), len(times)-1)
    lo = np.maximum(hi-1, 0)
    nearest = np.where(np.abs(query-times[lo]) <= np.abs(query-times[hi]), lo, hi)
    snap = (query >= times[0]) & (query <= times[-1]) & (np.abs(query-times[nearest]) <= 100_000)
    return np.where(snap, times[nearest], query)


def sample(data, group, clock, target, delta_ns=0):
    a = data["arrays"]
    times = a["time_stamp/"+clock]
    origin = int(times[0]) if len(times) else 0
    segments = a.get("mocap_state/segment") if clock == "mocap_state" else None
    gap = data.get("max_gap_ns", 50_000_000) if clock == "mocap_state" else 50_000_000
    query = aligned_query(times, target, delta_ns)
    p, v = interpolate(times-origin, a[group+"/pos"], query-origin, a[group+"/valid"], gap, segments=segments)
    q, o = interpolate(times-origin, a[group+"/ori"], query-origin,
                       a.get(group+"/ori_valid", a[group+"/valid"]), gap, quaternion=True, segments=segments)
    return p, q, v, o


def correct(root, delta_ms, expected_revision, backup_dir):
    from .delivery_replay import load
    from .validation import validate_episode
    root = Path(root)
    _, data = load(root)
    source = Path(data["hdf5_path"])
    if expected_revision != revision(source):
        raise ValueError("HDF5 changed; reopen replay before confirming another correction")
    delta = offset_ns(delta_ms)
    if not delta:
        raise ValueError("No offset correction to save")
    locals_ = camera_locals(data)
    a = data["arrays"]
    high = "time_stamp/mocap_state" in a
    if not high and not np.array_equal(a["time_stamp/head_state"], a["time_stamp/hand_state"]):
        raise ValueError("Legacy head/hand clocks differ; cannot promote safely")
    clock = "mocap_state" if high else "head_state"
    head_group = "mocap_state/head" if high else "head_state"
    source_ts = a["time_stamp/"+clock]
    if not len(source_ts):
        raise ValueError("No source mocap timestamps")
    with open(source, "rb") as stream:
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024*1024), b""):
            digest.update(chunk)
        source_hash = digest.hexdigest()
    backup_dir = Path(backup_dir)
    backup_dir.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex
    backup = backup_dir/(token+".hdf5")
    staged = backup_dir/(token+".tmp.hdf5")
    shutil.copyfile(source, backup)
    shutil.copyfile(source, staged)
    changed = []
    def put(f, name, value):
        attrs = dict(f[name].attrs) if name in f else {}
        if name in f:
            del f[name]
        created = f.create_dataset(name, data=value)
        for key, attr in attrs.items():
            created.attrs[key] = attr
        changed.append(name)
    try:
        with h5py.File(staged, "r+") as f:
            if not high:
                # Preserve all legacy samples before resampling compatibility fields.
                put(f, "mocap_state/segment", np.zeros(len(source_ts), dtype=np.int64))
                put(f, "mocap_state/source_row_index", np.arange(len(source_ts), dtype=np.int64))
                for group, old in (("head", "head_state"), ("hand/left", "hand_state/left"), ("hand/right", "hand_state/right")):
                    for key in ("pos", "ori", "valid", "ori_valid", "confidence_valid", "confidence_known"):
                        old_key = old+"/"+key
                        if old_key in a:
                            put(f, "mocap_state/"+group+"/"+key, a[old_key])
                        elif group != "head":
                            value = a[old+"/valid"] if key == "ori_valid" else np.zeros_like(a[old+"/valid"])
                            put(f, "mocap_state/"+group+"/"+key, value)
                f["mocap_state"].attrs["source"] = "legacy camera-primary samples; not recovered raw mocap"
            put(f, "time_stamp/mocap_state", source_ts+delta)
            f["mocap_state"].attrs["max_gap_ns"] = data.get("max_gap_ns", 50_000_000)
            f["mocap_state"].attrs["position_unit"] = "m"
            f["mocap_state"].attrs["quaternion_order"] = "xyzw"
            f["mocap_state"].attrs["clock"] = "camera-aligned ns; manual timestamp shift included"
            for group, dest, old_clock in ((head_group, "head_state", "head_state"),
                *(("mocap_state/hand/"+s if high else "hand_state/"+s, "hand_state/"+s, "hand_state") for s in ("left", "right"))):
                target = a["time_stamp/"+old_clock]
                p, q, v, o = sample(data, group, clock, target, delta)
                if dest.startswith("hand_state"):
                    wrist = data["joints"].index("wrist")
                    v[:,wrist] &= o[:,wrist]
                    o &= v
                else:
                    v &= o
                p[~v] = np.nan; q[~o] = np.nan
                for key, value in (("pos", p), ("ori", q), ("valid", v)):
                    put(f, dest+"/"+key, value)
                if dest.startswith("hand_state"):
                    put(f, dest+"/ori_valid", o)
                    for key in ("confidence_valid", "confidence_known"):
                        valid = a.get(group+"/"+key, np.zeros_like(a[group+"/valid"]))
                        _, supported = interpolate(source_ts-source_ts[0], a[group+"/pos"], aligned_query(source_ts, target, delta)-source_ts[0],
                            valid, data.get("max_gap_ns", 50_000_000), segments=a.get("mocap_state/segment") if high else None)
                        put(f, dest+"/"+key, supported)
            counts = {}
            for name, local in locals_.items():
                put(f, "mocap_state/head_to_camera/"+name, local)
                p, q, v, o = sample(data, head_group, clock, a["time_stamp/frame/"+name], delta)
                h = np.tile(np.eye(4), (len(p),1,1))
                h[:,:3,:3], h[:,:3,3] = qmatrix(q), p
                ext = h @ local
                ext[~(v & o)] = np.nan
                put(f, "camera_extrinsics/"+name, ext)
                put(f, "provenance/camera_extrinsics_valid/"+name, v & o)
                counts[name] = {"valid": int((v & o).sum()), "invalid_rows": np.flatnonzero(~(v & o)).tolist()}
            report = {"delta_ms": delta/1e6, "total_ms": data.get("alignment_total_ms", 0)+delta/1e6,
                "timestamp_offset_ms": data["timestamp_offset_ms"]+delta/1e6,
                "source_sha256": source_hash,
                "formula": "mocap_timestamp_new = old + delta; query(t) = old(t - delta)",
                "camera_timestamps": "unchanged", "legacy_promoted": not high, "camera_support": counts,
                "modified_datasets": changed, "backup": str(backup), "id": token}
            history = json.loads(f.attrs.get("manual_alignment_history", "[]"))
            f.attrs["manual_alignment_history"] = json.dumps(history+[report])
            f.attrs["manual_alignment_total_ms"] = report["total_ms"]
            f.attrs["mocap_timestamp_offset_ms"] = report["timestamp_offset_ms"]
        validation = validate_episode(root, hdf5_path=staged)
        if validation["errors"]:
            raise ValueError("Corrected HDF5 failed validation: " + "; ".join(validation["errors"]))
        os.replace(staged, source)
        return report, validation
    finally:
        staged.unlink(missing_ok=True)
