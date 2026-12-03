# -*- coding: utf-8 -*-
"""Episode 管理：列表筛选、详情、时间轴、回放取帧、人工复核与导出。"""
import base64
import bisect
import json
import os
import shutil
import threading
import re
import struct
from .layout import control_path, state_root, compact

from . import config, handeye, util

CACHE = {}
CACHE_LOCK = threading.Lock()
CACHE_MAX = 2
META_LOCK = threading.RLock()


def _episodes_root():
    config.ensure_dirs()
    return config.EPISODES_DIR


def _job_root(job_slug):
    return os.path.join(_episodes_root(), job_slug)


def _meta_path(job_slug, eid):
    return str(control_path(_episode_root(job_slug, eid), "metadata.json"))


def _locate_episode(eid):
    """在 data/episodes 下扫描找到 episode_NNNN 所在的 job 目录。
    仅用于外部传过来的 eid 不带 job_name 的场景。"""
    root = _episodes_root()
    if not os.path.isdir(root):
        return None
    for name in os.listdir(root):
        meta_path = _meta_path(name, eid)
        if os.path.isfile(meta_path):
            return name, meta_path
    return None


def _episode_root(job_slug, eid):
    return os.path.join(_episodes_root(), job_slug, eid)


def exists(job_slug, eid):
    if not job_slug or job_slug in (".", "..") or any(c in job_slug for c in "/\\"):
        return False
    if not isinstance(eid, str) or not re.fullmatch(r"episode_\d+(?:_\d{8}T\d{6}(?:_[\w-]+)?)?", eid):
        return False
    return os.path.isdir(_episode_root(job_slug, eid)) and get_metadata(job_slug, eid) is not None


def _scan():
    """扫描所有 episode：data/episodes/<job>/episode_NNNN/metadata.json。"""
    out = []
    root = _episodes_root()
    if not os.path.isdir(root):
        return out
    for job in sorted(os.listdir(root)):
        job_dir = os.path.join(root, job)
        if not os.path.isdir(job_dir):
            continue
        for eid in sorted(os.listdir(job_dir)):
            if not eid.startswith("episode_") or eid.endswith(".raw-backup") or ".staging-" in eid:
                continue
            meta = get_metadata(job, eid)
            if meta is None:
                continue
            out.append((job, eid, meta, _episode_root(job, eid)))
    return out


def list_episodes(filters=None):
    filters = filters or {}
    out = []
    for job, eid, meta, root in _scan():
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
        out.append(summary(job, eid, root, meta))
    out.sort(key=lambda m: m.get("start_time") or "", reverse=True)
    return out


def summary(job, eid, root, meta):
    # 后处理状态从 processing.json 读（没有就是未排队或 episode 太旧）
    proc = None
    proc_path = str(control_path(root, "processing.json"))
    if os.path.isfile(proc_path):
        proc = util.read_json(proc_path, {}) or {}
    # TOS 上传状态从交付目录的 tos_upload.json 读
    upload_state = upload_done = upload_total = upload_error = None
    upload_priority = False
    if proc and proc.get("output"):
        up = util.read_json(str(control_path(proc["output"], "tos_upload.json")), {}) or {}
        if up:
            upload_state = up.get("state")
            upload_done = up.get("files_done")
            upload_total = up.get("files_total")
            upload_error = up.get("error")
            upload_priority = bool(up.get("priority"))
    return {
        "job_name": job,
        "task_slug": job,
        "session_uuid": meta.get("session_uuid"),
        "episode_id": eid,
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
        "processing_state": proc.get("state") if proc else None,
        "processing_stage": proc.get("stage") if proc else None,
        "processing_error": proc.get("error") if proc else None,
        "processing_elapsed": proc.get("elapsed_seconds") if proc else None,
        "upload_state": upload_state,
        "upload_done": upload_done,
        "upload_total": upload_total,
        "upload_error": upload_error,
        "upload_priority": upload_priority,
    }


