# -*- coding: utf-8 -*-
"""Session 管理：列表筛选、详情、时间轴、回放取帧、人工复核与导出。"""
import base64
import bisect
import json
import os
import shutil
import threading

from . import config, handeye, util

CACHE = {}
CACHE_LOCK = threading.Lock()
CACHE_MAX = 2
META_LOCK = threading.RLock()


def _sessions_root():
    config.ensure_dirs()
    return config.SESSIONS_DIR


def _meta_path(sid):
    return os.path.join(_sessions_root(), sid, "metadata.json")


def exists(sid):
    return (bool(sid) and sid.startswith("session_") and sid[8:].isdigit()
            and os.path.isfile(_meta_path(sid)))


def list_sessions(filters=None):
    filters = filters or {}
    out = []
    for name in os.listdir(_sessions_root()):
        if not name.startswith("session_"):
            continue
        meta = util.read_json(_meta_path(name), None)
        if not meta:
            continue
        if filters.get("task_id") and meta.get("task_id") != filters["task_id"]:
            continue
        if filters.get("operator") and meta.get("operator_id") != filters["operator"]:
            continue
        if filters.get("device") and meta.get("device_id") != filters["device"]:
            continue
        if filters.get("date") and not str(meta.get("start_time", "")).startswith(filters["date"]):
            continue
        if filters.get("status") and meta.get("data_status") != filters["status"]:
            continue
        review = (meta.get("review") or {}).get("status") or "unchecked"
        if filters.get("review") and review != filters["review"]:
            continue
        if filters.get("quality") and meta.get("quality_status") != filters["quality"]:
            continue
        out.append(summary(os.path.join(_sessions_root(), name), meta))
    out.sort(key=lambda m: m.get("start_time") or "", reverse=True)
    return out


def summary(root, meta):
    # 后处理状态从 processing.json 读（没有就是旧 session 或未排队）
    proc = None
    proc_path = os.path.join(str(root), "processing.json")
    if os.path.isfile(proc_path):
        proc = util.read_json(proc_path, {}) or {}
    return {
        "session_id": meta.get("session_id"),
        "task_id": meta.get("task_id"),
        "task_name": meta.get("task_name"),
        "operator_id": meta.get("operator_id"),
        "subject_id": meta.get("subject_id"),
        "device_id": meta.get("device_id"),
        "start_time": meta.get("start_time"),
        "duration": meta.get("duration"),
        "data_status": meta.get("data_status"),
        "quality_status": meta.get("quality_status"),
        "review_status": (meta.get("review") or {}).get("status") or "unchecked",
        "frames": meta.get("frames"),
        "review": meta.get("review"),
        # 后处理快照：state=queued/running/completed/failed，stage=quality/delivery/finished，error=失败原因
        "processing_state": proc.get("state") if proc else None,
        "processing_stage": proc.get("stage") if proc else None,
        "processing_error": proc.get("error") if proc else None,
        "processing_elapsed": proc.get("elapsed_seconds") if proc else None,
    }


def get_metadata(sid):
    return util.read_json(_meta_path(sid), None)


def detail(sid):
    meta = get_metadata(sid)
    if not meta:
        return None
    root = os.path.join(_sessions_root(), sid)
    from .postprocess import status
    return {
        "metadata": meta,
        "quality": util.read_json(os.path.join(root, "quality", "quality_report.json"), None),
        "sync": util.read_json(os.path.join(root, "alignment", "sync_result.json"), None),
        "calibration": util.read_json(os.path.join(root, "calibration", "camera_intrinsic.json"), None),
        "processing": status(root),
    }


def timeline(sid):
    root = os.path.join(_sessions_root(), sid)
    ts = util.read_json(os.path.join(root, "rgb", "frame_timestamps.json"), None)
    if not ts or not ts.get("cameras"):
        return {"times": [], "head": [], "left": [], "right": []}
    cam0 = next((c for c in ts["cameras"] if c.get("camera") == 0), ts["cameras"][0])
    times = [f["t"] for f in cam0.get("timestamps") or []]
    head = util.read_json(os.path.join(root, "head_pose", "head_pose.json"), {}) or {}
    left = util.read_json(os.path.join(root, "hand_gt", "left_hand_pose.json"), {}) or {}
    right = util.read_json(os.path.join(root, "hand_gt", "right_hand_pose.json"), {}) or {}
    return {
        "times": times,
        "head": head.get("frames") or [],
        "left": left.get("frames") or [],
        "right": right.get("frames") or [],
        "cameras": [{"camera": c.get("camera"), "stream_name": c.get("stream_name"),
                     "video": c.get("video"), "frames": c.get("frames")} for c in ts["cameras"]],
    }


