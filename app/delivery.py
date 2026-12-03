"""Offline Ego delivery conversion. No hardware SDK imports or capture-time work."""
import argparse
import copy
import csv
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile

DEFAULTS = {
    "preserve_recording": True,
    "unified_directory": False,
    "compact_directory": False,
    "enabled": True,
    "primary_camera": 0,
    "camera_names": {"0": "CAMERA_HEAD_STEREO_FISHEYE_0",
                     "1": "CAMERA_HEAD_STEREO_FISHEYE_1",
                     "2": "CAMERA_HEAD_MONO_FISHEYE_3",
                     "3": "CAMERA_HEAD_MONO_FISHEYE_2"},
    "head_rigid_id": None,
    "max_state_gap_ms": 50.0,
    "max_imu_gap_ms": 20.0,
    "max_video_gap_ms": 200.0,
    "imu_target": "gyro",
    "imu_name": "IMU_HEAD_0",
    "imu_clock": {},
    "camera_clock": {},
    "mocap_clock": {},
    "world_from_mocap": None,
    "head_from_anatomical": None,
    "wrist_from_anatomical": {},
    "images": True,
    "undistorted_images": False,
    "video_format": "avi",
    "image_width": None,
    "image_url_manifest": None,
    "data_source": "ego_optitrack",
    "embodiment": "ego_orbbec_egopro",
    "collector_info": {},
    "geo_info": {},
    "imu_calibration": {},
    "calibration_files": {},
    "instructions": None,
    "joint_names": None,
    "joint_links": None,
    "task_success": None,
    "task_horizon": "NA",
    "strict": False,
}

CSV_COLUMNS = ["timestamp_ns", "accel_x_mps2", "accel_y_mps2", "accel_z_mps2",
               "gyro_x_radps", "gyro_y_radps", "gyro_z_radps"]


def libraries():
    try:
        import numpy as np
        import h5py
    except ImportError as e:
        raise RuntimeError("Install postprocessing dependencies: pip install -r requirements.txt") from e
    return np, h5py


def read_json(path, default=None):
    if not Path(path).is_file():
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def write_json(path, value):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(value, f, ensure_ascii=False, indent=2, allow_nan=False)


def calibration_file(root, name, cfg):
    configured = cfg["calibration_files"].get(name)
    path = Path(configured) if configured else root/"calibration"/(name+".json")
    if not path.is_absolute():
        path = root/path
    if configured and not path.is_file():
        raise FileNotFoundError("Explicit calibration file missing: " + str(path))
    return path


def calibration_json(root, name, cfg):
    return read_json(calibration_file(root, name, cfg), {})


def configuration(patch=None):
    result = copy.deepcopy(DEFAULTS)
    result.update(patch or {})
    for key in ("max_state_gap_ms", "max_imu_gap_ms", "max_video_gap_ms"):
        if not 0 < float(result[key]) < 10000:
            raise ValueError("Invalid " + key)
        result[key] = float(result[key])
    result["primary_camera"] = int(result["primary_camera"])
    if result["imu_target"] not in ("accel", "gyro"):
        raise ValueError("imu_target must be accel or gyro")
    if result["task_horizon"] not in ("short", "long", "NA"):
        raise ValueError("Invalid task_horizon")
    if result["video_format"] not in ("images", "mp4", "avi"):
        raise ValueError("video_format must be images, mp4 or avi")
    if not re.fullmatch(r"IMU_(HEAD|CHEST|WAIST|WRIST_LEFT|WRIST_RIGHT)_\d+", result["imu_name"]):
        raise ValueError("Invalid IMU name")
    names = list(result["camera_names"].values())
    if len(names) != len(set(names)) or any(not re.fullmatch(
            r"CAMERA_(HEAD|CHEST|WAIST|WRIST_LEFT|WRIST_RIGHT|EXO)_(MONO|STEREO)(_FISHEYE)?_\d+", n)
            for n in names):
        raise ValueError("Invalid or duplicate camera names")
    return result


def clock_ns(values, mapping=None):
    """Affine mapping about an integer anchor avoids epoch-sized float rounding."""
    np, _ = libraries()
    raw = np.asarray(values, dtype=np.int64) * 1000
    mapping = mapping or {}
    offset = int(mapping.get("offset_ns", 0))
    ppm = float(mapping.get("scale_ppm", 0))
    if not np.isfinite(ppm) or abs(ppm) >= 100000:
        raise ValueError("Invalid clock scale_ppm")
    if ppm and len(raw):
        if "anchor_ns" not in mapping:
            raise ValueError("Clock drift correction requires a shared explicit anchor_ns")
        anchor = int(mapping["anchor_ns"])
        raw = anchor + np.rint((raw-anchor).astype(np.float64) * (1+ppm/1e6)).astype(np.int64)
    return raw + offset


def brackets(times, target, max_gap_ns, segments=None):
    np, _ = libraries()
    times, target = np.asarray(times), np.asarray(target)
    if not len(times):
        return np.zeros(len(target), int), np.zeros(len(target), int), np.zeros(len(target), bool)
    if np.any(np.diff(times) <= 0):
        raise ValueError("Source timestamps must be strictly increasing")
    right = np.searchsorted(times, target, side="left")
    hi = np.minimum(right, len(times)-1)
    exact = times[hi] == target
    lo = np.where(exact, hi, np.maximum(hi-1, 0))
    ok = (target >= times[0]) & (target <= times[-1])
    ok &= exact | ((times[hi]-times[lo] <= max_gap_ns) & (hi > lo))
    if segments is not None:
        seg = np.asarray(segments)
        ok &= seg[lo] == seg[hi]
    return lo, hi, ok


def interpolate(times, values, target, valid, max_gap_ns, quaternion=False, segments=None):
    np, _ = libraries()
    values = np.asarray(values, dtype=np.float64)
    valid = np.asarray(valid, bool)
    lo, hi, supported = brackets(times, target, max_gap_ns, segments)
    shape = (len(target),) + values.shape[1:]
    out = np.full(shape, np.nan, dtype=np.float64)
    if not len(times):
        return out, np.zeros(shape[:-1], bool)
    ok = valid[lo] & valid[hi]
    ok &= supported.reshape((-1,) + (1,) * (ok.ndim-1))
    span = np.asarray(times)[hi] - np.asarray(times)[lo]
    alpha = np.divide(np.asarray(target)-np.asarray(times)[lo], span,
                      out=np.zeros(len(target), float), where=span != 0)
    a = alpha.reshape((-1,) + (1,) * (values.ndim-1))
    left, right = values[lo], values[hi]
    if quaternion:
        dot = np.sum(left*right, axis=-1, keepdims=True)
        right = np.where(dot < 0, -right, right)
        dot = np.clip(np.abs(dot), 0, 1)
        angle = np.arccos(dot)
        sine = np.sin(angle)
        safe = np.where(np.abs(sine) > 1e-8, sine, 1)
        curved = np.sin((1-a)*angle)/safe*left + np.sin(a*angle)/safe*right
        linear = (1-a)*left + a*right
        result = np.where(dot > .9995, linear, curved)
        norm = np.linalg.norm(result, axis=-1, keepdims=True)
        result = result / np.where(norm > 0, norm, 1)
    else:
        result = (1-a)*left + a*right
    out[ok] = result[ok]
    return out, ok