def get_metadata(job, eid):
    root = _episode_root(job, eid)
    if compact(root):
        return (util.read_json(os.path.join(root, "source_manifest.json"), {}) or {}).get("recording_metadata")
    meta = util.read_json(_meta_path(job, eid), None)
    if meta is None:
        manifest = util.read_json(os.path.join(_episode_root(job, eid), "source_manifest.json"), {}) or {}
        meta = manifest.get("recording_metadata")
    return meta


def detail(job, eid):
    meta = get_metadata(job, eid)
    if not meta:
        return None
    root = _episode_root(job, eid)
    from .postprocess import status
    if compact(root):
        manifest = util.read_json(os.path.join(root, "source_manifest.json"), {}) or {}
        return {"metadata": meta, "quality": manifest.get("quality"), "sync": None,
                "calibration": None, "processing": status(root), "replay_source": "delivery_hdf5"}
    return {
        "metadata": meta,
        "quality": util.read_json(str(control_path(root, "quality/quality_report.json")), None),
        "sync": util.read_json(str(control_path(root, "alignment/sync_result.json")), None),
        "calibration": util.read_json(str(control_path(root, "calibration/camera_intrinsic.json")), None),
        "processing": status(root),
    }


def timeline(job, eid):
    root = _episode_root(job, eid)
    if compact(root):
        from .delivery_replay import load
        ts, data = load(root)
        return {"times": ts["cameras"][0]["timestamps"] and [f["t"] for f in ts["cameras"][0]["timestamps"]],
                "cameras": [{"camera": c["camera"], "frames": len(c["timestamps"])} for c in ts["cameras"]],
                "head": [], "left": [], "right": [], "source": "delivery_hdf5",
                "alignment_revision": data["revision"], "alignment_total_ms": data["alignment_total_ms"],
                "timestamp_offset_ms": data["timestamp_offset_ms"]}
    ts = util.read_json(str(control_path(root, "rgb/frame_timestamps.json")), None)
    if not ts or not ts.get("cameras"):
        return {"times": [], "head": [], "left": [], "right": []}
    cam0 = next((c for c in ts["cameras"] if c.get("camera") == 0), ts["cameras"][0])
    times = [f["t"] for f in cam0.get("timestamps") or []]
    head = util.read_json(str(control_path(root, "head_pose/head_pose.json")), {}) or {}
    left = util.read_json(str(control_path(root, "hand_gt/left_hand_pose.json")), {}) or {}
    right = util.read_json(str(control_path(root, "hand_gt/right_hand_pose.json")), {}) or {}
    return {
        "times": times,
        "head": head.get("frames") or [],
        "left": left.get("frames") or [],
        "right": right.get("frames") or [],
        "cameras": [{"camera": c.get("camera"), "stream_name": c.get("stream_name"),
                     "video": c.get("video"), "frames": c.get("frames")} for c in ts["cameras"]],
    }


# --------------------------------------------------------------------- 回放取帧
def _video_index(path):
    """Index the published AVI itself; raw/preview sidecars may describe other bytes."""
    entries = []
    with open(path, "rb") as video:
        total = os.fstat(video.fileno()).st_size
        header = video.read(12)
        if header[:4] != b"RIFF" or header[8:] != b"AVI ":
            raise ValueError("Invalid replay AVI: " + str(path))
        while video.tell() + 8 <= total:
            tag, size = struct.unpack("<4sI", video.read(8))
            start = video.tell()
            end = start + size
            if end > total:
                raise ValueError("Truncated replay AVI")
            if tag == b"LIST" and video.read(4) == b"movi":
                while video.tell() + 8 <= end:
                    chunk, length = struct.unpack("<4sI", video.read(8))
                    offset = video.tell()
                    if offset + length > end:
                        raise ValueError("Truncated replay frame")
                    if chunk.endswith(b"dc"):
                        entries.append((offset, length))
                    video.seek(offset + length + (length & 1))
                break
            video.seek(end + (size & 1))
    if not entries:
        raise ValueError("Replay AVI has no MJPEG frames")
    return entries


