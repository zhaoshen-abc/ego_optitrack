# -*- coding: utf-8 -*-
"""录制后处理：时间对齐、手部/头部姿态提取、空间对齐、质量检查。"""
import bisect
import json
import math
import os

from . import config, state, util


# --------------------------------------------------------------------- 数学
def q_conj(q):
    return [-q[0], -q[1], -q[2], q[3]]


def q_mul(a, b):
    ax, ay, az, aw = a
    bx, by, bz, bw = b
    return [
        aw * bx + ax * bw + ay * bz - az * by,
        aw * by - ax * bz + ay * bw + az * bx,
        aw * bz + ax * by - ay * bx + az * bw,
        aw * bw - ax * bx - ay * by - az * bz,
    ]


def q_rotate(q, v):
    x, y, z, w = q
    vx, vy, vz = v
    # t = 2 * cross(q.xyz, v)
    tx = 2 * (y * vz - z * vy)
    ty = 2 * (z * vx - x * vz)
    tz = 2 * (x * vy - y * vx)
    return [vx + w * tx + (y * tz - z * ty),
            vy + w * ty + (z * tx - x * tz),
            vz + w * tz + (x * ty - y * tx)]


def mat4_apply(m, p):
    x, y, z = p
    return [m[0][0] * x + m[0][1] * y + m[0][2] * z + m[0][3],
            m[1][0] * x + m[1][1] * y + m[1][2] * z + m[1][3],
            m[2][0] * x + m[2][1] * y + m[2][2] * z + m[2][3]]


def percentile(values, p):
    if not values:
        return 0.0
    values = sorted(values)
    k = min(len(values) - 1, max(0, int(round((p / 100.0) * (len(values) - 1)))))
    return values[k]


def rigid_pose(row, rid):
    if rid is None:
        return None, None, False
    rb = (row.get("rigids") or {}).get(str(rid))
    if not rb or not rb.get("track") or not rb.get("q") or not rb.get("p"):
        return None, None, False
    return rb["p"], rb["q"], True


def marker_ok(row, rid):
    rb = (row.get("rigids") or {}).get(str(rid)) or {}
    return bool(rb.get("markers")) and all(m for m in rb.get("markers"))


def _tracked_ratio(mocap, rid):
    total = ok = 0
    for row in mocap:
        total += 1
        rb = (row.get("rigids") or {}).get(str(rid)) or {}
        if rb.get("track") and rb.get("p"):
            ok += 1
    return ok / total if total else 0.0


def hand_sides(row):
    """从 hands（customSkeleton 灵巧手）按名称分出左右手骨骼列表。"""
    out = {}
    for hd in row.get("hands") or []:
        bones = hd.get("bones") or []
        if not bones:
            continue
        nm = str(hd.get("name") or "").lower()
        if "左" in nm or "left" in nm:
            side = "left"
        elif "右" in nm or "right" in nm:
            side = "right"
        else:
            continue
        if side not in out:
            out[side] = bones
    return out


def resolve_head_rigid(meta, mocap):
    """录制时的绑定可能过期（刚体编号在动捕软件里变过），按名称/跟踪比例自动纠正。"""
    bound = (meta.get("rigid_roles") or {}).get("head")
    names = meta.get("rigid_names") or {}
    if not names:
        names = {str(r.get("id")): r.get("name") or ""
                 for r in (state.get_state().get("rigids") or [])}
    if bound is not None and _tracked_ratio(mocap, bound) >= 0.5:
        return bound
    for rid, name in names.items():
        low = str(name).lower()
        if any(k in low for k in ("头", "head", "helmet")) and _tracked_ratio(mocap, rid) >= 0.3:
            return int(rid)
    stats = {}
    for row in mocap:
        for rid, rb in (row.get("rigids") or {}).items():
            s = stats.setdefault(rid, [0, 0])
            s[1] += 1
            if rb.get("track") and rb.get("p"):
                s[0] += 1
    if stats:
        rid, (ok, total) = max(stats.items(), key=lambda kv: kv[1][0] / max(1, kv[1][1]))
        if total and ok / total >= 0.5:
            return int(rid)
    return bound