def imu_samples(rows, cfg, warnings=None):
    np, _ = libraries()
    streams = {}
    for kind in ("accel", "gyro"):
        selected = [r for r in rows if r.get("kind") == kind]
        times = clock_ns([int(r["ts_us"]) for r in selected], cfg["imu_clock"])
        values = np.asarray([[r.get(k, float("nan")) for k in ("x", "y", "z")]
                             for r in selected], dtype=float).reshape((-1, 3))
        if len(times) and np.any(np.diff(times) <= 0):
            if warnings is not None:
                warnings.append("Non-increasing original IMU %s timestamps repaired to strictly increasing" % kind)
            # 就地修复为严格递增，避免非递增时间戳阻塞后处理交付
            times = np.maximum.accumulate(times - np.arange(len(times))) + np.arange(len(times))
        streams[kind] = (times, values, np.isfinite(values).all(axis=1),
                         [r.get("segment", 0) for r in selected])
    base = streams[cfg["imu_target"]][0]
    accel, av = interpolate(*streams["accel"][:2], base, streams["accel"][2],
                           int(cfg["max_imu_gap_ms"]*1e6), segments=streams["accel"][3])
    gyro, gv = interpolate(*streams["gyro"][:2], base, streams["gyro"][2],
                          int(cfg["max_imu_gap_ms"]*1e6), segments=streams["gyro"][3])
    valid = av & gv
    indices = np.flatnonzero(valid)
    breaks = np.diff(indices) != 1
    breaks |= np.diff(base[indices]) > int(cfg["max_imu_gap_ms"]*1e6)
    base_segments = np.asarray(streams[cfg["imu_target"]][3])
    breaks |= np.diff(base_segments[indices]) != 0
    groups = np.split(indices, np.flatnonzero(breaks)+1) if len(indices) else []
    intervals = [[int(base[g[0]]), int(base[g[-1]])] for g in groups]
    return base[valid], accel[valid], gyro[valid], {
        "method": "linear interpolation on original %s timestamps; intersection only" % cfg["imu_target"],
        "original_accel": len(streams["accel"][0]),
        "original_gyro": len(streams["gyro"][0]),
        "retained_rows": int(valid.sum()), "discarded_target_rows": int((~valid).sum()),
        "max_gap_ms": cfg["max_imu_gap_ms"], "extrapolation": False,
        "valid_intervals_ns": intervals,
        "strict_spec_deviation": "Independent accel/gyro streams are interpolated per user request",
    }


def transform(value, label):
    np, _ = libraries()
    m = np.asarray(value, float)
    if (m.shape != (4, 4) or not np.isfinite(m).all()
            or not np.allclose(m[3], [0, 0, 0, 1], atol=1e-6)
            or not np.allclose(m[:3, :3].T @ m[:3, :3], np.eye(3), atol=1e-3)
            or abs(np.linalg.det(m[:3, :3])-1) > 1e-3):
        raise ValueError("Invalid rigid transform: " + label)
    return m


def qmatrix(q):
    np, _ = libraries()
    x, y, z, w = np.moveaxis(q, -1, 0)
    return np.stack([1-2*(y*y+z*z), 2*(x*y-z*w), 2*(x*z+y*w),
                     2*(x*y+z*w), 1-2*(x*x+z*z), 2*(y*z-x*w),
                     2*(x*z-y*w), 2*(y*z+x*w), 1-2*(x*x+y*y)], axis=-1).reshape(q.shape[:-1]+(3, 3))


def matrixq(r):
    # Stable scalar conversion is only used for constant calibration rotations.
    np, _ = libraries()
    k = np.array([[r[0,0]-r[1,1]-r[2,2], r[1,0]+r[0,1], r[2,0]+r[0,2], r[2,1]-r[1,2]],
                  [r[1,0]+r[0,1], r[1,1]-r[0,0]-r[2,2], r[2,1]+r[1,2], r[0,2]-r[2,0]],
                  [r[2,0]+r[0,2], r[2,1]+r[1,2], r[2,2]-r[0,0]-r[1,1], r[1,0]-r[0,1]],
                  [r[2,1]-r[1,2], r[0,2]-r[2,0], r[1,0]-r[0,1], r.trace()]]) / 3
    _, vectors = np.linalg.eigh(k)
    return vectors[:, -1]


def qmul(a, b):
    np, _ = libraries()
    av, bv = a[..., :3], b[..., :3]
    return np.concatenate([a[..., 3:]*bv + b[..., 3:]*av + np.cross(av, bv),
                           a[..., 3:]*b[..., 3:] - np.sum(av*bv, axis=-1, keepdims=True)], axis=-1)


def convert_pose(pos, ori, world, local=None):
    np, _ = libraries()
    local = np.eye(4) if local is None else local
    # T_W_anatomical = T_W_mocap @ T_mocap_tracker @ T_tracker_anatomical.
    r = qmatrix(ori)
    p = pos + np.einsum("...ij,j->...i", r, local[:3, 3])
    p = p @ world[:3, :3].T + world[:3, 3]
    q = qmul(qmul(matrixq(world[:3, :3]), ori), matrixq(local[:3, :3]))
    return p, q


def point(row, require_confidence=True):
    np, _ = libraries()
    p = np.asarray(row.get("p") if row.get("p") is not None else [np.nan]*3, float)
    q = np.asarray(row.get("q") if row.get("q") is not None else [np.nan]*4, float)
    if p.shape != (3,) or q.shape != (4,):
        raise ValueError("Malformed mocap pose")
    pv = bool(np.isfinite(p).all() and row.get("track", True)
              and (not require_confidence or row.get("confidence") is None or row["confidence"] > 0))
    qv = bool(pv and np.isfinite(q).all() and .9 < np.linalg.norm(q) < 1.1)
    return p/1000 if pv else np.full(3, np.nan), q/np.linalg.norm(q) if qv else np.full(4, np.nan), pv, qv


def export_triangle_iron(root, out, start, stop, clock_mapping, world_from_mocap=None):
    """Preserve raw SDK poses and clock; never interpolate or invent tracking."""
    from .workload import idle_batches
    samples = []
    with open(root/"mocap/frames.jsonl", encoding="utf-8") as stream:
        for index, line in enumerate(idle_batches(line for line in stream if line.strip())):
            if index >= stop:
                break
            if index < start:
                continue
            row = json.loads(line)
            for rid, rigid in (row.get("triangle_iron") or {}).items():
                samples.append({"source_row_index": index, "source_frame_index": row["frame"],
                    "timestamp_ns": int(row["ts_us"])*1000, "host": row.get("host"),
                    "segment": row.get("segment", 0), "rigid_id": str(rid),
                    "name": "三角铁", "position": rigid.get("p"),
                    "orientation": rigid.get("q"), "tracking_valid": bool(rigid.get("track", False)),
                    "markers": rigid.get("markers")})
    if not samples:
        return 0
    write_json(out/"triangle_iron_pose.json", {
        "schema": "triangle-iron-pose-v1", "coordinate_frame": "original_mocap",
        "position_unit": "mm", "quaternion_order": "xyzw",
        "timestamp_clock": "original mocap device; no time correction applied",
        "mocap_clock_mapping_at_export": clock_mapping,
        "world_from_mocap": world_from_mocap if world_from_mocap is not None else [[1,0,0,0],[0,1,0,0],[0,0,1,0],[0,0,0,1]],
        "time_alignment": "Apply the delivery mocap clock mapping once; timestamp offset may be updated in HDF5",
        "samples": samples})
    return len(samples)