def _episode_cache(job, eid):
    cache_key = (job, eid)
    with CACHE_LOCK:
        if cache_key in CACHE:
            return CACHE[cache_key]
        root = _episode_root(job, eid)
        delivery_data = None
        if compact(root):
            from .delivery_replay import load
            ts, delivery_data = load(root)
        else:
            ts = util.read_json(str(control_path(root, "rgb/frame_timestamps.json")), None)
        if not ts:
            return None
        cams = []
        for cam in ts.get("cameras") or []:
            i = cam.get("camera")
            video = os.path.join(root, "rgb", cam.get("video") or "cam%d.avi" % i)
            frames = cam.get("timestamps") or []
            if not frames:
                continue
            indices = _video_index(video)
            if len(indices) != len(frames):
                raise ValueError("Replay frame/timestamp count mismatch for camera %s" % i)
            n = len(frames)
            cams.append({
                "camera": i,
                "stream_name": cam.get("stream_name"),
                "video": video,
                "lock": threading.Lock(),
                "entries": indices,
                "times": [frames[k]["t"] for k in range(n)],
                "frame_ids": [frames[k].get("frame") for k in range(n)],
            })
        try:
            for camera in cams:
                camera["fh"] = open(camera["video"], "rb")
        except OSError:
            for camera in cams:
                if "fh" in camera:
                    camera["fh"].close()
            raise
        entry = {"root": root, "cams": cams, "delivery_data": delivery_data}
        if len(CACHE) >= CACHE_MAX:
            old = next(iter(CACHE))
            for c in CACHE[old]["cams"]:
                try:
                    c["fh"].close()
                except Exception:
                    pass
            CACHE.pop(old, None)
        CACHE[cache_key] = entry
        return entry


def _mocap_index(entry):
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
        root = entry["root"]
        def pose_data(relative):
            cache = entry.setdefault("pose_data", {})
            if relative not in cache:
                data = util.read_json(str(control_path(root, relative)), {}) or {}
                frames = data.get("frames") or []
                cache[relative] = (data, frames, [frame["t"] for frame in frames])
            return cache[relative]
        rigids, hands = {}, []
        for relative in ("head_pose/head_pose.json", "hand_gt/left_hand_pose.json", "hand_gt/right_hand_pose.json"):
            data, frames, times = pose_data(relative)
            index = _nearest(times, t)
            if index is not None and data.get("rigid_id") is not None:
                frame = frames[index]
                rigids[str(data["rigid_id"])] = {"p": frame.get("position"), "q": frame.get("quaternion"), "track": frame.get("valid", False)}
        for side in ("left", "right"):
            data, frames, times = pose_data("hand_gt/"+side+"_hand_joints.json")
            index = _nearest(times, t)
            if index is not None:
                frame = frames[index]
                hands.append({"name": side+"Hand", "track": frame.get("valid", False), "bones": frame.get("joints") or []})
        return {"t": t, "frame": None, "rigids": rigids, "hands": hands} if rigids or hands else None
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


def replay_handeye(job, eid, he_id=None):
    root = _episode_root(job, eid)
    original = util.read_json(str(control_path(root, "calibration/handeye.json")), None) or handeye.active()
    record = (handeye.active() if he_id == "active" else handeye.get(he_id)) if he_id else original
    sync = (get_metadata(job, eid) or {}).get("time_sync")
    query_offset = -sync["timestamp_offset_ms"] if sync else (original or {}).get("offset_ms", 0)
    return dict(record, offset_ms=query_offset) if record else None