# --------------------------------------------------------------------- 主流程
def analyze_session(root, meta):
    settings = config.load_settings()
    settings.update(util.read_json(os.path.join(root, "calibration", "quality_config.json"), {}) or {})
    roles = meta.get("rigid_roles") or {}
    left_id = roles.get("left_hand")
    right_id = roles.get("right_hand")

    mocap_path = os.path.join(root, "mocap", "frames.jsonl")
    mocap = []
    if os.path.isfile(mocap_path):
        with open(mocap_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    mocap.append(json.loads(line))
                except Exception:
                    continue
    mocap_t = [m["t"] for m in mocap]
    head_id = resolve_head_rigid(meta, mocap)

    rgb = util.read_json(os.path.join(root, "rgb", "frame_timestamps.json"), {}) or {}
    cameras = rgb.get("cameras") or []
    duration = float(meta.get("duration") or 0.0)

    # ---- 1. 时间对齐：每个相机帧 -> 最近邻动捕帧
    sync_cameras = []
    all_errors = []
    cam0_times = []
    for cam in cameras:
        frames = cam.get("timestamps") or []
        if cam.get("camera") == 0:
            cam0_times = [f["t"] for f in frames]
        errs = []
        for f in frames:
            idx = nearest_index(mocap_t, f["t"])
            if idx is None:
                continue
            errs.append(abs(mocap[idx]["t"] - f["t"]) * 1000.0)
        all_errors.extend(errs)
        sync_cameras.append({
            "camera": cam.get("camera"),
            "stream_name": cam.get("stream_name"),
            "video": cam.get("video"),
            "frames": len(frames),
            "matched": len(errs),
            "mean_ms": round(mean(errs), 2),
            "p95_ms": round(percentile(errs, 95), 2),
            "max_ms": round(max(errs), 2) if errs else 0.0,
            "ok": bool(errs) and percentile(errs, 95) <= settings["sync_p95_limit_ms"],
        })

    limit = float(settings["sync_p95_limit_ms"])
    overall_ok = bool(all_errors) and percentile(all_errors, 95) <= limit
    util.write_json(os.path.join(root, "alignment", "sync_result.json"), {
        "schema": "ego-sync-v1",
        "session_id": meta.get("session_id"),
        "method": "software-nearest-neighbor",
        "note": "手部工装无同步脉冲，采用主机接收时间做最近邻对齐；误差为视频帧与最近动捕帧的时间差",
        "mocap_hz": config.MOCAP_FPS,
        "video_fps": config.CAM_FPS,
        "mocap_frames": len(mocap),
        "cameras": sync_cameras,
        "mean_ms": round(mean(all_errors), 2),
        "p95_ms": round(percentile(all_errors, 95), 2),
        "max_ms": round(max(all_errors), 2) if all_errors else 0.0,
        "limit_ms": limit,
        "ok": overall_ok,
    })

    # ---- 2. 每帧姿态（以 cam0 时间轴为准，30fps）
    timeline = cam0_times or ([m["t"] for m in mocap][::4] if mocap else [])
    head_frames, left_frames, right_frames, spatial = [], [], [], []
    joint_frames = {"left": [], "right": []}
    left_in_frame = 0
    marker_missing = 0
    marker_total = 0
    hand_left_ok = hand_right_ok = hand_frames = worn_frames = 0
    intrinsics = util.read_json(os.path.join(root, "calibration", "camera_intrinsic.json"), {}) or {}
    extrinsic = util.read_json(os.path.join(root, "calibration", "extrinsic_transform.json"), {}) or {}
    ext_m = extrinsic.get("matrix") or [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]]
    proj_ready = all(k in intrinsics for k in ("fx", "fy", "cx", "cy")) and (
        head_id is not None and (left_id is not None or right_id is not None))

    for i, t in enumerate(timeline):
        idx = nearest_index(mocap_t, t)
        row = mocap[idx] if idx is not None else {}
        hp, hq, hvalid = rigid_pose(row, head_id)
        lp, lq, lvalid = rigid_pose(row, left_id)
        rp, rq, rvalid = rigid_pose(row, right_id)
        # 手部骨骼（customSkeleton）：腕关节充当 30fps 手部位姿，22 关节全量输出
        hb = hand_sides(row)
        if hb.get("left") and not lvalid:
            lp = hb["left"][0].get("p")
            lq = hb["left"][0].get("q")
            lvalid = bool(lp and lq)
        if hb.get("right") and not rvalid:
            rp = hb["right"][0].get("p")
            rq = hb["right"][0].get("q")
            rvalid = bool(rp and rq)
        for side in ("left", "right"):
            joints = hb.get(side) or []
            joint_frames[side].append({
                "frame": i, "t": round(t, 4), "mocap_frame": row.get("frame"),
                "valid": bool(joints),
                "joints": [{"id": j.get("id"), "name": j.get("name"),
                            "p": j.get("p"), "q": j.get("q")} for j in joints],
            })
        head_frames.append({"frame": i, "t": round(t, 4), "mocap_frame": row.get("frame"),
                            "valid": hvalid, "position": hp, "quaternion": hq})
        left_frames.append({"frame": i, "t": round(t, 4), "mocap_frame": row.get("frame"),
                            "valid": lvalid, "position": lp, "quaternion": lq})
        right_frames.append({"frame": i, "t": round(t, 4), "mocap_frame": row.get("frame"),
                             "valid": rvalid, "position": rp, "quaternion": rq})
        marker_rid = left_id if left_id is not None else head_id
        if hvalid:
            worn_frames += 1
            if marker_rid is not None:
                marker_total += 1
                if not marker_ok(row, marker_rid):
                    marker_missing += 1

            hands = row.get("hands") or []
            if hands:
                hand_frames += 1
            for hd in hands:
                if not hd.get("bones"):
                    continue
                nm = str(hd.get("name") or "").lower()
                if "左" in nm or "left" in nm:
                    hand_left_ok += 1
                elif "右" in nm or "right" in nm:
                    hand_right_ok += 1

        rel = {"frame": i, "t": round(t, 4), "left": None, "right": None}
        if hvalid and hq:
            if lvalid and lq:
                rel["left"] = relative_pose(hp, hq, lp, lq)
            if rvalid and rq:
                rel["right"] = relative_pose(hp, hq, rp, rq)
        spatial.append(rel)
        if proj_ready and hvalid:
            inside = False
            for p, q, ok in ((lp, lq, lvalid), (rp, rq, rvalid)):
                if not ok:
                    continue
                relative = relative_pose(hp, hq, p, q)
                cam_p = mat4_apply(ext_m, relative["position"])
                if project_inside(cam_p, intrinsics):
                    inside = True
            if inside:
                left_in_frame += 1

    write_pose_file(os.path.join(root, "hand_gt", "left_hand_pose.json"),
                    "left", left_id, left_frames,
                    "customSkeleton" if any(f["valid"] for f in joint_frames["left"])
                    else "rigid")
    write_pose_file(os.path.join(root, "hand_gt", "right_hand_pose.json"),
                    "right", right_id, right_frames,
                    "customSkeleton" if any(f["valid"] for f in joint_frames["right"])
                    else "rigid")
    for side in ("left", "right"):
        names = []
        for f in joint_frames[side]:
            if f["joints"]:
                names = [j["name"] for j in f["joints"]]
                break
        util.write_json(os.path.join(root, "hand_gt", "%s_hand_joints.json" % side), {
            "schema": "ego-hand-joints-v1",
            "side": side,
            "fps": config.CAM_FPS,
            "joint_count": len(names),
            "joint_names": names,
            "note": "手部关节位姿（骨骼坐标，单位 mm，四元数 x,y,z,w）",
            "frames": joint_frames[side],
        })
    write_pose_file(os.path.join(root, "head_pose", "head_pose.json"),
                    "head", head_id, head_frames)
    util.write_json(os.path.join(root, "alignment", "spatial_alignment.json"), {
        "schema": "ego-spatial-v1",
        "session_id": meta.get("session_id"),
        "head_rigid": head_id,
        "note": "手部相对头环的位姿（头环坐标系），单位 mm",
        "frames": spatial,
    })

    # ---- 3. 质量检查
    items = []
    if meta.get("recording_error"):
        items.append(check("recording_io", "录制写入完整", 0.0, 1.0, 1.0,
                           str(meta["recording_error"])))
    expected = duration * config.CAM_FPS
    ratios = []
    for cam in cameras:
        n = len(cam.get("timestamps") or [])
        if expected > 0:
            ratios.append(n / expected)
    rgb_ratio = min(ratios) if ratios else 0.0
    items.append(check("rgb_complete", "RGB 视频完整", rgb_ratio,
                       0.90, 0.85, "四个相机按 30fps 应有 %.0f 帧/路，实际最少 %.0f 帧/路" % (
                           expected, expected * rgb_ratio)))

    head_valid = [1 if f["valid"] else 0 for f in head_frames]
    longest = longest_true_run(head_valid)
    total_n = max(1, len(head_valid))
    head_ratio = longest / total_n
    items.append(check("head_pose", "头环位姿完整", head_ratio, 0.9, 0.7,
                       "最长连续有效段占 %.1f%%（佩戴时长 %.1f%%，刚体 %s%s）" % (
                           100.0 * head_ratio, 100.0 * worn_frames / total_n, head_id,
                           "" if head_id == (roles.get("head")) else "，按名称/跟踪自动匹配")))

    if head_id is None:
        items.append(skip("head_role", "头环刚体绑定", "未在设置中绑定头环刚体"))
    timeline_n = max(1, worn_frames)
    if left_id is None and right_id is None:
        if hand_frames:
            hratio = min(1.0, max(hand_left_ok, hand_right_ok) / timeline_n)
            items.append(check("hand_gt", "手部骨骼完整", hratio, 0.95, 0.85,
                               "左手 %.1f%% · 右手 %.1f%% 的帧有骨骼数据" % (
                                   100.0 * hand_left_ok / timeline_n,
                                   100.0 * hand_right_ok / timeline_n)))
        else:
            items.append(skip("hand_gt", "手部 GT 完整", "录制中未收到手部/骨骼数据"))
        items.append(skip("hand_in_frame", "手部出现在画面内", "未绑定位姿或缺少标定参数"))
    else:
        hratio = ratio([f["valid"] for f in left_frames] + [f["valid"] for f in right_frames])
        items.append(check("hand_gt", "手部 GT 完整", hratio, 0.95, 0.85,
                           "有效手部姿态占比 %.1f%%" % (hratio * 100)))
        if proj_ready:
            r = left_in_frame / max(1, len(timeline))
            items.append(check("hand_in_frame", "手部出现在画面内", r, 0.6, 0.3,
                               "按头环位姿与相机内参估算，%.1f%% 的帧中手部位于画面内" % (r * 100)))
        else:
            items.append(skip("hand_in_frame", "手部出现在画面内", "缺少相机内参/外参标定"))

    if marker_total:
        miss = marker_missing / marker_total
        items.append(check("marker_loss", "Marker 丢失率", 1.0 - miss, 0.95, 0.8,
                           "Marker 缺失帧占比 %.1f%%" % (miss * 100)))
    else:
        items.append(skip("marker_loss", "Marker 丢失率", "录制中无刚体 Marker 数据"))

    items.append(check("sync", "时间同步", 1.0 if overall_ok else 0.0, 0.5, 0.5,
                       "最近邻误差 P95 %.1f ms（阈值 %.0f ms）" % (
                           percentile(all_errors, 95), limit)))
    items.append(check("duration", "有效时长", duration, float(settings["min_duration_s"]),
                       float(settings["min_duration_s"]), "本次录制 %.1f 秒" % duration))

    statuses = [it["status"] for it in items]
    overall = "fail" if "fail" in statuses else ("warn" if "warn" in statuses else "pass")
    util.write_json(os.path.join(root, "quality", "quality_report.json"), {
        "schema": "ego-quality-v1",
        "session_id": meta.get("session_id"),
        "generated_at": util.now_iso(),
        "overall": overall,
        "items": items,
    })
    return overall


