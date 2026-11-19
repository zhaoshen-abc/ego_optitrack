# -*- coding: utf-8 -*-
"""录制器：管理 Session 目录、动捕 JSONL、四路 AVI、暂停/结束与后处理。"""
import json
import os
import threading
import time

from . import config, state, util
from .avi import MjpegAviWriter

CAM_NAMES = [c[2] for c in config.CAMERAS]


def next_session_id():
    config.ensure_dirs()
    max_no = 0
    for name in os.listdir(config.SESSIONS_DIR):
        if name.startswith("session_"):
            try:
                max_no = max(max_no, int(name.split("_")[1]))
            except Exception:
                pass
    return "session_%06d" % (max_no + 1)


class Recorder(object):
    def __init__(self):
        self.lock = threading.RLock()
        self.mode = "idle"          # idle / recording / paused
        self.sid = None
        self.dir = None
        self.meta = {}
        self.t_offset = 0.0
        self.seg_start = None
        self.mocap_fh = None
        self.mocap_count = 0
        self.mocap_last_flush = 0.0
        self.cam_writers = {}
        self.cam_times = {i: [] for i in range(len(config.CAMERAS))}
        self.cam_dropped = {i: 0 for i in range(len(config.CAMERAS))}
        self.epoch = time.time()
        self.last_error = ""

    # ------------------------------------------------------------------ 状态
    @property
    def recording(self):
        return self.mode in ("recording", "paused")

    @property
    def capturing(self):
        return self.mode == "recording"

    def session_time(self, host):
        with self.lock:
            if self.seg_start is None:
                return self.t_offset
            return self.t_offset + max(0.0, host - self.seg_start)

    def status(self):
        with self.lock:
            elapsed = self.session_time(time.time()) if self.recording else 0.0
            return {
                "state": self.mode,
                "session_id": self.sid,
                "elapsed": round(elapsed, 2),
                "mocap_frames": self.mocap_count,
                "camera_frames": {str(i): len(v) for i, v in self.cam_times.items()},
            }

    # ------------------------------------------------------------------ 开始
    def start(self, task, operator, subject, device):
        with self.lock:
            if self.recording:
                raise RuntimeError("正在录制中")
            sid = next_session_id()
            root = os.path.join(config.SESSIONS_DIR, sid)
            for sub in ("rgb", "hand_gt", "head_pose", "calibration", "alignment",
                        "quality", "mocap"):
                os.makedirs(os.path.join(root, sub), exist_ok=True)
            self.sid = sid
            self.dir = root
            self.mode = "recording"
            self.t_offset = 0.0
            self.seg_start = time.time()
            self.epoch = self.seg_start
            self.mocap_count = 0
            self.cam_times = {i: [] for i in range(len(config.CAMERAS))}
            self.cam_dropped = {i: 0 for i in range(len(config.CAMERAS))}
            self.cam_writers = {}
            self.last_error = ""
            settings = config.load_settings()
            self.meta = {
                "schema": "ego-session-v1",
                "session_id": sid,
                "task_id": task.get("id"),
                "task_name": task.get("name") or "",
                "operator_id": operator,
                "subject_id": subject,
                "device_id": device,
                "start_time": util.now_iso(),
                "end_time": None,
                "duration": 0.0,
                "data_status": "recording",
                "quality_status": "unchecked",
                "fps": {"video": config.CAM_FPS, "mocap": config.MOCAP_FPS},
                "rigid_roles": {
                    "head": settings.get("head_rigid"),
                    "left_hand": settings.get("left_hand_rigid"),
                    "right_hand": settings.get("right_hand_rigid"),
                },
                "rigid_names": {str(r.get("id")): r.get("name") or ""
                                for r in (state.get_state().get("rigids") or [])},
                "sync_method": "software-nearest-neighbor",
                "cameras": [{"camera": i, "stream_name": n} for i, n in enumerate(CAM_NAMES)],
            }
            util.write_json(os.path.join(root, "metadata.json"), self.meta)
            util.write_json(os.path.join(root, "calibration", "camera_intrinsic.json"),
                            settings["camera_intrinsic"])
            util.write_json(os.path.join(root, "calibration", "extrinsic_transform.json"),
                            settings["extrinsic_transform"])
            calib = state.get_state().get("camera_calibration")
            if calib:
                util.write_json(os.path.join(root, "calibration", "camera_calibration.json"), calib)
            self.mocap_fh = open(os.path.join(root, "mocap", "frames.jsonl"), "w",
                                 encoding="utf-8", buffering=1024 * 256)
            self.mocap_last_flush = time.time()
            state.update(recording=True, recording_session=sid)
            util.log("开始录制", sid, self.meta["task_name"], operator, device)
            return sid

    # ------------------------------------------------------------------ 暂停/继续
    def pause(self):
        with self.lock:
            if self.mode != "recording":
                raise RuntimeError("当前没有进行中的录制")
            self.t_offset = self.session_time(time.time())
            self.seg_start = None
            self.mode = "paused"
            state.update(recording=True)
            util.log("暂停录制", self.sid)
            return self.status()

    def resume(self):
        with self.lock:
            if self.mode != "paused":
                raise RuntimeError("当前不处于暂停状态")
            self.seg_start = time.time()
            self.mode = "recording"
            util.log("继续录制", self.sid)
            return self.status()

    # ------------------------------------------------------------------ 写入
    def add_mocap(self, frame, names=None):
        with self.lock:
            if self.mode != "recording" or self.mocap_fh is None:
                return
            t = self.session_time(frame["host"])
            row = {"frame": frame["frame"], "t": round(t, 6), "host": frame["host"],
                   "ts_us": frame["ts_us"], "rigids": frame["rigids"],
                   "hands": frame.get("hands") or [],
                   "markers": frame.get("markers") or []}
            try:
                self.mocap_fh.write(json.dumps(row, ensure_ascii=False,
                                               separators=(",", ":")) + "\n")
            except Exception as e:
                self.last_error = "动捕写盘失败: %s" % e
                return
            self.mocap_count += 1
            now = time.time()
            if now - self.mocap_last_flush > 1.0:
                self.mocap_fh.flush()
                self.mocap_last_flush = now

    def add_camera(self, index, jpeg, frame_id, ts_us, host):
        if self.mode != "recording":
            return
        with self.lock:
            if self.mode != "recording":
                return
            writer = self.cam_writers.get(index)
            if writer is None:
                path = os.path.join(self.dir, "rgb", "cam%d.avi" % index)
                writer = MjpegAviWriter(path, config.CAM_PREVIEW_WIDTH,
                                        int(config.CAM_PREVIEW_WIDTH * 3 / 4),
                                        config.CAM_FPS)
                self.cam_writers[index] = writer
            t = self.session_time(host)
            try:
                writer.write(jpeg)
            except Exception as e:
                self.last_error = "视频写盘失败: %s" % e
                return
            self.cam_times[index].append({"frame": int(frame_id), "t": round(t, 4),
                                          "ts_us": int(ts_us)})

    # ------------------------------------------------------------------ 结束
    def stop(self):
        with self.lock:
            if not self.recording:
                raise RuntimeError("当前没有进行中的录制")
            self.t_offset = self.session_time(time.time())
            self.seg_start = None
            self.mode = "idle"
            sid, root, meta = self.sid, self.dir, dict(self.meta)
            writers, cam_times = self.cam_writers, self.cam_times
            self.cam_writers = {}
            self.cam_times = {i: [] for i in range(len(config.CAMERAS))}
            try:
                if self.mocap_fh:
                    self.mocap_fh.flush()
                    self.mocap_fh.close()
            except Exception:
                pass
            self.mocap_fh = None
            state.update(recording=False, recording_session=None)
        for i, w in writers.items():
            try:
                w.close()
            except Exception as e:
                util.log("关闭视频失败:", repr(e))
            try:
                util.write_json(os.path.join(root, "rgb", "cam%d.idx.json" % i), {
                    "data_offset": w.movi_data_offset,
                    "entries": [[off, size] for off, size in w.entries],
                })
            except Exception as e:
                util.log("写视频索引失败:", repr(e))
        duration = round(self.t_offset, 3)
        meta.update(end_time=util.now_iso(), duration=duration,
                    data_status="recorded", frames={
                        "mocap": self.mocap_count,
                        "camera": {str(i): len(v) for i, v in cam_times.items()},
                    })
        util.write_json(os.path.join(root, "metadata.json"), meta)
        util.write_json(os.path.join(root, "rgb", "frame_timestamps.json"), {
            "schema": "ego-rgb-timestamps-v1",
            "fps": config.CAM_FPS,
            "cameras": [{
                "camera": i,
                "stream_name": CAM_NAMES[i],
                "video": "cam%d.avi" % i,
                "frames": len(cam_times[i]),
                "timestamps": cam_times[i],
            } for i in range(len(config.CAMERAS))],
        })
        try:
            from .analysis import analyze_session
            quality = analyze_session(root, meta)
            meta["quality_status"] = quality
            meta["quality"] = quality
            util.write_json(os.path.join(root, "metadata.json"), meta)
        except Exception as e:
            util.log("后处理失败:", repr(e))
            meta["quality_status"] = "error"
        util.log("录制完成 %s 时长 %.1fs 动捕 %d 帧" % (sid, duration, self.mocap_count))
        return {"session_id": sid, "path": root, "duration": duration,
                "quality_status": meta.get("quality_status")}


RECORDER = Recorder()