def load_mocap(root, meta, cfg, warnings):
    from .workload import idle_batches
    np, _ = libraries()
    rows = []
    with open(root/"mocap/frames.jsonl", encoding="utf-8") as f:
        for line in idle_batches(f):
            if line.strip():
                rows.append(json.loads(line))
    if not rows:
        raise ValueError("No original mocap frames")
    mapping = dict(cfg["mocap_clock"])
    he = calibration_json(root, "handeye", cfg)
    if meta.get("time_sync") is not None:
        mapping["offset_ns"] = round(float(meta["time_sync"]["timestamp_offset_ms"])*1e6)
        warnings.append("Mocap clock uses the recording's independent time-sync snapshot")
    elif not mapping and he.get("offset_ms") is not None:
        mapping["offset_ns"] = -round(float(he["offset_ms"])*1e6)
        warnings.append("Mocap clock uses recording handeye offset; verify absolute clock/drift calibration")
    elif not mapping:
        warnings.append("Mocap clock mapping is uncalibrated; device epochs used unchanged")
    times = clock_ns([int(r["ts_us"]) for r in rows], mapping)
    cfg["_mocap_timestamp_offset_ms"] = float(mapping.get("offset_ns", 0))/1e6
    cfg["_mocap_clock_mapping"] = mapping
    if np.any(np.diff(times) <= 0):
        raise ValueError("Non-increasing mocap device timestamps")
    segments = [r.get("segment", 0) for r in rows]
    head_id = cfg["head_rigid_id"]
    if head_id is None:
        head_id = (meta.get("rigid_roles") or {}).get("head")
        if not any((r.get("rigids", {}).get(str(head_id)) or {}).get("track") for r in rows):
            names = meta.get("rigid_names") or {}
            candidates = [rid for rid, name in names.items()
                          if any(word in str(name).lower() for word in ("head", "helmet", "\u5934"))
                          and any((r.get("rigids", {}).get(str(rid)) or {}).get("track") for r in rows)]
            if len(candidates) != 1:
                raise ValueError("Configure head_rigid_id; no unique named tracked head")
            head_id = candidates[0]
            warnings.append("Head binding corrected by unique recorded name to ID " + str(head_id))
    head = [point((r.get("rigids") or {}).get(str(head_id), {"track": False})) for r in idle_batches(rows)]
    hp, hq = np.stack([x[0] for x in head]), np.stack([x[1] for x in head])
    hv = np.asarray([x[2] and x[3] for x in head])
    layouts, lookup = {}, {"left": [], "right": []}
    repeated = {"left": 0, "right": 0}
    previous = {}
    for row in idle_batches(rows):
        found = {}
        for hand in row.get("hands") or []:
            name = str(hand.get("name", "")).lower()
            side = "left" if "left" in name or "\u5de6" in name else "right" if "right" in name or "\u53f3" in name else None
            if side is None or not hand.get("bones"):
                continue
            bones = hand["bones"]
            layout = tuple((b.get("id"), b.get("name")) for b in bones)
            if side in layouts and layout != layouts[side]:
                raise ValueError("Hand joint layout changed within session: " + side)
            layouts[side] = layout
            found[side] = {b["id"]: dict(b, track=hand.get("track", True) and b.get("track", True)) for b in bones}
            signature = tuple((b.get("id"), tuple(b.get("p") or []), tuple(b.get("q") or [])) for b in bones)
            repeated[side] += int(previous.get(side) == signature)
            previous[side] = signature
        for side in lookup:
            lookup[side].append(found.get(side, {}))
    layout = layouts.get("left") or layouts.get("right")
    if not layout:
        raise ValueError("No original hand skeleton; tracker-only mapping must be supplied upstream")
    names = []
    for _, name in layout:
        name = str(name)
        names.append("wrist" if name.lower() in ("lefthand", "righthand", "wrist") else name.lower())
    for side, other in layouts.items():
        normalized = ["wrist" if str(n).lower() in ("lefthand", "righthand", "wrist") else str(n).lower() for _, n in other]
        if normalized != names or [i for i, _ in other] != [i for i, _ in layout]:
            raise ValueError("Left/right joint schemas differ")
    if len(set(names)) != len(names) or names.count("wrist") != 1:
        raise ValueError("Joint schema requires unique names and one wrist")
    if cfg["joint_names"] is not None:
        names = list(cfg["joint_names"])
        if len(names) != len(layout) or len(set(names)) != len(names) or names.count("wrist") != 1:
            raise ValueError("Configured joint_names must match the recorded layout and contain one wrist")
    warnings.append("SDK wrist/fingertip physical meanings and per-point confidence absence require verification")
    warnings.append("Hand valid denotes usable SDK coordinates; confidence_valid is separate and neither certifies physical accuracy")
    if any(repeated.values()):
        warnings.append("Repeated hand arrays detected; numerical validity is not tracking freshness")
    hands = {}
    for side, records in lookup.items():
        # SDK-derived endpoints can have zero confidence despite usable coordinates.
        # Preserve coordinates separately from the measured-confidence mask.
        values = [[point(r.get(i, {"track": False}), require_confidence=False) for i, _ in layout] for r in idle_batches(records)]
        hands[side] = (np.array([[x[0] for x in f] for f in values]),
                       np.array([[x[1] for x in f] for f in values]),
                       np.array([[x[2] for x in f] for f in values]),
                       np.array([[x[3] for x in f] for f in values]),
                       np.array([[x[2] and r.get(i, {}).get("confidence") is not None and r[i]["confidence"] > 0
                                  for x, (i, _) in zip(points, layout)] for r, points in idle_batches(zip(records, values))]),
                       np.array([[r.get(i, {}).get("confidence") is not None for i, _ in layout] for r in records]))
    links = []
    for finger in ("thumb", "index", "middle", "ring", "pinky"):
        chain = [i for i, n in enumerate(names) if re.fullmatch(finger+r"\d+", n)]
        if chain:
            sequence = [names.index("wrist")] + chain
            links.extend(zip(sequence, sequence[1:]))
    if cfg["joint_links"] is not None:
        supplied = np.asarray(cfg["joint_links"])
        if supplied.size == 0:
            links = []
        elif (supplied.ndim != 2 or supplied.shape[1] != 2
              or not np.issubdtype(supplied.dtype, np.integer)
              or np.any(supplied < 0) or np.any(supplied >= len(names))):
            raise ValueError("Invalid configured joint_links")
        else:
            links = supplied
    else:
        warnings.append("Joint links are inferred from numbered finger names; confirm topology or configure joint_links")
    return times, segments, (hp, hq, hv), hands, names, np.asarray(links, np.int64).reshape((-1, 2)), str(head_id), repeated


def dataset(f, name, value, dtype=None):
    from .workload import wait_for_capture_idle
    wait_for_capture_idle()
    np, h5py = libraries()
    if isinstance(value, str) or (isinstance(value, list) and (not value or isinstance(value[0], str))):
        return f.create_dataset(name, data=value, dtype=h5py.string_dtype("utf-8"))
    arr = np.asarray(value, dtype=dtype)
    return f.create_dataset(name, data=arr, compression="gzip" if arr.ndim and arr.size else None)