# --------------------------------------------------------------------- 回放取帧
def _session_cache(sid):
    with CACHE_LOCK:
        if sid in CACHE:
            return CACHE[sid]
        root = os.path.join(_sessions_root(), sid)
        ts = util.read_json(os.path.join(root, "rgb", "frame_timestamps.json"), None)
        if not ts:
            return None
        cams = []
        for cam in ts.get("cameras") or []:
            i = cam.get("camera")
            # 回放优先用 480 宽预览副本，避免全分辨率帧压垮 WebSocket
            base = "cam%d" % i
            if os.path.isfile(os.path.join(root, "rgb", base + ".preview.idx.json")):
                base += ".preview"
            idx = util.read_json(os.path.join(root, "rgb", base + ".idx.json"), None)
            if not idx:
                continue
            frames = cam.get("timestamps") or []
            n = min(len(frames), len(idx.get("entries") or []))
            cams.append({
                "camera": i,
                "stream_name": cam.get("stream_name"),
                "fh": open(os.path.join(root, "rgb", base + ".avi"), "rb"),
                "data_offset": idx["data_offset"],
                "entries": idx["entries"],
                "times": [frames[k]["t"] for k in range(n)],
                "frame_ids": [frames[k].get("frame") for k in range(n)],
            })
        entry = {"root": root, "cams": cams}
        if len(CACHE) >= CACHE_MAX:
            old = next(iter(CACHE))
            for c in CACHE[old]["cams"]:
                try:
                    c["fh"].close()
                except Exception:
                    pass
            CACHE.pop(old, None)
        CACHE[sid] = entry
        return entry


def _mocap_index(entry):
    """原始 120Hz 动捕帧索引：时间 → 文件偏移，回放时按时间就近取一帧。"""
    if "mocap_index" in entry:
        return entry["mocap_index"]
    path = os.path.join(entry["root"], "mocap", "frames.jsonl")
    times, offsets = [], []
    pos = 0
    try:
        with open(path, "rb") as f:
            for line in f:
                if line.strip():
                    try:
                        t = float(line.split(b'"t":', 1)[1].split(b",", 1)[0])
                    except Exception:
                        t = None
                    if t is not None:
                        times.append(t)
                        offsets.append(pos)
                pos = f.tell()
    except OSError:
        pass
    entry["mocap_index"] = {"path": path, "times": times, "offsets": offsets}
    return entry["mocap_index"]


def _mocap_frame(entry, t):
    info = _mocap_index(entry)
    k = _nearest(info["times"], t)
    if k is None:
        return None
    try:
        with open(info["path"], "rb") as f:
            f.seek(info["offsets"][k])
            row = json.loads(f.readline())
    except Exception:
        return None
    return row


def _nearest(times, t):
    if not times:
        return None
    i = bisect.bisect_left(times, t)
    if i <= 0:
        return 0
    if i >= len(times):
        return len(times) - 1
    return i if (times[i] - t) <= (t - times[i - 1]) else i - 1


def frame_message(sid, t, request_id=None):
    """按时间取四路最近帧，返回可直接 base64 显示的 JPEG。"""
    entry = _session_cache(sid)
    if not entry:
        return None
    for cam in entry["cams"]:
        k = _nearest(cam["times"], t)
        if k is None:
            continue
        off, size = cam["entries"][k]
        try:
            cam["fh"].seek(entry and cam["data_offset"] + off + 8)
            jpg = cam["fh"].read(size)
        except Exception:
            continue
        yield {
            "type": "replay.camera",
            "session_id": sid,
            "camera": cam["camera"],
            "stream_name": cam["stream_name"],
            "frame_id": cam["frame_ids"][k],
            "t": cam["times"][k],
            "request_id": request_id,
            "image": "data:image/jpeg;base64," + base64.b64encode(jpg).decode("ascii"),
        }

    # 头眼标定含固定时偏：位姿按 t + offset 取，图像时间 t 保持不变
    offset = 0.0
    item = handeye.active()
    if item:
        try:
            offset = float(item.get("offset_ms") or 0.0) / 1000.0
        except (TypeError, ValueError):
            offset = 0.0
    row = _mocap_frame(entry, t + offset)
    if row:
        rigids = {rid: {"p": rb.get("p"), "q": rb.get("q"), "track": bool(rb.get("track"))}
                  for rid, rb in (row.get("rigids") or {}).items()}
        yield {
            "type": "replay.pose",
            "session_id": sid,
            "t": round(t, 4),
            "mocap_t": row.get("t"),
            "frame": row.get("frame"),
            "rigids": rigids,
            "hands": row.get("hands") or [],
            "request_id": request_id,
        }


