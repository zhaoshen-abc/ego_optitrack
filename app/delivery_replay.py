"""Replay published HDF5 and AVI only, without collector sidecars or extra offsets."""
from pathlib import Path
import json
import numpy as np
import h5py
from .delivery import interpolate, matrixq, clock_ns, qmul

# Hardware frame times can differ by a few microseconds at a gap endpoint.
# Snap only within 0.1ms of an existing sample, never outside its time range.
SAMPLE_SNAP_NS = 100_000


def replay_query(times, target):
    query = target.copy()
    if len(times) and times[0] <= target[0] <= times[-1]:
        index = int(np.searchsorted(times, target[0]))
        candidates = [i for i in (index-1, index) if 0 <= i < len(times)]
        nearest = min(candidates, key=lambda i: abs(int(times[i])-int(target[0])))
        if abs(int(times[nearest])-int(target[0])) <= SAMPLE_SNAP_NS:
            query[0] = times[nearest]
    return query


def load_triangle(root, timestamp_offset_ms):
    path = Path(root)/"triangle_iron_pose.json"
    if not path.is_file():
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    if payload.get("schema") != "triangle-iron-pose-v1" or payload.get("position_unit") != "mm" or payload.get("quaternion_order") != "xyzw":
        raise ValueError("Unsupported triangle iron pose schema")
    world = np.asarray(payload.get("world_from_mocap", np.eye(4)), dtype=float)
    if world.shape != (4,4) or not np.isfinite(world).all():
        raise ValueError("Invalid triangle iron coordinate transform")
    mapping = dict(payload.get("mocap_clock_mapping_at_export") or {})
    mapping["offset_ns"] = round(timestamp_offset_ms*1e6)
    grouped = {}
    for row in payload.get("samples") or []:
        grouped.setdefault(str(row["rigid_id"]), []).append(row)
    result = {}
    for rid, rows in grouped.items():
        rows.sort(key=lambda row: int(row["timestamp_ns"]))
        times = clock_ns([int(row["timestamp_ns"])//1000 for row in rows], mapping)
        if np.any(np.diff(times) <= 0):
            raise ValueError("Non-increasing triangle iron timestamps")
        def vector(value, size):
            return value if isinstance(value, list) and len(value) == size else [np.nan]*size
        pos = np.asarray([vector(row.get("position"), 3) for row in rows], float)
        ori = np.asarray([vector(row.get("orientation"), 4) for row in rows], float)
        markers = np.asarray([[vector((row.get("markers") or [])[i] if i < len(row.get("markers") or []) else None, 3)
                               for i in range(3)] for row in rows], float)
        valid = np.asarray([bool(row.get("tracking_valid")) for row in rows]) & np.isfinite(pos).all(axis=-1)
        norms = np.linalg.norm(ori, axis=-1)
        ori_valid = valid & np.isfinite(ori).all(axis=-1) & (norms > .9) & (norms < 1.1)
        ori[ori_valid] /= norms[ori_valid, None]
        pos = (pos/1000 @ world[:3,:3].T + world[:3,3])*1000
        markers = (markers/1000 @ world[:3,:3].T + world[:3,3])*1000
        ori = qmul(matrixq(world[:3,:3]), ori)
        result[rid] = {"times": times, "pos": pos, "ori": ori, "valid": valid, "ori_valid": ori_valid,
            "markers": markers, "marker_valid": np.isfinite(markers).all(axis=-1),
            "segments": np.asarray([row.get("segment", 0) for row in rows])}
    return result


def triangle_poses(data, target):
    result = {}
    for rid, item in data.get("triangle", {}).items():
        times = item["times"]
        origin = int(times[0])
        query = replay_query(times, target)
        def sample(key, valid, quaternion=False):
            values, supported = interpolate(times-origin, item[key], query-origin, item[valid],
                data.get("max_gap_ns", 50_000_000), quaternion=quaternion, segments=item["segments"])
            return values[0], supported[0]
        p, pv = sample("pos", "valid")
        q, qv = sample("ori", "ori_valid", True)
        markers, mv = sample("markers", "marker_valid")
        if pv or qv or np.any(mv):
            result["triangle_iron:"+rid] = {"name": "三角铁", "display_only": True,
                "p": p.tolist() if pv else None, "q": q.tolist() if qv else None,
                "track": bool(pv and qv), "markers": [point.tolist() if ok else None for point, ok in zip(markers, mv)]}
    return result


def load(root):
    manifest_path = Path(root)/"source_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {}
    resolution = manifest.get("recording_metadata", {}).get("resolution", {}).get("record", "1920x1200")
    width, height = map(int, resolution.lower().split("x"))
    files = list(Path(root).glob("*.hdf5"))
    if len(files) != 1:
        raise ValueError("Replay requires exactly one published HDF5")
    with h5py.File(files[0], "r") as f:
        names = list(f["time_stamp/frame"])
        base = min(int(f["time_stamp/frame/"+n][0]) for n in names)
        cams = []
        for name in names:
            index = int(name.rsplit("_", 1)[1])
            times = f["time_stamp/frame/"+name][...]
            ids = f["provenance/source_frame_id/"+name][...] if "provenance/source_frame_id/"+name in f else np.arange(len(times))
            cams.append({"camera": index, "stream_name": name, "video": name+".avi",
                         "timestamps": [{"t": (int(t)-base)/1e9, "frame": int(fid)} for t, fid in zip(times, ids)]})
        arrays = {}
        def read(name, obj):
            if isinstance(obj, h5py.Dataset) and (name.startswith(("cam2cam_extrinsic/", "mocap_state/", "head_state/", "hand_state/", "camera_extrinsics/", "distorted_camera_intrinsics/", "camera_params/", "time_stamp/"))):
                arrays[name] = obj[...]
        f.visititems(read)
        joints = f["meta_info/joint_names"].asstr()[...].tolist()
        gap = int(f["mocap_state"].attrs.get("max_gap_ns", 50_000_000)) if "mocap_state" in f else 50_000_000
        total = float(f.attrs.get("manual_alignment_total_ms", 0))
        metadata = manifest.get("recording_metadata", {})
        original_shift = float(metadata["time_sync"]["timestamp_offset_ms"]) if "time_sync" in metadata else -float((metadata.get("handeye") or {}).get("offset_ms") or 0)
        effective_shift = float(f.attrs.get("mocap_timestamp_offset_ms", original_shift+total))
        sync_known = "mocap_timestamp_offset_ms" in f.attrs or "time_sync" in metadata or "offset_ms" in (metadata.get("handeye") or {})
        primary = f["meta_info/instruction_sub_camera"].asstr()[()] if "meta_info/instruction_sub_camera" in f else None
    from .delivery_alignment import revision
    return {"cameras": sorted(cams, key=lambda c:c["camera"])}, {"base": base, "arrays": arrays, "joints": joints, "width": width, "height": height, "max_gap_ns": gap,
        "hdf5_path": str(files[0]), "revision": revision(files[0]), "alignment_total_ms": total, "primary_camera": primary,
        "timestamp_offset_ms": effective_shift, "time_sync_known": sync_known,
        "triangle": load_triangle(root, effective_shift)}


def pose(data, t, camera=None, offset_ms=0):
    from .delivery_alignment import offset_ns, camera_locals
    delta = offset_ns(offset_ms)
    a = data["arrays"]
    target = np.array([data["base"]+round(t*1e9)], dtype=np.int64)
    def sample(group, clock):
        times = a["time_stamp/"+clock]
        query = replay_query(times, target-delta)
        origin = int(times[0]) if len(times) else 0
        segments = a.get("mocap_state/segment") if clock == "mocap_state" else None
        gap = data.get("max_gap_ns", 50_000_000) if clock == "mocap_state" else 50_000_000
        p, valid = interpolate(times-origin, a[group+"/pos"], query-origin, a[group+"/valid"], gap, segments=segments)
        q, qvalid = interpolate(times-origin, a[group+"/ori"], query-origin, a.get(group+"/ori_valid", a[group+"/valid"]), gap, quaternion=True, segments=segments)
        return p[0], q[0], valid[0], qvalid[0]
    high_rate = "time_stamp/mocap_state" in a
    hp, hq, hv, hqv = sample("mocap_state/head", "mocap_state") if high_rate else sample("head_state", "head_state")
    rigids = {"0": {"p": (hp*1000).tolist() if hv else None,
                     "q": hq.tolist() if hqv else None, "track": bool(hv and hqv)}}
    rigids.update(triangle_poses(data, target-delta))
    hands = []
    for side in ("left", "right"):
        p, q, valid, qvalid = sample("mocap_state/hand/"+side, "mocap_state") if high_rate else sample("hand_state/"+side, "hand_state")
        bones = [{"id": i, "name": name, "p": (p[i]*1000).tolist(),
                  "q": q[i].tolist() if qvalid[i] else None} for i, name in enumerate(data["joints"]) if valid[i]]
        hands.append({"name": side+"Hand", "track": bool(bones), "bones": bones})
    result = {"t": t, "mocap_t": None, "frame": None, "rigids": rigids, "hands": hands, "source": "delivery_hdf5"}
    if camera is not None:
        name = camera
        times = a["time_stamp/frame/"+name]
        row = int(np.argmin(np.abs(times-target[0])))
        ext = a.get("camera_extrinsics/"+name)
        if delta:
            from .delivery import qmatrix
            local = camera_locals(data)[name]
            h = np.eye(4)
            h[:3,:3], h[:3,3] = qmatrix(hq), hp
            corrected = h @ local if hv and hqv else np.full((4,4), np.nan)
            ext = np.broadcast_to(corrected, (len(times),4,4))
        k = a.get("distorted_camera_intrinsics/"+name)
        if ext is None:
            result["projection_error"] = "HDF5 缺少该相机的世界姿态，需重新生成交付"
        elif k is None:
            result["projection_error"] = "HDF5 缺少该相机内参"
        elif not np.isfinite(ext[row]).all():
            result["projection_error"] = "当前帧相机姿态无效"
        if ext is not None and k is not None and np.isfinite(ext[row]).all():
            m = ext[row]
            model = a.get("camera_params/"+name+"/distortion_model", b"")
            if isinstance(model, np.ndarray): model = model.item()
            if isinstance(model, bytes): model = model.decode()
            coeffs = a.get("camera_params/"+name+"/distortion_coeffs", [])
            fisheye = any(word in str(model).lower() for word in ("kannala", "fisheye", "equidistant"))
            distortion = dict(zip(["k1", "k2", "k3", "k4"] if fisheye else ["k1", "k2", "p1", "p2", "k3"], map(float, coeffs)))
            distortion["model"] = str(model)
            width = int(a.get("camera_params/"+name+"/width", data["width"]))
            height = int(a.get("camera_params/"+name+"/height", data["height"]))
            result["projection"] = {"world_camera": {"p": (m[:3,3]*1000).tolist(), "q": matrixq(m[:3,:3]).tolist()},
                "intrinsic": {"fx": float(k[0,0])*480/width, "fy": float(k[1,1])*300/height,
                              "cx": float(k[0,2])*480/width, "cy": float(k[1,2])*300/height}, "distortion": distortion}
            if not any(hand["bones"] for hand in hands) and not any(rb.get("display_only") for rb in rigids.values()):
                result["projection_error"] = "当前帧无有效手部坐标"
    return result
