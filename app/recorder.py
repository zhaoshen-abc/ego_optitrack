# -*- coding: utf-8 -*-
"""录制器：管理 Episode 目录、动捕 JSONL、四路 AVI、开始/结束与后处理。"""
import json
import os
import re
import threading
import time
import uuid
import queue
import copy

from . import config, handeye, state, util
from .rigids import display_only, display_only_ids, recorded_markers
from .avi import MjpegAviWriter

CAM_NAMES = [c[2] for c in config.CAMERAS]


def jpeg_dims(data):
    """从 JPEG 的 SOF 段读宽高，用于让 AVI 头与实际帧一致。"""
    i, n = 2, len(data)
    while i + 9 < n:
        if data[i] != 0xFF:
            i += 1
            continue
        m = data[i + 1]
        if m in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            h = (data[i + 5] << 8) | data[i + 6]
            w = (data[i + 7] << 8) | data[i + 8]
            return w, h
        if m == 0xD8 or m == 0xD9 or 0xD0 <= m <= 0xD7:
            i += 2
            continue
        seg = (data[i + 2] << 8) | data[i + 3]
        i += 2 + seg
    return None


def finish_avi(root, name, writer):
    try:
        writer.close()
    except Exception as e:
        util.log("关闭视频失败:", repr(e))
    try:
        util.write_json(os.path.join(root, "rgb", name + ".idx.json"), {
            "data_offset": writer.movi_data_offset,
            "entries": [[off, size] for off, size in writer.entries],
        })
    except Exception as e:
        util.log("写视频索引失败:", repr(e))


def slugify(text):
    """把任务名变成文件系统友好的 job_slug。"""
    if not text:
        return "untitled"
    s = text.strip().lower()
    s = re.sub(r"[^\w\s\-]", "", s, flags=re.UNICODE)   # 去掉非字母数字空格和连字符（中文保留）
    s = re.sub(r"[\s_]+", "-", s)
    s = s.strip("-")[:40]
    return s or "untitled"


def next_episode(job_name, device=""):
    """在 data/episodes/<job_name_slug>/ 下生成下一个 episode_NNNN 编号。"""
    config.ensure_dirs()
    slug = slugify(job_name)
    root = os.path.join(config.EPISODES_DIR, slug)
    os.makedirs(root, exist_ok=True)
    max_no = 0
    for name in os.listdir(root):
        if name.startswith("episode_"):
            try:
                max_no = max(max_no, int(name.split("_")[1]))
            except Exception:
                pass
    counter_file = os.path.join(root, ".episode_counter.json")
    max_no = max(max_no, int((util.read_json(counter_file, {}) or {}).get("last", 0)))
    util.write_json(counter_file, {"last": max_no + 1})
    suffix = "_" + slugify(device) if device else ""
    return slug, "episode_%06d_%s%s" % (max_no + 1, time.strftime("%Y%m%dT%H%M%S"), suffix)