def instructions(meta, cfg, selected, original_count):
    np, _ = libraries()
    tasks = cfg["instructions"]
    if tasks is None:
        task = meta.get("task_snapshot") or {}
        tasks = [{"cn": task.get("name") or meta.get("task_name") or "",
                  "en": task.get("instruction_en") or "", "start": 0, "end": original_count,
                  "actions": []}]
    cn, en, clips, subs, actions = [], [], [], [""]*len(selected), []
    previous_end = 0
    for task in tasks:
        start, end = int(task["start"]), int(task["end"])
        if not 0 <= start < end <= original_count or start < previous_end:
            raise ValueError("Invalid/overlapping task frame intervals")
        previous_end = end
        indices = np.flatnonzero((selected >= start) & (selected < end))
        if not len(indices):
            continue
        cn.append(str(task["cn"])); en.append(str(task.get("en", "")))
        clips.append([int(indices[0]), int(indices[-1]+1)])
        mapped = []
        last = start
        for action in task.get("actions", []):
            a, b = int(action["start"]), int(action["end"])
            if not start <= a < b <= end or a < last:
                raise ValueError("Invalid/overlapping action intervals")
            last = b
            loc = np.flatnonzero((selected >= a) & (selected < b))
            if len(loc):
                mapped.append([int(loc[0]), int(loc[-1]+1)])
                for i in loc:
                    subs[int(i)] = str(action["cn"])
        actions.append(mapped)
    if not cn:
        raise ValueError("No task instruction interval covers selected episode")
    p = max(1, max(map(len, actions)))
    subclips = np.full((len(actions), p, 2), -1, np.int64)
    for i, row in enumerate(actions):
        if row:
            subclips[i, :len(row)] = row
    return cn, en, np.asarray(clips, np.int64), subs, subclips


def image_frames(root, out, camera, selected, name, cfg, calibration, urls):
    np, _ = libraries()
    if not cfg["images"]:
        return [], [], None, []
    import cv2
    idx = read_json(root/("rgb/cam%d.idx.json" % camera), {})
    entries = idx.get("entries") or []
    if len(entries) <= int(selected[-1]):
        raise ValueError("Video index shorter than frame timestamps")
    # 默认只导出原始（带畸变）帧；去畸变帧由 undistorted_images 开关控制
    if not cfg["undistorted_images"]:
        calibration = None
    original, rectified, manifest = [], [], []
    k_new = maps = None
    raw_dir = out/"images"/name/"distorted"
    raw_dir.mkdir(parents=True)
    new_dir = out/"images"/name/"undistorted"
    if calibration:
        new_dir.mkdir()
    with open(root/("rgb/cam%d.avi" % camera), "rb") as video:
        for number, source_index in enumerate(selected):
            offset, size = entries[int(source_index)]
            video.seek(int(idx["data_offset"])+int(offset)+8)
            jpeg = video.read(int(size))
            if len(jpeg) != size:
                raise ValueError("Truncated source AVI")
            raw = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
            if raw is None:
                raise ValueError("Cannot decode source JPEG")
            raw_rel = "images/%s/distorted/%06d.jpg" % (name, number)
            with open(out/raw_rel, "wb") as f:
                f.write(jpeg)
            raw_url = urls.get(out.name+"/"+raw_rel)
            original.append(raw_url or raw_rel)
            manifest.append({"file": raw_rel, "source_camera": camera,
                             "source_frame_index": int(source_index), "url": raw_url})
            if not calibration:
                continue
            if maps is None:
                intrinsic, distortion = calibration["intrinsic"], calibration["distortion"]
                h, w = raw.shape[:2]
                if [w, h] != [intrinsic["width"], intrinsic["height"]]:
                    raise ValueError("Recording resolution differs from calibration")
                k = np.array([[intrinsic["fx"], 0, intrinsic["cx"]],
                              [0, intrinsic["fy"], intrinsic["cy"]], [0, 0, 1]], float)
                nw = int(cfg["image_width"] or w)
                nh = int(round(h*nw/w))
                focal = (intrinsic["fx"]+intrinsic["fy"])/2*nw/w
                k_new = np.array([[focal, 0, (nw-1)/2], [0, focal, (nh-1)/2], [0, 0, 1]], float)
                model = distortion["model"]
                if model in ("kannala_brandt4", "equidistant"):
                    d = np.array([distortion.get("k%d" % i, 0) for i in range(1, 5)], float)
                    maps = cv2.fisheye.initUndistortRectifyMap(k, d, np.eye(3), k_new, (nw, nh), cv2.CV_32FC1)
                elif model in ("radtan", "brown_conrady", "none"):
                    d = np.array([distortion.get(i, 0) for i in ("k1", "k2", "p1", "p2", "k3")], float)
                    maps = cv2.initUndistortRectifyMap(k, d, None, k_new, (nw, nh), cv2.CV_32FC1)
                else:
                    raise ValueError("Unsupported distortion model: " + model)
            image = cv2.remap(raw, *maps, interpolation=cv2.INTER_LINEAR)
            rel = "images/%s/undistorted/%06d.jpg" % (name, number)
            if not cv2.imwrite(str(out/rel), image, [cv2.IMWRITE_JPEG_QUALITY, 92]):
                raise IOError("Cannot write image")
            url = urls.get(out.name+"/"+rel)
            rectified.append(url or rel)
            manifest.append({"file": rel, "source_camera": camera,
                             "source_frame_index": int(source_index), "url": url})
    return original, rectified, k_new, manifest


def crop_video(root, out, camera, selected, name, fps):
    """Lossless MJPEG remux: same JPEG bytes, selected source frames only."""
    from .avi import MjpegAviWriter
    from .recorder import jpeg_dims
    idx = read_json(root/("rgb/cam%d.idx.json" % camera), {})
    entries = idx.get("entries") or []
    if not len(selected) or int(selected[-1]) >= len(entries):
        raise ValueError("Source AVI index does not cover selected frames")
    writer = None
    try:
        with open(root/("rgb/cam%d.avi" % camera), "rb") as video:
            for source_index in selected:
                offset, size = entries[int(source_index)]
                video.seek(int(idx["data_offset"])+int(offset)+8)
                jpeg = video.read(int(size))
                if len(jpeg) != size:
                    raise ValueError("Truncated source AVI")
                if writer is None:
                    dims = jpeg_dims(jpeg)
                    if dims is None:
                        raise ValueError("Cannot determine source JPEG size")
                    writer = MjpegAviWriter(str(out/"rgb"/(name+".avi")), *dims, fps=fps)
                writer.write(jpeg)
    finally:
        if writer is not None:
            writer.close()


def encode_video(root, out, camera, selected, name, fps):
    """MP4 模式：把选中的源帧重编码为单个 MP4（libx264 -crf 14 视觉无损），不做逐帧图像提取。"""
    np, _ = libraries()
    import cv2
    import subprocess
    import imageio_ffmpeg
    idx = read_json(root/("rgb/cam%d.idx.json" % camera), {})
    entries = idx.get("entries") or []
    if not len(selected) or int(selected[-1]) >= len(entries):
        raise ValueError("Source AVI index does not cover selected frames")
    rel = "rgb/%s.mp4" % name
    src = root/("rgb/cam%d.avi" % camera)
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    # 先解码首帧确定尺寸，再启动 ffmpeg 逐帧喂 raw BGR。
    with open(src, "rb") as video:
        offset, size = entries[int(selected[0])]
        video.seek(int(idx["data_offset"])+int(offset)+8)
        jpeg = video.read(int(size))
        probe = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
        if probe is None:
            raise ValueError("Cannot decode source JPEG")
        h, w = probe.shape[:2]
    cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
           "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", "%dx%d" % (w, h),
           "-r", str(float(fps)), "-i", "-",
           "-an", "-c:v", "libx264", "-crf", "14", "-preset", "slow",
           "-pix_fmt", "yuv420p", str(out/rel)]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        with open(src, "rb") as video:
            for source_index in selected:
                offset, size = entries[int(source_index)]
                video.seek(int(idx["data_offset"])+int(offset)+8)
                jpeg = video.read(int(size))
                if len(jpeg) != size:
                    raise ValueError("Truncated source AVI")
                frame = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
                if frame is None:
                    raise ValueError("Cannot decode source JPEG")
                proc.stdin.write(frame.tobytes())
        proc.stdin.close()
        if proc.wait() != 0:
            raise IOError("ffmpeg libx264 encoding failed")
    finally:
        if proc.poll() is None:
            proc.kill()