# --------------------------------------------------------------------- 辅助
def nearest_index(sorted_ts, t):
    if not sorted_ts:
        return None
    i = bisect.bisect_left(sorted_ts, t)
    if i <= 0:
        return 0
    if i >= len(sorted_ts):
        return len(sorted_ts) - 1
    return i if (sorted_ts[i] - t) <= (t - sorted_ts[i - 1]) else i - 1


def mean(values):
    return sum(values) / len(values) if values else 0.0


def ratio(flags):
    return sum(1 for x in flags if x) / len(flags) if flags else 0.0


def longest_true_run(flags):
    best = cur = 0
    for x in flags:
        cur = cur + 1 if x else 0
        if cur > best:
            best = cur
    return best


def relative_pose(hp, hq, p, q):
    delta = [p[0] - hp[0], p[1] - hp[1], p[2] - hp[2]]
    return {
        "position": [round(v, 3) for v in q_rotate(q_conj(hq), delta)],
        "quaternion": [round(v, 5) for v in q_mul(q_conj(hq), q)],
    }


def project_inside(cam_p, intr):
    if cam_p[2] <= 1e-6:
        return False
    u = intr["fx"] * cam_p[0] / cam_p[2] + intr["cx"]
    v = intr["fy"] * cam_p[1] / cam_p[2] + intr["cy"]
    margin = 0.05
    return (intr["width"] * margin <= u <= intr["width"] * (1 - margin) and
            intr["height"] * margin <= v <= intr["height"] * (1 - margin))


def write_pose_file(path, side, rid, frames, source="rigid"):
    util.write_json(path, {
        "schema": "ego-pose-v1",
        "side": side,
        "rigid_id": rid,
        "source": source,
        "fps": config.CAM_FPS,
        "frames": frames,
    })


def check(key, label, value, pass_at, warn_at, detail):
    if value >= pass_at:
        status = "pass"
    elif value >= warn_at:
        status = "warn"
    else:
        status = "fail"
    return {"key": key, "label": label, "status": status, "detail": detail}


def skip(key, label, detail):
    return {"key": key, "label": label, "status": "skip", "detail": detail}