class Recorder(object):
    def __init__(self):
        self.lock = threading.RLock()
        self.mode = "idle"          # idle / recording（已去掉 paused）
        self.eid = None             # 当前 episode id
        self.job = None             # 当前 job slug
        self.dir = None             # episode 目录
        self.meta = {}
        self.start_host = None
        self.mocap_fh = None
        self.mocap_count = 0
        self.mocap_last_flush = 0.0
        self.imu_fh = None
        self.imu_count = 0
        self.imu_last_flush = 0.0
        self.cam_writers = {}
        self.cam_preview = {}
        self.cam_times = {i: [] for i in range(len(config.CAMERAS))}
        self.cam_dropped = {i: 0 for i in range(len(config.CAMERAS))}
        self.epoch = time.time()
        self.last_error = ""
        self.write_queue = queue.Queue(maxsize=4096)
        self.ingress_lock = threading.Lock()
        self.stop_host = None
        self.io_stats = self._new_io_stats()
        self._writer_thread = threading.Thread(target=self._write_loop, daemon=True)
        self._writer_thread.start()

    @staticmethod
    def _new_io_stats():
        return {"accepted": {}, "overflow": {}, "queue_peak": 0,
                "camera_bytes": {}, "write_attempts": {}, "worker_failures": {}, "max_write_ms_by_source": {},
                "source_frame_id_gaps": {}, "source_frame_id_resets": {}, "last_source_frame_id": {},
                "max_queue_wait_ms": 0.0, "max_write_ms": 0.0}

    def enqueue_sample(self, kind, *args):
        with self.ingress_lock:
            if not self.capturing:
                return
            try:
                label = "camera%d" % args[0] if kind == "camera" else (args[0] if kind == "imu" else kind)
                if kind == "camera":
                    fid = int(args[3])
                    last = self.io_stats["last_source_frame_id"].get(label)
                    if last is not None and fid > last+1:
                        gaps = self.io_stats["source_frame_id_gaps"]
                        gaps[label] = gaps.get(label, 0) + fid-last-1
                    elif last is not None and fid < last:
                        resets = self.io_stats["source_frame_id_resets"]
                        resets[label] = resets.get(label, 0) + 1
                    self.io_stats["last_source_frame_id"][label] = fid
                self.write_queue.put_nowait((self.epoch, kind, args, time.perf_counter()))
                accepted = self.io_stats["accepted"]
                accepted[label] = accepted.get(label, 0) + 1
                if kind == "camera":
                    sizes = self.io_stats["camera_bytes"]
                    sizes[label] = sizes.get(label, 0) + len(args[1])
                self.io_stats["queue_peak"] = max(self.io_stats["queue_peak"], self.write_queue.qsize())
            except queue.Full:
                overflow = self.io_stats["overflow"]
                overflow[label] = overflow.get(label, 0) + 1
                self.last_error = "Recording write queue overflow; data incomplete"

    def _write_loop(self):
        while True:
            epoch, kind, args, enqueued_at = self.write_queue.get()
            started = time.perf_counter()
            label = "camera%d" % args[0] if kind == "camera" else (args[0] if kind == "imu" else kind)
            failed = False
            try:
                if epoch == self.epoch:
                    getattr(self, "add_" + kind)(*args)
            except Exception as error:
                failed = True
                self.last_error = "Recording write failure: %s" % error
                util.log(self.last_error)
            finally:
                with self.ingress_lock:
                    counts = self.io_stats["write_attempts"]
                    counts[label] = counts.get(label, 0) + 1
                    if failed:
                        failures = self.io_stats["worker_failures"]
                        failures[label] = failures.get(label, 0) + 1
                    timings = self.io_stats["max_write_ms_by_source"]
                    timings[label] = max(timings.get(label, 0.0), (time.perf_counter()-started)*1000)
                    self.io_stats["max_queue_wait_ms"] = max(self.io_stats["max_queue_wait_ms"], (started-enqueued_at)*1000)
                    self.io_stats["max_write_ms"] = max(self.io_stats["max_write_ms"], (time.perf_counter()-started)*1000)
                self.write_queue.task_done()

    # ------------------------------------------------------------------ 状态
    @property
    def recording(self):
        return self.mode in ("starting", "recording", "stopping")

    @property
    def capturing(self):
        return self.mode == "recording"

    def elapsed(self):
        with self.lock:
            if self.start_host is None:
                return 0.0
            return max(0.0, time.time() - self.start_host)

    def status(self):
        with self.lock:
            return {
                "state": self.mode,
                "episode_id": self.eid,
                "job_name": self.job,
                "elapsed": round(self.elapsed(), 2),
                "time_sync": dict(self.meta.get("time_sync") or {}) if self.recording else None,
                "mocap_frames": self.mocap_count,
                "camera_frames": {str(i): len(v) for i, v in self.cam_times.items()},
            }

    # ------------------------------------------------------------------ 开始
    def start(self, task, operator, subject, device):
        with self.lock:
            if self.mode != "idle":
                raise RuntimeError("正在录制中")
            handeye.active_id()
            settings = config.load_settings()
            from . import time_sync
            sync_snapshot = time_sync.current()
            excluded = display_only_ids({r["id"]: r.get("name")
                                         for r in (state.get_state().get("rigids") or [])})
            if any(str(settings.get(role)) in excluded for role in
                   ("head_rigid", "left_hand_rigid", "right_hand_rigid")):
                raise ValueError("三角铁单独记录，不能绑定为采集头环或手部刚体")
            job_slug, eid = next_episode(task.get("name") or task.get("id") or "untitled", device)
            root = os.path.join(config.EPISODES_DIR, job_slug, eid)
            for sub in ("rgb", "hand_gt", "head_pose", "calibration", "alignment",
                        "quality", "mocap"):
                os.makedirs(os.path.join(root, sub), exist_ok=True)
            self.job = job_slug
            self.eid = eid
            self.dir = root
            self.mode = "starting"
            self.start_host = time.time()
            self.stop_host = None
            self.epoch = self.start_host
            self.mocap_count = 0
            self.cam_times = {i: [] for i in range(len(config.CAMERAS))}
            self.cam_dropped = {i: 0 for i in range(len(config.CAMERAS))}
            self.cam_writers = {}
            self.cam_preview = {}
            self.last_error = ""
            self.io_stats = self._new_io_stats()
            session_uuid = uuid.uuid4().hex
            self.meta = {
                "schema": "ego-episode-v1",
                "capture_build": config.CAPTURE_BUILD,
                "session_uuid": session_uuid,
                "job_name": job_slug,
                "episode_id": eid,
                "task_snapshot": dict(task),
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
                "resolution": {"record": "%dx%d" % (config.CAM_W, config.CAM_H),
                               "preview_width": config.CAM_PREVIEW_WIDTH},
                "imu": {"enabled": bool(config.IMU_ENABLED),
                        "sample_rate": "device-default",
                        "unit": {"accel": "m/s^2", "gyro": "rad/s"}},
                "rigid_roles": {
                    "head": settings.get("head_rigid"),
                    "left_hand": settings.get("left_hand_rigid"),
                    "right_hand": settings.get("right_hand_rigid"),
                },
                "rigid_names": {str(r.get("id")): r.get("name") or ""
                                for r in (state.get_state().get("rigids") or [])
                                if not display_only(r.get("name"))},
                "sync_method": "software-nearest-neighbor",
                "time_sync": sync_snapshot,
                "cameras": [{"camera": i, "stream_name": n} for i, n in enumerate(CAM_NAMES)],
            }
            util.write_json(os.path.join(root, "metadata.json"), self.meta)
            util.write_json(os.path.join(root, "calibration", "delivery_config.json"),
                            settings.get("delivery") or {})
            util.write_json(os.path.join(root, "calibration", "quality_config.json"), {
                k: settings[k] for k in ("min_duration_s", "sync_p95_limit_ms")})
            util.write_json(os.path.join(root, "calibration", "camera_intrinsic.json"),
                            settings["camera_intrinsic"])
            util.write_json(os.path.join(root, "calibration", "extrinsic_transform.json"),
                            settings["extrinsic_transform"])
            calib = state.get_state().get("camera_calibration")
            if calib:
                util.write_json(os.path.join(root, "calibration", "camera_calibration.json"), calib)
            ext = util.read_json(config.CAMERA_EXTRINSIC_FILE, None)
            if ext:
                util.write_json(os.path.join(root, "calibration", "camera_extrinsic.json"), ext)
            try:
                self.meta["handeye"] = handeye.snapshot_to(
                    os.path.join(root, "calibration", "handeye.json"))
                util.write_json(os.path.join(root, "metadata.json"), self.meta)
            except Exception as e:
                util.log("头眼标定快照失败:", repr(e))
                self.meta["handeye"] = None
            self.mocap_fh = open(os.path.join(root, "mocap", "frames.jsonl"), "w",
                                 encoding="utf-8", buffering=1024 * 256)
            self.mocap_last_flush = time.time()
            self.imu_count = 0
            self.imu_fh = open(os.path.join(root, "mocap", "imu.jsonl"), "w",
                               encoding="utf-8", buffering=1024 * 64)
            self.imu_last_flush = time.time()
            state.update(recording=True, recording_episode=eid)
            self.start_host = time.time()
            self.epoch = self.start_host
            self.mode = "recording"
            util.log("开始录制", eid, self.meta["task_name"], operator, device)
            return eid

    # ------------------------------------------------------------------ 写入
    def add_mocap(self, frame, names=None):
        with self.lock:
            if self.mode not in ("recording", "stopping") or self.mocap_fh is None:
                return
            t = max(0.0, frame["host"] - self.start_host) if self.start_host else 0.0
            names = names if names is not None else {
                r["id"]: r.get("name") for r in (state.get_state().get("rigids") or [])}
            excluded = display_only_ids(names)
            excluded.update(str(rid) for rid, rb in frame["rigids"].items()
                            if rb.get("display_only") or display_only(rb.get("name")))
            rigids = {rid: {key: value for key, value in rb.items()
                            if key not in ("name", "display_only")}
                      for rid, rb in frame["rigids"].items() if str(rid) not in excluded}
            marker_ids = {mid for rid, rb in frame["rigids"].items() if str(rid) in excluded
                          for mid in rb.get("marker_ids", []) if mid is not None}
            row = {"frame": frame["frame"], "t": round(t, 6), "host": frame["host"],
                   "ts_us": frame["ts_us"], "rigids": rigids,
                   "hands": frame.get("hands") or [],
                   "markers": recorded_markers(frame.get("markers") or [], excluded, marker_ids)}
            auxiliary = {str(rid): dict(rb, name="三角铁")
                         for rid, rb in frame["rigids"].items() if str(rid) in excluded}
            if auxiliary:
                row["triangle_iron"] = auxiliary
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

    def add_imu(self, kind, x, y, z, ts_us, index, host):
        with self.lock:
            if self.mode not in ("recording", "stopping") or self.imu_fh is None:
                return
            t = max(0.0, host - self.start_host) if self.start_host else 0.0
            row = {"kind": kind, "t": round(t, 6),
                   "host": round(host, 6), "ts_us": int(ts_us), "index": int(index),
                   "x": round(x, 6), "y": round(y, 6), "z": round(z, 6)}
            try:
                self.imu_fh.write(json.dumps(row, separators=(",", ":")) + "\n")
            except Exception as e:
                self.last_error = "IMU 写盘失败: %s" % e
                return
            self.imu_count += 1
            now = time.time()
            if now - self.imu_last_flush > 1.0:
                self.imu_fh.flush()
                self.imu_last_flush = now

    def add_camera(self, index, jpeg, preview, frame_id, ts_us, host):
        if self.mode not in ("recording", "stopping"):
            return
        with self.lock:
            if self.mode not in ("recording", "stopping"):
                return
            # 丢弃 start_host 之前的编码器残留帧
            if self.start_host and host < self.start_host - 0.05:
                return
            writer = self.cam_writers.get(index)
            if writer is None:
                w, h = jpeg_dims(jpeg) or (config.CAM_W, config.CAM_H)
                path = os.path.join(self.dir, "rgb", "cam%d.avi" % index)
                writer = MjpegAviWriter(path, w, h, config.CAM_FPS)
                self.cam_writers[index] = writer
            pwriter = self.cam_preview.get(index)
            if pwriter is None and preview is not None:
                pw, ph = jpeg_dims(preview) or (config.CAM_PREVIEW_WIDTH,
                                                int(config.CAM_PREVIEW_WIDTH * 3 / 4))
                ppath = os.path.join(self.dir, "rgb", "cam%d.preview.avi" % index)
                pwriter = MjpegAviWriter(ppath, pw, ph, config.CAM_FPS)
                self.cam_preview[index] = pwriter
            t = max(0.0, host - self.start_host) if self.start_host else 0.0
            try:
                writer.write(jpeg)
                if preview is not None:
                    pwriter.write(preview)
            except Exception as e:
                self.last_error = "视频写盘失败: %s" % e
                return
            self.cam_times[index].append({"frame": int(frame_id), "t": round(t, 4),
                                          "ts_us": int(ts_us), "host": host})

    # ------------------------------------------------------------------ 结束
    def stop(self):
        with self.lock:
            if self.mode != "recording":
                raise RuntimeError("当前没有进行中的录制")
            with self.ingress_lock:
                self.stop_host = time.time()
                self.mode = "stopping"
        # Acquisition no longer queues samples; finish every already accepted write.
        self.write_queue.join()
        with self.lock:
            duration = round(self.stop_host - self.start_host, 3)
            self.mode = "idle"
            eid, job, root, meta = self.eid, self.job, self.dir, dict(self.meta)
            writers, previews = self.cam_writers, self.cam_preview
            cam_times = self.cam_times
            mocap_count, imu_count = self.mocap_count, self.imu_count
            recording_error = self.last_error
            io_stats = copy.deepcopy(self.io_stats)
            end_time = util.now_iso()
            camera_drops = state.get_state().get("camera_drops")
            self.cam_writers = {}
            self.cam_preview = {}
            self.cam_times = {i: [] for i in range(len(config.CAMERAS))}
            self.eid = None
            self.job = None
            self.dir = None
            self.start_host = None
            try:
                if self.mocap_fh:
                    self.mocap_fh.flush()
                    self.mocap_fh.close()
            except Exception:
                pass
            self.mocap_fh = None
            try:
                if self.imu_fh:
                    self.imu_fh.flush()
                    self.imu_fh.close()
            except Exception:
                pass
            self.imu_fh = None
            state.update(recording=False, recording_episode=None)
        for i, w in writers.items():
            finish_avi(root, "cam%d" % i, w)
        for i, w in previews.items():
            finish_avi(root, "cam%d.preview" % i, w)
        meta.update(end_time=end_time, duration=duration, quality_status="checking",
                    data_status="recorded", frames={
                        "mocap": mocap_count,
                        "imu": imu_count,
                        "camera": {str(i): len(v) for i, v in cam_times.items()},
                    },
                    camera_drops=camera_drops, recording_error=recording_error or None)
        meta["capture_io"] = io_stats
        meta["camera_drops_scope"] = "connection-cumulative; not episode counts"
        meta["camera_diagnostics"] = {
            str(i): {"written": len(rows),
                     "internal_frame_id_gaps": sum(max(0, b["frame"]-a["frame"]-1)
                                                   for a, b in zip(rows, rows[1:])),
                     "first_t": rows[0]["t"] if rows else None,
                     "last_t": rows[-1]["t"] if rows else None}
            for i, rows in cam_times.items()}
        for i, rows in cam_times.items():
            gaps = [{"after_frame": a["frame"], "before_frame": b["frame"],
                     "t": b["t"], "device_gap_ms": round((b["ts_us"]-a["ts_us"])/1000, 3),
                     "host_gap_ms": round((b["host"]-a["host"])*1000, 3)}
                    for a,b in zip(rows, rows[1:])
                    if b["frame"] > a["frame"]+1 or b["ts_us"]-a["ts_us"] > 50000]
            meta["camera_diagnostics"][str(i)].update(gap_events=len(gaps), gap_examples=gaps[:100],
                received=io_stats["accepted"].get("camera%d" % i, 0))
        util.write_json(os.path.join(root, "metadata.json"), meta)
        # Publish optional raw helper data even while delivery conversion is queued.
        try:
            from pathlib import Path
            from .delivery import export_triangle_iron
            sync = meta.get("time_sync")
            shift = float(sync["timestamp_offset_ms"]) if sync else -float((meta.get("handeye") or {}).get("offset_ms") or 0)
            meta["triangle_iron_samples"] = export_triangle_iron(
                Path(root), Path(root), 0, mocap_count, {"offset_ns": round(shift*1e6)})
        except Exception as e:
            meta["triangle_iron_error"] = str(e)
            util.log("三角铁文件保存失败:", repr(e))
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
        # ---- 同步执行质检（轻量，<1s），让列表页立即能读到 pass/warn/fail ----
        quality = "unchecked"
        try:
            from .analysis import analyze_session
            quality = analyze_session(root, meta)
            util.log("质检完成", eid, "→", quality)
        except Exception as e:
            util.log("质检异常（已降级为 unchecked）:", repr(e))
        meta["quality_status"] = quality
        util.write_json(os.path.join(root, "metadata.json"), meta)
        # ---- 异步排队交付后处理（不阻塞 stop 返回，失败不影响 quality_status）----
        try:
            from .postprocess import enqueue
            enqueue(root)
        except Exception as e:
            util.log("交付后处理排队失败:", repr(e))
        util.log("录制完成 %s 时长 %.1fs 动捕 %d 帧，质检=%s" % (eid, duration, mocap_count, quality))
        return {"episode_id": eid, "job_name": job, "path": root, "duration": duration,
                "quality_status": meta.get("quality_status")}


RECORDER = Recorder()