def _replay_pose(entry, t, item, offset_ms=0):
    if entry.get("delivery_data"):
        from .delivery_replay import pose
        return pose(entry["delivery_data"], t, offset_ms=offset_ms)
    offset = float((item or {}).get("offset_ms") or 0.0) / 1000.0
    row = _mocap_frame(entry, t + offset)
    return {"t": t, "mocap_t": row.get("t") if row else None,
            "frame": row.get("frame") if row else None,
            "rigids": {rid: {"p": rb.get("p"), "q": rb.get("q"), "track": bool(rb.get("track"))}
                       for rid, rb in ((row or {}).get("rigids") or {}).items()},
            "hands": (row or {}).get("hands") or []}


def frame_message(job, eid, t, request_id=None, he_id=None, offset_ms=0):
    """按时间取四路最近帧，返回可直接 base64 显示的 JPEG。"""
    entry = _episode_cache(job, eid)
    if not entry:
        return None
    if not entry["cams"]:
        raise ValueError("Episode has no playable camera frames")
    from .delivery_alignment import offset_ns
    if offset_ns(offset_ms) and not entry.get("delivery_data"):
        raise ValueError("Manual alignment requires published HDF5 replay")
    item = None if entry.get("delivery_data") else replay_handeye(job, eid, he_id)
    if entry.get("delivery_data") and he_id:
        raise ValueError("Published HDF5 replay uses its exported calibration; candidate comparison requires original data")
    for cam in entry["cams"]:
        k = _nearest(cam["times"], t)
        if k is None:
            continue
        off, size = cam["entries"][k]
        with cam["lock"]:
            if cam.get("last_index") == k:
                jpg = cam["last_jpeg"]
            else:
                cam["fh"].seek(off)
                jpg = cam["fh"].read(size)
                if len(jpg) != size or not jpg.startswith(b"\xff\xd8"):
                    raise ValueError("Invalid replay JPEG for camera %s frame %s" % (cam["camera"], k))
                # Bound replay bandwidth without modifying the recorded video.
                import cv2
                import numpy as np
                image = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)
                if image is None:
                    raise ValueError("Replay JPEG decode failed")
                height, width = image.shape[:2]
                if width > 640:
                    image = cv2.resize(image, (640, max(1, round(height * 640 / width))))
                    success, encoded = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 80])
                    if not success:
                        raise ValueError("Replay JPEG encode failed")
                    jpg = encoded.tobytes()
                cam["last_index"], cam["last_jpeg"] = k, jpg
        camera_pose = _replay_pose(entry, cam["times"][k], item, offset_ms)
        if entry.get("delivery_data"):
            from .delivery_replay import pose
            camera_pose = pose(entry["delivery_data"], cam["times"][k], cam["stream_name"], offset_ms)
        yield {
            "type": "replay.camera",
            "episode_id": eid,
            "job_name": job,
            "camera": cam["camera"],
            "stream_name": cam["stream_name"],
            "frame_id": cam["frame_ids"][k],
            "t": cam["times"][k],
            "pose": camera_pose,
            "request_id": request_id,
            "image": "data:image/jpeg;base64," + base64.b64encode(jpg).decode("ascii"),
        }

    pose = _replay_pose(entry, t, item, offset_ms)
    if pose:
        yield {
            "type": "replay.pose",
            "episode_id": eid,
            "job_name": job,
            "t": round(t, 4),
            "mocap_t": pose["mocap_t"],
            "frame": pose["frame"],
            "rigids": pose["rigids"],
            "hands": pose["hands"],
            "request_id": request_id,
        }


# --------------------------------------------------------------------- 复核与导出
REVIEW_STATES = ("unchecked", "valid", "invalid", "redo")


def set_review(job, eid, status, note="", reviewer=""):
    if status not in REVIEW_STATES:
        raise ValueError("未知的数据状态: %s" % status)
    with META_LOCK:
        meta = get_metadata(job, eid)
        if not meta:
            raise KeyError("Episode 不存在: %s/%s" % (job, eid))
        meta["review"] = {"status": status, "note": note, "reviewer": reviewer,
                          "at": util.now_iso()}
        util.write_json(_meta_path(job, eid), meta)
    return meta