# --------------------------------------------------------------------- 复核与导出
REVIEW_STATES = ("unchecked", "valid", "invalid", "redo")


def set_review(sid, status, note="", reviewer=""):
    if status not in REVIEW_STATES:
        raise ValueError("未知的数据状态: %s" % status)
    with META_LOCK:
        meta = get_metadata(sid)
        if not meta:
            raise KeyError("Session 不存在: %s" % sid)
        meta["review"] = {"status": status, "note": note, "reviewer": reviewer,
                          "at": util.now_iso()}
        util.write_json(_meta_path(sid), meta)
    return meta


def export_session(sid):
    meta = get_metadata(sid)
    if not meta:
        raise KeyError("Session 不存在: %s" % sid)
    config.ensure_dirs()
    base = os.path.join(config.EXPORT_DIR, sid)
    path = shutil.make_archive(base, "zip", _sessions_root(), sid)
    return path


def delete_session(sid):
    """删除整个 Session 目录（视频/动捕/质检/元数据），并释放回放缓存中的文件句柄。"""
    if not exists(sid):
        raise KeyError("Session 不存在: %s" % sid)
    from .recorder import RECORDER
    from .postprocess import busy, session_guard
    with session_guard():
        if busy(os.path.join(_sessions_root(), sid)):
            raise RuntimeError("该 Session 正在后台处理，暂不可删除")
        if RECORDER.recording and RECORDER.sid == sid:
            raise RuntimeError("该 Session 正在录制，无法删除")
        with CACHE_LOCK:
            entry = CACHE.pop(sid, None)
        if entry:
            for c in entry["cams"]:
                try:
                    c["fh"].close()
                except Exception:
                    pass
        shutil.rmtree(os.path.join(_sessions_root(), sid))
    util.log("删除 Session", sid)
    return {"session_id": sid}


def recover_incomplete():
    """服务异常退出会留下 data_status=recording 的 Session，启动时标记为 interrupted。"""
    fixed = []
    root = _sessions_root()
    if not os.path.isdir(root):
        return fixed
    for sid in os.listdir(root):
        meta = get_metadata(sid)
        if meta and meta.get("data_status") == "recording":
            meta["data_status"] = "interrupted"
            meta["quality_status"] = "unchecked"
            meta["end_time"] = meta.get("end_time") or util.now_iso()
            util.write_json(_meta_path(sid), meta)
            fixed.append(sid)
    return fixed


def realign(sid):
    """离线重对齐：基于原始 mocap 与视频时间戳重新生成对齐与质检结果。"""
    return process_delivery(sid)


def process_delivery(sid, patch=None):
    from .postprocess import enqueue
    if not exists(sid):
        raise KeyError("Session 不存在: %s" % sid)
    if get_metadata(sid).get("data_status") != "recorded":
        raise RuntimeError("请等待录制结束后再进行后处理")
    return enqueue(os.path.join(_sessions_root(), sid), patch)


def delivery_status(sid):
    from .postprocess import status
    if not exists(sid):
        raise KeyError("Session 不存在: %s" % sid)
    return status(os.path.join(_sessions_root(), sid))


def task_stats():
    stats = {}
    for s in list_sessions():
        tid = s.get("task_id")
        if not tid:
            continue
        item = stats.setdefault(tid, {"sessions": 0, "duration": 0.0})
        item["sessions"] += 1
        item["duration"] += float(s.get("duration") or 0.0)
    return stats