def convert_session(root, destination, patch=None, progress=None, source_origin=None):
    """Build in a sibling staging directory, publish only a complete manifest."""
    from .workload import wait_for_capture_idle
    wait_for_capture_idle()
    np, h5py = libraries()
    root, destination = Path(root).resolve(), Path(destination).resolve()
    if root.is_file():
        from .audit import SessionSource
        with SessionSource(root) as source, tempfile.TemporaryDirectory(prefix="ego-source-") as directory:
            extracted = Path(directory)/"session"
            extracted.mkdir()
            for member in source.archive.namelist():
                if not member.startswith(source.prefix) or member.endswith("/"):
                    continue
                relative = member[len(source.prefix):]
                parts = Path(relative).parts
                if not parts or Path(relative).is_absolute() or ".." in parts or "\\" in relative:
                    raise ValueError("Unsafe ZIP member path")
                target_file = extracted/relative
                target_file.parent.mkdir(parents=True, exist_ok=True)
                with source.archive.open(member) as src, open(target_file, "wb") as dst:
                    shutil.copyfileobj(src, dst)
            return convert_session(extracted, destination, patch, progress, str(root))
    origin = source_origin or str(root)
    cfg = configuration(patch if patch is not None else read_json(root/"calibration/delivery_config.json", {}))
    if cfg["compact_directory"] and (destination != root or not cfg["unified_directory"]):
        raise ValueError("Compact publication requires an in-place unified recording")
    if (destination == root or root in destination.parents) and not cfg["unified_directory"]:
        raise ValueError("Delivery output must be outside the original session")
    if destination.exists() and not cfg["unified_directory"]:
        raise FileExistsError("Use a new output directory: " + str(destination))
    warnings = ["IMU interpolation is a declared deviation from the strict Feishu specification"]
    if cfg["world_from_mocap"] is None:
        warnings.append("World frame is original mocap coordinates in meters, not a calibrated standard W")
    world = transform(cfg["world_from_mocap"] if cfg["world_from_mocap"] is not None else np.eye(4), "world_from_mocap")
    if cfg["head_from_anatomical"] is None:
        warnings.append("Head local anatomical axes have not been calibrated")
    head_local = transform(cfg["head_from_anatomical"], "head_from_anatomical") if cfg["head_from_anatomical"] is not None else None
    meta = read_json(root/"metadata.json")
    if not meta or meta.get("data_status") in ("recording", "interrupted"):
        raise ValueError("Session must be fully finalized before conversion")
    rgb = read_json(root/"rgb/frame_timestamps.json", {})
    cameras = rgb.get("cameras") or []
    primary = next((c for c in cameras if c["camera"] == int(cfg["primary_camera"])), None)
    if primary is None or not primary.get("timestamps"):
        raise ValueError("Primary camera has no frames")
    camera_times = {}
    for camera in cameras:
        i = camera["camera"]
        if str(i) not in cfg["camera_names"]:
            raise ValueError("Missing camera name for " + str(i))
        times = clock_ns([int(f["ts_us"]) for f in camera.get("timestamps", [])], cfg["camera_clock"])
        if np.any(np.diff(times) <= 0):
            raise ValueError("Camera timestamps must be strictly increasing")
        camera_times[i] = times
    warnings.append("Verify sensor timestamp reference event and physical camera naming/pairing before acceptance")
    times, segments, head, hands, names, links, head_id, repeats = load_mocap(root, meta, cfg, warnings)
    target = camera_times[primary["camera"]]
    hp, hv = interpolate(times, head[0], target, head[2], int(cfg["max_state_gap_ms"]*1e6), segments=segments)
    hq, hqv = interpolate(times, head[1], target, head[2], int(cfg["max_state_gap_ms"]*1e6), True, segments)
    usable = hv & hqv
    imu_rows = []
    if (root/"mocap/imu.jsonl").exists():
        with open(root/"mocap/imu.jsonl", encoding="utf-8") as f:
            imu_rows = [json.loads(line) for line in f if line.strip()]
    imu_t, accel, gyro, imu_report = imu_samples(imu_rows, cfg, warnings)
    imu_labels = np.full(len(target), -1, dtype=int)
    if len(imu_t):
        for label, (lo, hi) in enumerate(imu_report["valid_intervals_ns"]):
            imu_labels[(target >= lo) & (target <= hi)] = label
        usable &= imu_labels >= 0
    else:
        warnings.append("No usable paired IMU; CSV is header-only and has_imu is False")
    indices = np.arange(len(target)) if cfg["preserve_recording"] else np.flatnonzero(usable)
    if not len(indices):
        raise ValueError("No primary frames supported by valid head/IMU ranges; check clocks and bindings")
    breaks = np.diff(indices) != 1
    breaks |= np.diff(target[indices]) > int(cfg["max_video_gap_ms"]*1e6)
    frame_segments = np.array([f.get("segment", 0) for f in primary["timestamps"]])
    breaks |= np.diff(frame_segments[indices]) != 0
    breaks |= np.diff(imu_labels[indices]) != 0
    groups = np.split(indices, np.flatnonzero(breaks)+1)
    if cfg["preserve_recording"]:
        groups = [indices]
        warnings.append("Full recording retained; unsupported head/IMU intervals are explicitly marked")
    if len(indices) < len(target):
        warnings.append("Primary video cropped/split to valid measured head/IMU support; original indices retained")
    calib = calibration_json(root, "camera_calibration", cfg)
    calibs = {c["camera"]: c for c in calib.get("cameras", [])}
    ext = calibration_json(root, "camera_extrinsic", cfg)
    he = calibration_json(root, "handeye", cfg)
    camera_head = transform(he["T_head_cam0"], "T_head_cam0") if he.get("T_head_cam0") else None
    if camera_head is None:
        warnings.append("Missing recording-time camera/head calibration; camera_extrinsics omitted")
    url_path = Path(cfg["image_url_manifest"]) if cfg["image_url_manifest"] else None
    if url_path is not None and not url_path.is_absolute():
        url_path = root/url_path
    urls = read_json(url_path, {}) if url_path is not None else {}
    if not urls:
        warnings.append("Images use local relative paths; TOS upload/URL manifest required for strict delivery")
    if not cfg["images"]:
        warnings.append("Image extraction disabled; frame URL datasets omitted")
    if cfg["task_success"] is None:
        warnings.append("task_success unknown and omitted; QC is not task success")
    if not cfg["collector_info"] or not cfg["geo_info"]:
        warnings.append("Collector/geo metadata incomplete")
    if not cfg["imu_calibration"]:
        warnings.append("IMU bias/noise calibration not supplied")
    for side in hands:
        if side not in cfg["wrist_from_anatomical"]:
            warnings.append(side + " wrist anatomical frame is uncalibrated")
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=destination.name+".staging-", dir=str(destination.parent)))
    report = {"schema": "ego-delivery-v1", "source": origin, "session_id": meta.get("session_id"),
              "strict_compliant": False, "warnings": warnings, "config": cfg,
              "imu": imu_report, "head_rigid_id": head_id, "repeated_hand_rows": repeats,
              "original_primary_frames": len(target), "selected_primary_frames": len(indices), "episodes": []}
    try:
        (staging/"calibration").mkdir()
        report["calibration_provenance"] = {}
        for name in ("camera_calibration", "camera_extrinsic", "handeye"):
            path = calibration_file(root, name, cfg)
            if path.is_file():
                content = path.read_bytes()
                (staging/"calibration"/(name+".json")).write_bytes(content)
                report["calibration_provenance"][name] = {
                    "source": str(path) if not source_origin or name in cfg["calibration_files"] else origin+"!/calibration/"+name+".json",
                    "sha256": hashlib.sha256(content).hexdigest(),
                    "explicit_override": name in cfg["calibration_files"]}
        for number, selected in enumerate(groups):
            out = staging if cfg["unified_directory"] else staging/("episode_%04d" % number)
            (out/"imu").mkdir(parents=True)
            lo, hi = int(target[selected[0]]), int(target[selected[-1]])
            # Include measured-grid samples bracketing the selected image interval.
            if len(imu_t):
                a = max(0, int(np.searchsorted(imu_t, lo, side="right"))-1)
                b = min(len(imu_t), int(np.searchsorted(imu_t, hi, side="left"))+1)
            else:
                a = b = 0
            csv_path = out/"imu"/(cfg["imu_name"]+".csv")
            with open(csv_path, "w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f); writer.writerow(CSV_COLUMNS)
                for t, ac, gy in zip(imu_t[a:b], accel[a:b], gyro[a:b]):
                    writer.writerow([int(t)]+[format(float(x), ".17g") for x in np.r_[ac, gy]])
            cn, en, clips, subs, subclips = instructions(meta, cfg, selected, len(target))
            if not all(en):
                warnings.append("English task instructions missing in episode %04d" % number)
            if not any(subs):
                warnings.append("L2 action/subtask annotations not supplied in episode %04d" % number)
            episode = {"directory": destination.name if cfg["unified_directory"] else out.name, "start_ns": lo, "end_ns": hi,
                       "primary_frames": len(selected), "imu_rows": b-a, "cameras": {}}
            if cfg["compact_directory"]:
                episode["recording_metadata"] = meta
                episode["imu_processing"] = imu_report
                episode["quality"] = read_json(root/"quality/quality_report.json", {})
            manifest = []
            hdf_name = (destination.name if destination.name.startswith("episode_") else "episode_data")+".hdf5" if cfg["compact_directory"] else ("episode_data.hdf5" if cfg["unified_directory"] else out.name+".hdf5")
            with h5py.File(out/hdf_name, "w") as f:
                f.attrs["delivery_schema"] = "ego-delivery-v1"
                f.attrs["mocap_timestamp_offset_ms"] = cfg["_mocap_timestamp_offset_ms"]
                f.attrs["strict_compliant"] = False
                basic = {"data_source": cfg["data_source"], "embodiment": cfg["embodiment"],
                         "fps": float(meta.get("fps", {}).get("video", 30)),
                         "trajectory_index": meta.get("session_uuid") or meta.get("episode_id") or meta.get("session_id"),
                         "num_frames": len(selected), "instruction_sub_camera": cfg["camera_names"][str(primary["camera"])],
                         "task_horizon": cfg["task_horizon"], "has_multi_task": len(cn)>1,
                         "has_language_instruction_sub": any(subs), "has_undistorted_frame": False,
                         "has_hand_usage": False, "has_point_cloud": False, "has_body_state": False,
                         "has_imu": b>a, "imu_rate": ((b-a-1)*1e9/(int(imu_t[b-1])-int(imu_t[a])) if b-a>1 else 0.0),
                         "has_original_data": False, "has_event_annotation": False,
                         "joint_names": names, "finger_names": ["thumb", "index", "middle", "ring", "pinky"]}
                if cfg["task_success"] is not None:
                    basic["task_success"] = bool(cfg["task_success"])
                for key, value in basic.items():
                    dataset(f, "meta_info/"+key, value)
                dataset(f, "meta_info/joint_links", links, "int64")
                for group in ("collector_info", "geo_info"):
                    f.require_group("meta_info/"+group)
                    for key, value in cfg[group].items():
                        dataset(f, "meta_info/"+group+"/"+key, value)
                dataset(f, "meta_info/operator_info/hand_state", json.dumps({"method": "raw mocap; linear/SLERP", "head_id": head_id, "max_gap_ms": cfg["max_state_gap_ms"]}))
                dataset(f, "meta_info/operator_info/caption", "recorded task snapshot or explicit frame annotations; no generated translation")
                for key, value in zip(("language_instruction_cn", "language_instruction_en", "language_instruction_clips",
                                       "language_instruction_sub_cn", "language_instruction_sub_clips"), (cn, en, clips, subs, subclips)):
                    dataset(f, key, value)
                p, q = convert_pose(hp[selected], hq[selected], world, head_local)
                valid_head = hv[selected] & hqv[selected]
                p[~valid_head] = np.nan
                q[~valid_head] = np.nan
                dataset(f, "head_state/valid", valid_head)
                dataset(f, "provenance/imu_support_valid", imu_labels[selected] >= 0)
                dataset(f, "head_state/pos", p, "float64"); dataset(f, "head_state/ori", q, "float64")
                dataset(f, "time_stamp/head_state", target[selected], "int64")
                dataset(f, "time_stamp/hand_state", target[selected], "int64")
                dataset(f, "provenance/primary_source_frame_index", selected, "int64")
                # Keep source-rate support independent of primary-camera frame loss.
                video_lo = min(int(ts[0]) for ts in camera_times.values() if len(ts)) if cfg["preserve_recording"] else lo
                video_hi = max(int(ts[-1]) for ts in camera_times.values() if len(ts)) if cfg["preserve_recording"] else hi
                start = max(0, int(np.searchsorted(times, video_lo))-1)
                stop = min(len(times), int(np.searchsorted(times, video_hi, side="right"))+1)
                source_indices = np.arange(start, stop)
                source_times = times[source_indices]
                triangle_samples = export_triangle_iron(root, out,
                    0 if cfg["preserve_recording"] else start,
                    len(times) if cfg["preserve_recording"] else stop,
                    cfg["_mocap_clock_mapping"], world.tolist())
                if triangle_samples:
                    episode["triangle_iron"] = {"file": "triangle_iron_pose.json", "samples": triangle_samples,
                                               "timestamp_clock": "original mocap device"}
                episode["mocap_state"] = {"samples": len(source_indices), "clock": "camera-aligned; mapping applied once",
                    "source_row_range": [start, stop], "boundary_support_samples": True,
                    "max_gap_ms": cfg["max_state_gap_ms"], "position_unit": "m", "quaternion_order": "xyzw"}
                dataset(f, "time_stamp/mocap_state", source_times, "int64")
                dataset(f, "mocap_state/segment", np.asarray(segments)[source_indices], "int64")
                dataset(f, "mocap_state/source_row_index", source_indices, "int64")
                f["mocap_state"].attrs["max_gap_ns"] = int(cfg["max_state_gap_ms"]*1e6)
                f["mocap_state"].attrs["clock"] = "camera-aligned nanoseconds; mocap clock mapping applied once"
                f["mocap_state"].attrs["position_unit"] = "m"
                f["mocap_state"].attrs["quaternion_order"] = "xyzw"
                sp, sq = convert_pose(head[0][source_indices], head[1][source_indices], world, head_local)
                sv = head[2][source_indices]
                sp[~sv] = np.nan; sq[~sv] = np.nan
                for key, value in (("pos", sp), ("ori", sq), ("valid", sv)):
                    dataset(f, "mocap_state/head/"+key, value)
                for side, (raw_p, raw_q, pv, qv, cv, ck) in hands.items():
                    p, valid = interpolate(times, raw_p, target[selected], pv, int(cfg["max_state_gap_ms"]*1e6), segments=segments)
                    q, ori_valid = interpolate(times, raw_q, target[selected], qv, int(cfg["max_state_gap_ms"]*1e6), True, segments)
                    _, confidence_valid = interpolate(times, raw_p, target[selected], cv, int(cfg["max_state_gap_ms"]*1e6), segments=segments)
                    dataset(f, "hand_state/"+side+"/confidence_valid", confidence_valid)
                    _, confidence_known = interpolate(times, raw_p, target[selected], ck & pv, int(cfg["max_state_gap_ms"]*1e6), segments=segments)
                    dataset(f, "hand_state/"+side+"/confidence_known", confidence_known)
                    # Wrist must have trustworthy orientation whenever its position is valid.
                    wrist = names.index("wrist")
                    valid[:, wrist] &= ori_valid[:, wrist]
                    ori_valid &= valid
                    local = transform(cfg["wrist_from_anatomical"][side], side+" wrist") if side in cfg["wrist_from_anatomical"] else None
                    # Position-only points must not lose their position through NaN orientation.
                    p = p @ world[:3,:3].T + world[:3,3]
                    q = qmul(matrixq(world[:3,:3]), q)
                    if local is not None:
                        pp, qq = convert_pose((p[:, wrist]-world[:3,3]) @ world[:3,:3],
                                              qmul(matrixq(world[:3,:3].T), q[:, wrist]), world, local)
                        p[:, wrist], q[:, wrist] = pp, qq
                    p[~valid] = np.nan; q[~ori_valid] = np.nan
                    for key, value in (("pos", p), ("ori", q), ("valid", valid), ("ori_valid", ori_valid)):
                        dataset(f, "hand_state/"+side+"/"+key, value)
                    f["hand_state/"+side+"/valid"].attrs["meaning"] = "usable coordinates, not physical tracking certification"
                    episode.setdefault("hand_joint_support", {})[side] = {
                        "names": names, "coordinate_valid_frames": valid.sum(axis=0).tolist(),
                        "confidence_valid_frames": confidence_valid.sum(axis=0).tolist()}
                    # Apply exactly the same spatial transforms to source-rate states.
                    sp = raw_p[source_indices] @ world[:3,:3].T + world[:3,3]
                    sq = qmul(matrixq(world[:3,:3]), raw_q[source_indices])
                    sv = pv[source_indices].copy()
                    so = qv[source_indices].copy()
                    sv[:, wrist] &= so[:, wrist]
                    so &= sv
                    if local is not None:
                        sp[:, wrist], sq[:, wrist] = convert_pose(raw_p[source_indices, wrist],
                            raw_q[source_indices, wrist], world, local)
                    sp[~sv] = np.nan; sq[~so] = np.nan
                    for key, value in (("pos", sp), ("ori", sq), ("valid", sv), ("ori_valid", so),
                                       ("confidence_valid", cv[source_indices]), ("confidence_known", ck[source_indices] & pv[source_indices])):
                        dataset(f, "mocap_state/hand/"+side+"/"+key, value)
                    f["mocap_state/hand/"+side+"/valid"].attrs["meaning"] = "usable coordinates, not physical tracking certification"
                dataset(f, "imu/data/"+cfg["imu_name"], "imu/"+cfg["imu_name"]+".csv")
                for key, value in cfg["imu_calibration"].items():
                    dataset(f, "imu/calibration/"+cfg["imu_name"]+"/"+key, value)
                frame_names = []
                for camera in cameras:
                    from .workload import wait_for_capture_idle
                    wait_for_capture_idle()
                    i = camera["camera"]; ts = camera_times[i]
                    chosen = np.flatnonzero((ts >= lo) & (ts <= hi))
                    if cfg["preserve_recording"]:
                        chosen = np.arange(len(ts))
                    if i == primary["camera"]:
                        chosen = selected
                    if not len(chosen):
                        continue
                    name = cfg["camera_names"][str(i)]
                    frame_names.append(name)
                    dataset(f, "time_stamp/frame/"+name, ts[chosen], "int64")
                    dataset(f, "provenance/source_frame_index/"+name, chosen, "int64")
                    source_rows = camera["timestamps"]
                    if all("frame" in row for row in source_rows):
                        dataset(f, "provenance/source_frame_id/"+name,
                                [source_rows[int(index)]["frame"] for index in chosen], "int64")
                    frame_gaps = np.maximum(np.rint(np.diff(ts[chosen]) / (1e9/basic["fps"])).astype("int64")-1, 0)
                    dataset(f, "provenance/missing_frames_before/"+name, np.r_[0, frame_gaps], "int64")
                    (out/"rgb").mkdir(exist_ok=True)
                    source = root/("rgb/cam%d.avi" % i)
                    if cfg["unified_directory"]:
                        rel = "rgb/"+name+".avi" if cfg["compact_directory"] else "rgb/cam%d.avi" % i
                        try:
                            os.link(source, out/rel)
                        except OSError:
                            shutil.copyfile(source, out/rel)
                        dataset(f, "video_link/"+name, rel)
                        manifest.append({"file": rel, "source_camera": i, "frames": len(chosen)})
                    elif cfg["video_format"] == "mp4":
                        # MP4 模式：每相机一个视频，不提取逐帧图像
                        encode_video(root, out, i, chosen, name, basic["fps"])
                        rel = "rgb/"+name+".mp4"
                        dataset(f, "video_link/"+name, rel)
                        manifest.append({"file": rel, "source_camera": i,
                                         "frames": len(chosen), "url": urls.get(out.name+"/"+rel)})
                    elif cfg["video_format"] == "avi":
                        # AVI 模式：直接复制原始 MJPEG AVI，零转码、零裁剪
                        shutil.copyfile(str(source), str(out/"rgb"/(name+".avi")))
                        rel = "rgb/"+name+".avi"
                        dataset(f, "video_link/"+name, rel)
                        manifest.append({"file": rel, "source_camera": i,
                                         "frames": len(chosen), "url": urls.get(out.name+"/"+rel)})
                    else:
                        crop_video(root, out, i, chosen, name, basic["fps"])
                        dataset(f, "video_link/"+name, "rgb/"+name+".avi")
                        original, undistorted, new_k, files = image_frames(root, out, i, chosen, name, cfg, calibs.get(i), urls)
                        manifest.extend(files)
                        if original:
                            dataset(f, "distorted_frame/"+name, original)
                            dataset(f, "time_stamp/distorted_frame/"+name, ts[chosen], "int64")
                        if undistorted:
                            dataset(f, "frame/"+name, undistorted)
                            dataset(f, "camera_intrinsics/"+name, new_k, "float64")
                    if i in calibs:
                        intr = calibs[i]["intrinsic"]
                        k = [[intr["fx"],0,intr["cx"]], [0,intr["fy"],intr["cy"]], [0,0,1]]
                        dataset(f, "distorted_camera_intrinsics/"+name, k, "float64")
                        d = calibs[i]["distortion"]
                        model = "equidistant" if d["model"] in ("kannala_brandt4", "equidistant") else "radtan"
                        coeffs = [d.get("k%d" % j, 0) for j in range(1,5)] if model == "equidistant" else [d.get(j,0) for j in ("k1","k2","p1","p2","k3")]
                        dataset(f, "camera_params/"+name+"/distortion_model", model)
                        dataset(f, "camera_params/"+name+"/distortion_coeffs", coeffs, "float64")
                        dataset(f, "camera_params/"+name+"/encoding", "jpeg")
                        dataset(f, "camera_params/"+name+"/width", intr["width"])
                        dataset(f, "camera_params/"+name+"/height", intr["height"])
                    rigid = ext.get("cameras", {}).get(str(i))
                    t_cam0_camera = None
                    if rigid:
                        t_cam0_camera = np.eye(4)
                        t_cam0_camera[:3,:3] = np.asarray(rigid["rot"]).reshape((3,3))
                        t_cam0_camera[:3,3] = np.asarray(rigid["trans"])/1000
                        t_cam0_camera = transform(t_cam0_camera, "SDK camera extrinsic")
                    elif i == 0:
                        t_cam0_camera = np.eye(4)
                    if camera_head is not None and t_cam0_camera is not None:
                        cp, cv = interpolate(times, head[0], ts[chosen], head[2], int(cfg["max_state_gap_ms"]*1e6), segments=segments)
                        cq, cqv = interpolate(times, head[1], ts[chosen], head[2], int(cfg["max_state_gap_ms"]*1e6), True, segments)
                        supported = cv & cqv
                        if not supported.all():
                            warnings.append("Camera %s world trajectory has unsupported rows; marked invalid" % name)
                        mats = np.tile(np.eye(4), (len(chosen),1,1))
                        mats[:,:3,:3], mats[:,:3,3] = qmatrix(cq), cp
                        poses = world @ mats @ camera_head @ t_cam0_camera
                        poses[~supported] = np.nan
                        dataset(f, "camera_extrinsics/"+name, poses, "float64")
                        dataset(f, "provenance/camera_extrinsics_valid/"+name, supported)
                    source_ref = origin+"!/rgb/cam%d.avi" % i if source_origin else str(source)
                    episode["cameras"][name] = {"frames": len(chosen), "source_video": rel if cfg["compact_directory"] else source_ref,
                                                       "source_frame_indices": chosen.tolist()}
                dataset(f, "meta_info/frame_name", frame_names)
                f["meta_info/has_undistorted_frame"][()] = "frame" in f and len(f["frame"]) == len(frame_names)
                # SDK transforms are all referenced to cam0; support a different primary camera.
                main = ext.get("cameras", {}).get(str(primary["camera"]))
                tm = np.eye(4) if primary["camera"] == 0 else None
                if main:
                    tm = np.eye(4); tm[:3,:3] = np.asarray(main["rot"]).reshape(3,3); tm[:3,3] = np.asarray(main["trans"])/1000
                    tm = transform(tm, "primary camera")
                if tm is not None:
                    for index, rigid in ext.get("cameras", {}).items():
                        name = cfg["camera_names"].get(index)
                        if name not in frame_names or int(index) == primary["camera"]:
                            continue
                        tc = np.eye(4); tc[:3,:3] = np.asarray(rigid["rot"]).reshape(3,3); tc[:3,3] = np.asarray(rigid["trans"])/1000
                        dataset(f, "cam2cam_extrinsic/"+name, np.linalg.inv(tm) @ transform(tc, "camera"), "float64")
                for kind, rigid in ext.get("imu", {}).items():
                    if kind != "accel":
                        continue
                    ti = np.eye(4); ti[:3,:3] = np.asarray(rigid["rot"]).reshape(3,3); ti[:3,3] = np.asarray(rigid["trans"])/1000
                    for index, rigid_camera in ext.get("cameras", {}).items():
                        name = cfg["camera_names"].get(index)
                        if name not in frame_names:
                            continue
                        tc = np.eye(4); tc[:3,:3] = np.asarray(rigid_camera["rot"]).reshape(3,3); tc[:3,3] = np.asarray(rigid_camera["trans"])/1000
                        dataset(f, "imu/camera_extrinsic/"+cfg["imu_name"]+"/"+name,
                                np.linalg.inv(transform(tc,"camera")) @ transform(ti,"IMU"), "float64")
                dataset(f, "notes", json.dumps({"warnings": warnings, "imu_processing": imu_report,
                                                "source": origin, "video_processing": "lossless MJPEG frame-selection remux"}, ensure_ascii=False))
            write_json(out/"images_manifest.json", manifest)
            write_json(out/"source_manifest.json", episode)
            from .validation import validate_episode
            validation = validate_episode(out)
            write_json(out/"validation_report.json", validation)
            if validation["errors"]:
                raise ValueError("Generated episode failed validation: " + "; ".join(validation["errors"]))
            warnings.extend(validation["warnings"])
            episode["structural_validation_passed"] = True
            report["episodes"].append(episode)
            if progress:
                progress(number+1, len(groups))
        report["warnings"] = list(dict.fromkeys(warnings))
        if cfg["strict"] and report["warnings"]:
            raise ValueError("Strict delivery rejected: " + "; ".join(report["warnings"]))
        write_json(staging/"processing_report.json", report)
        write_json(staging/"source_metadata.json", meta)
        write_json(staging/"delivery_config.json", cfg)
        documentation = Path(__file__).resolve().parent.parent/"POSTPROCESSING.md"
        if documentation.is_file():
            shutil.copyfile(documentation, staging/"FORMAT.md")
        if cfg["compact_directory"]:
            from .layout import state_root
            from . import episodes
            state = state_root(root)
            state.mkdir(parents=True, exist_ok=True)
            for file in root.rglob("*.json"):
                relative = file.relative_to(root)
                if relative.parts[0] == ".tos_checkpoints" or relative.as_posix() == "triangle_iron_pose.json":
                    continue
                target_file = state/relative
                target_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(file, target_file)
            timestamp_file = state/"rgb/frame_timestamps.json"
            timestamps = read_json(timestamp_file, {})
            for camera in timestamps.get("cameras", []):
                camera["video"] = cfg["camera_names"][str(camera["camera"])]+".avi"
            write_json(timestamp_file, timestamps)
            # Only the validated payload survives; application state is not uploaded.
            for name in ("calibration", "processing_report.json", "source_metadata.json", "delivery_config.json", "FORMAT.md"):
                file = staging/name
                if file.is_dir():
                    shutil.rmtree(file)
                elif file.exists():
                    file.unlink()
            write_json(state/"processing_report.json", report)
            backup = root.with_name(root.name+".raw-backup")
            with episodes.CACHE_LOCK:
                entry = episodes.CACHE.pop((root.parent.name, root.name), None)
                if entry:
                    for camera in entry["cams"]:
                        camera["fh"].close()
                os.replace(root, backup)
                try:
                    os.replace(staging, root)
                except BaseException:
                    os.replace(backup, root)
                    raise
            shutil.rmtree(backup)
        elif cfg["unified_directory"]:
            # Publish derived files only; raw streams remain authoritative and unchanged.
            for file in sorted(staging.rglob("*")):
                if not file.is_file():
                    continue
                relative = file.relative_to(staging)
                target_file = destination/relative
                if relative.parts[0] == "rgb":
                    continue
                if relative.parts[0] == "calibration" and target_file.exists():
                    continue
                target_file.parent.mkdir(parents=True, exist_ok=True)
                if relative.name != "processing_report.json":
                    os.replace(file, target_file)
            os.replace(staging/"processing_report.json", destination/"processing_report.json")
            shutil.rmtree(staging)
        else:
            os.replace(staging, destination)
        return report
    except BaseException:
        shutil.rmtree(staging)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("session", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--no-images", action="store_true")
    args = parser.parse_args()
    cfg = read_json(args.config, {}) if args.config else None
    if args.no_images:
        if cfg is None:
            if args.session.is_file():
                from .audit import SessionSource
                with SessionSource(args.session) as source:
                    cfg = source.read_json("calibration/delivery_config.json", {})
            else:
                cfg = read_json(args.session/"calibration/delivery_config.json", {})
        cfg["images"] = False
    report = convert_session(args.session, args.output, cfg)
    print(json.dumps({"output": str(args.output), "episodes": len(report["episodes"]), "warnings": report["warnings"]}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