def export_episode(job, eid):
    if not exists(job, eid):
        raise KeyError("Episode 不存在: %s/%s" % (job, eid))
    config.ensure_dirs()
    base = os.path.join(config.EXPORT_DIR, job + "__" + eid)
    root = _episode_root(job, eid)
    path = shutil.make_archive(base, "zip", root)
    return path


def _find_output(job, eid):
    """从 episode 的 processing.json 里找交付目录 output 路径。"""
    root = _episode_root(job, eid)
    proc_path = control_path(root, "processing.json")
    if not os.path.isfile(proc_path):
        return None
    proc = util.read_json(proc_path, {}) or {}
    return proc.get("output")


def trigger_upload(job, eid, priority=False):
    """手动触发单个 episode 的 TOS 上传。"""
    output = _find_output(job, eid)
    if not output:
        raise RuntimeError("该 Episode 尚未完成后处理，没有可上传的交付包")
    from . import tos_upload
    try:
        result = tos_upload.enqueue(output, priority=True) if priority else tos_upload.enqueue(output)
        util.log("手动触发上传", job, eid, "->", output)
        return {"state": result.get("state"), "output": output}
    except Exception as exc:
        util.log("上传触发失败", job, eid, str(exc))
        raise


def trigger_upload_all():
    """手动批量触发所有已完成后处理但未成功上传的 episode。"""
    from . import tos_upload
    triggered = 0
    skipped = 0
    errors = []
    for job_slug in os.listdir(config.EPISODES_DIR):
        job_dir = os.path.join(config.EPISODES_DIR, job_slug)
        if not os.path.isdir(job_dir):
            continue
        for eid in os.listdir(job_dir):
            root = os.path.join(job_dir, eid)
            if not os.path.isdir(root):
                continue
            proc_path = control_path(root, "processing.json")
            if not os.path.isfile(proc_path):
                continue
            proc = util.read_json(proc_path, {}) or {}
            if proc.get("state") in ("queued", "running"):
                continue
            output = proc.get("output")
            if not output:
                continue
            # 已上传成功的跳过
            up = util.read_json(str(control_path(output, "tos_upload.json")), {}) or {}
            if up.get("state") == "completed":
                skipped += 1
                continue
            try:
                tos_upload.enqueue(output)
                triggered += 1
            except Exception as exc:
                errors.append({"episode": "%s/%s" % (job_slug, eid), "error": str(exc)})
    util.log("批量上传触发: triggered=%d skipped=%d errors=%d" % (triggered, skipped, len(errors)))
    return {"triggered": triggered, "skipped": skipped, "errors": errors}


def confirm_alignment(job, eid, offset_ms, revision):
    from .delivery_alignment import correct, offset_ns, revision as file_revision
    from .postprocess import session_guard, busy
    from .recorder import RECORDER
    from . import tos_upload
    if not exists(job, eid):
        raise KeyError("Episode 不存在")
    root = _episode_root(job, eid)
    if not compact(root):
        raise ValueError("Manual alignment requires a completed published HDF5")
    with session_guard():
        if busy(root) or (RECORDER.recording and RECORDER.eid == eid and RECORDER.job == job):
            raise RuntimeError("Episode is recording or processing; cannot edit alignment")
        from .delivery_replay import load
        _, original_data = load(root)
        if not original_data["time_sync_known"]:
            raise ValueError("无法确认原 H5 已应用的时间补偿，不能记录为后续采集状态")
        if revision != file_revision(original_data["hdf5_path"]):
            raise ValueError("HDF5 changed; reopen replay before confirming another correction")
        from . import time_sync
        if not offset_ns(offset_ms):
            sync = time_sync.record(original_data["timestamp_offset_ms"], {"job": job, "episode": eid, "delta_ms":0})
            return {"ok":True, "revision":revision, "total_ms":original_data["alignment_total_ms"], "time_sync":sync,
                    "report":{"delta_ms":0, "modified_datasets":[]}}
        # Exclude active uploads; pending uploads must not send a partially edited payload.
        with tos_upload.deletion_guard(root, action="保存时间补偿"):
            report, validation = correct(root, offset_ms, revision, state_root(root)/"alignment_backups")
            sync = time_sync.record(report["timestamp_offset_ms"], {"job": job, "episode": eid, "alignment_id": report["id"]})
            manifest = util.read_json(os.path.join(root, "source_manifest.json"), {})
            manifest["manual_alignment"] = report
            util.write_json(os.path.join(root, "source_manifest.json"), manifest)
            util.write_json(os.path.join(root, "validation_report.json"), validation)
            util.write_json(str(state_root(root)/"alignment_backups"/(report["id"]+".json")), report)
            # Existing cloud payload/checkpoints are stale. Do not auto-upload edits.
            checkpoint = control_path(root, "tos_upload.json")
            saved_upload = util.read_json(str(checkpoint), {}) or {}
            if saved_upload:
                saved_upload.update(state="needs_upload", uploaded=[], uploaded_hashes={}, current_file=None, error=None)
                util.write_json(str(checkpoint), saved_upload)
            from .delivery_replay import load
            _, data = load(root)
            with CACHE_LOCK:
                entry = CACHE.get((job, eid))
                if entry:
                    entry["delivery_data"] = data
            return {"ok": True, "revision": data["revision"], "total_ms": report["total_ms"], "report": report, "time_sync": sync}


def delete_episode(job, eid):
    if not exists(job, eid):
        raise KeyError("Episode 不存在: %s/%s" % (job, eid))
    from .recorder import RECORDER
    from .postprocess import cancel_pending, session_guard
    with session_guard():
        root = _episode_root(job, eid)
        cancel_pending(root)
        from . import tos_upload
        if RECORDER.recording and RECORDER.eid == eid and RECORDER.job == job:
            raise RuntimeError("该 Episode 正在录制，无法删除")
        with tos_upload.deletion_guard(root):
            cache_key = (job, eid)
            with CACHE_LOCK:
                entry = CACHE.pop(cache_key, None)
            if entry:
                for c in entry["cams"]:
                    try:
                        c["fh"].close()
                    except Exception:
                        pass
            shutil.rmtree(root)
            shutil.rmtree(state_root(root), ignore_errors=True)
    util.log("删除 Episode", job, eid)
    return {"episode_id": eid, "job_name": job}


def recover_incomplete():
    """服务异常退出会留下 data_status=recording 的 Episode，启动时标记为 interrupted。"""
    fixed = []
    for job, eid, meta, root in _scan():
        if meta.get("data_status") == "recording":
            meta["data_status"] = "interrupted"
            meta["quality_status"] = "unchecked"
            meta["end_time"] = meta.get("end_time") or util.now_iso()
            util.write_json(_meta_path(job, eid), meta)
            fixed.append(eid)
    return fixed


def process_delivery(job, eid, patch=None):
    from .postprocess import enqueue
    if not exists(job, eid):
        raise KeyError("Episode 不存在: %s/%s" % (job, eid))
    if get_metadata(job, eid).get("data_status") != "recorded":
        raise RuntimeError("请等待录制结束后再进行后处理")
    return enqueue(_episode_root(job, eid), patch)


def delivery_status(job, eid):
    from .postprocess import status
    if not exists(job, eid):
        raise KeyError("Episode 不存在: %s/%s" % (job, eid))
    return status(_episode_root(job, eid))


def task_stats():
    stats = {}
    for s in list_episodes():
        tid = s.get("task_id")
        if not tid:
            continue
        item = stats.setdefault(tid, {"episodes": 0, "duration": 0.0})
        item["episodes"] += 1
        item["duration"] += float(s.get("duration") or 0.0)
    return stats
