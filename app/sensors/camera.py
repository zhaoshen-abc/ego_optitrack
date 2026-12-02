# -*- coding: utf-8 -*-
"""Orbbec EGO-4B 四目相机数据源：30fps 采集，480 宽编码，录制时直接写入 AVI。"""
import base64
import collections
import ctypes as C
import io
import os
import threading
import time

from .. import config, state, util
from ..hub import Hub
from ..recorder import RECORDER

CAM_NAMES = [c[2] for c in config.CAMERAS]
VIDEO_INDEX = {ftype: i for i, (_s, ftype, _n) in enumerate(config.CAMERAS)}

# 丢帧诊断：sdk=设备帧号跳号（USB/SDK 交付丢帧），encoder=本地编码队列溢出
DROP_STATS = {"sdk": [0] * len(config.CAMERAS),
              "encoder": [0] * len(config.CAMERAS)}

DISTORTION_MODELS = ["none", "modified_brown_conrady", "inverse_brown_conrady",
                     "brown_conrady", "brown_conrady_k6", "kannala_brandt4"]


class ObFloat3D(C.Structure):
    """对应 SDK 的 ob_float3d：加速度/角速度三分量。"""
    _fields_ = [("x", C.c_float), ("y", C.c_float), ("z", C.c_float)]


class ObExtrinsic(C.Structure):
    """对应 SDK 的 ob_extrinsic：3x3 旋转矩阵 + 平移（mm）。"""
    _fields_ = [("rot", C.c_float * 9), ("trans", C.c_float * 3)]


class ObIntrinsic(C.Structure):
    """对应 SDK 的 ob_camera_intrinsic。"""
    _fields_ = [("fx", C.c_float), ("fy", C.c_float),
                ("cx", C.c_float), ("cy", C.c_float),
                ("width", C.c_int16), ("height", C.c_int16)]


class ObDistortion(C.Structure):
    """对应 SDK 的 ob_camera_distortion。"""
    _fields_ = [("k1", C.c_float), ("k2", C.c_float), ("k3", C.c_float), ("k4", C.c_float),
                ("k5", C.c_float), ("k6", C.c_float), ("p1", C.c_float), ("p2", C.c_float),
                ("model", C.c_int)]


class ObCamera(object):
    """OrbbecSDK C API 的最小封装。"""

    def __init__(self, bin_dir):
        self.bin_dir = bin_dir
        self.pipe = None

    def _sig(self, name, restype, *argtypes):
        f = getattr(self.dll, name)
        f.restype = restype
        f.argtypes = list(argtypes)
        return f

    def _err(self):
        return C.c_void_p()

    def load(self):
        dll_path = os.path.join(self.bin_dir, "OrbbecSDK.dll")
        try:
            os.add_dll_directory(self.bin_dir)
        except Exception:
            pass
        self.dll = C.CDLL(dll_path)
        P = C.POINTER(C.c_void_p)
        s = self._sig
        s("ob_create_context", C.c_void_p, P)
        s("ob_error_get_message", C.c_char_p, C.c_void_p)
        s("ob_query_device_list", C.c_void_p, C.c_void_p, P)
        s("ob_device_list_get_count", C.c_uint32, C.c_void_p, P)
        s("ob_device_list_get_device", C.c_void_p, C.c_void_p, C.c_uint32, P)
        s("ob_device_list_get_device_serial_number", C.c_char_p, C.c_void_p, C.c_uint32, P)
        s("ob_device_list_get_device_name", C.c_char_p, C.c_void_p, C.c_uint32, P)
        s("ob_create_pipeline_with_device", C.c_void_p, C.c_void_p, P)
        s("ob_create_config", C.c_void_p, P)
        s("ob_config_enable_video_stream", None, C.c_void_p, C.c_int, C.c_uint32,
          C.c_uint32, C.c_uint32, C.c_int, P)
        s("ob_config_enable_accel_stream", None, C.c_void_p, C.c_int, C.c_int, P)
        s("ob_config_enable_gyro_stream", None, C.c_void_p, C.c_int, C.c_int, P)
        s("ob_config_set_frame_aggregate_output_mode", None, C.c_void_p, C.c_int, P)
        s("ob_pipeline_start_with_config", None, C.c_void_p, C.c_void_p, P)
        s("ob_pipeline_stop", None, C.c_void_p, P)
        s("ob_pipeline_wait_for_frameset", C.c_void_p, C.c_void_p, C.c_uint32, P)
        s("ob_frameset_get_frame", C.c_void_p, C.c_void_p, C.c_int, P)
        s("ob_frameset_get_count", C.c_uint32, C.c_void_p, P)
        s("ob_frameset_get_frame_by_index", C.c_void_p, C.c_void_p, C.c_uint32, P)
        s("ob_frame_get_type", C.c_int, C.c_void_p, P)
        s("ob_pipeline_get_stream_profile_list", C.c_void_p, C.c_void_p, C.c_int, P)
        s("ob_stream_profile_list_get_video_stream_profile", C.c_void_p, C.c_void_p,
          C.c_int, C.c_int, C.c_int, C.c_int, P)
        s("ob_stream_profile_list_get_accel_stream_profile", C.c_void_p, C.c_void_p,
          C.c_int, C.c_int, P)
        s("ob_stream_profile_list_get_gyro_stream_profile", C.c_void_p, C.c_void_p,
          C.c_int, C.c_int, P)
        s("ob_stream_profile_list_get_profile", C.c_void_p, C.c_void_p, C.c_int, P)
        s("ob_stream_profile_get_extrinsic_to", ObExtrinsic, C.c_void_p, C.c_void_p, P)
        s("ob_frame_get_data_size", C.c_uint32, C.c_void_p, P)
        s("ob_frame_get_data", C.POINTER(C.c_ubyte), C.c_void_p, P)
        s("ob_frame_get_index", C.c_uint64, C.c_void_p, P)
        s("ob_frame_get_timestamp_us", C.c_uint64, C.c_void_p, P)
        s("ob_delete_frame", None, C.c_void_p, P)
        self.vs_intrinsic = self._sig("ob_video_stream_profile_get_intrinsic",
                                      ObIntrinsic, C.c_void_p, P)
        self.vs_distortion = self._sig("ob_video_stream_profile_get_distortion",
                                       ObDistortion, C.c_void_p, P)
        self.frame_profile = self._sig("ob_frame_get_stream_profile", C.c_void_p, C.c_void_p, P)
        self.del_profile = self._sig("ob_delete_stream_profile", None, C.c_void_p, P)

        self.errmsg = self.dll.ob_error_get_message
        self.create_context = self.dll.ob_create_context
        self.query_device_list = self.dll.ob_query_device_list
        self.count_devices = self.dll.ob_device_list_get_count
        self.get_device = self.dll.ob_device_list_get_device
        self.get_sn = self.dll.ob_device_list_get_device_serial_number
        self.get_dev_name = self.dll.ob_device_list_get_device_name
        self.make_pipeline = self.dll.ob_create_pipeline_with_device
        self.make_config = self.dll.ob_create_config
        self.enable_stream = self.dll.ob_config_enable_video_stream
        self.enable_accel = self.dll.ob_config_enable_accel_stream
        self.enable_gyro = self.dll.ob_config_enable_gyro_stream
        self.set_aggregate = self.dll.ob_config_set_frame_aggregate_output_mode
        self.accel_value = self._sig("ob_accel_frame_get_value", ObFloat3D, C.c_void_p, P)
        self.gyro_value = self._sig("ob_gyro_frame_get_value", ObFloat3D, C.c_void_p, P)
        self.start_pipeline = self.dll.ob_pipeline_start_with_config
        self.stop_pipeline = self.dll.ob_pipeline_stop
        self.wait_frameset = self.dll.ob_pipeline_wait_for_frameset
        self.get_frame = self.dll.ob_frameset_get_frame
        self.frameset_count = self.dll.ob_frameset_get_count
        self.frameset_at = self.dll.ob_frameset_get_frame_by_index
        self.frame_type = self.dll.ob_frame_get_type
        self.get_profile_list = self.dll.ob_pipeline_get_stream_profile_list
        self.video_profile = self.dll.ob_stream_profile_list_get_video_stream_profile
        self.accel_profile = self.dll.ob_stream_profile_list_get_accel_stream_profile
        self.gyro_profile = self.dll.ob_stream_profile_list_get_gyro_stream_profile
        self.profile_at = self.dll.ob_stream_profile_list_get_profile
        self.extrinsic_to = self.dll.ob_stream_profile_get_extrinsic_to
        self.frame_size = self.dll.ob_frame_get_data_size
        self.frame_data = self.dll.ob_frame_get_data
        self.frame_index = self.dll.ob_frame_get_index
        self.frame_ts = self.dll.ob_frame_get_timestamp_us
        self.del_frame = self.dll.ob_delete_frame

        self.ctx = self.create_context(C.byref(self._err()))
        dev_list = self.query_device_list(self.ctx, C.byref(self._err()))
        if not dev_list:
            raise RuntimeError("未发现 Orbbec 设备（请确认 EGOViewer 已关闭）")
        if self.count_devices(dev_list, C.byref(self._err())) < 1:
            raise RuntimeError("未发现 Orbbec 设备")
        self.device = self.get_device(dev_list, 0, C.byref(self._err()))
        self.sn = (self.get_sn(dev_list, 0, C.byref(self._err())) or b"").decode("utf-8", "ignore")
        self.name = (self.get_dev_name(dev_list, 0, C.byref(self._err())) or b"").decode(
            "utf-8", "ignore")

    def start(self):
        e = self._err()
        self.pipe = self.make_pipeline(self.device, C.byref(e))
        if e or not self.pipe:
            raise RuntimeError("创建相机管道失败")
        cfg = self.make_config(C.byref(self._err()))
        for sensor, _ft, _name in config.CAMERAS:
            e = self._err()
            self.enable_stream(cfg, sensor, config.CAM_W, config.CAM_H, config.CAM_FPS, 5,
                               C.byref(e))
            if e:
                raise RuntimeError("配置相机通道 %s 失败: %s" % (sensor, self.errmsg(e)))
        if config.IMU_ENABLED:
            # 关闭帧集聚合：每帧单独出帧集，避免 IMU 在等待四路视频时被丢弃
            e = self._err()
            self.set_aggregate(cfg, 3, C.byref(e))
            if e:
                util.log("设置帧集聚合模式失败: %s" % self.errmsg(e))
            for fn, fs_range, name in ((self.enable_accel, config.IMU_ACCEL_FS, "加速度计"),
                                       (self.enable_gyro, config.IMU_GYRO_FS, "陀螺仪")):
                e = self._err()
                fn(cfg, fs_range, config.IMU_RATE, C.byref(e))
                if e:
                    util.log("IMU %s 启用失败: %s" % (name, self.errmsg(e)))
        e = self._err()
        self.start_pipeline(self.pipe, cfg, C.byref(e))
        if e:
            raise RuntimeError("启动四目视频流失败: %s" % self.errmsg(e))
        self.extrinsic = self._read_extrinsics()
        if self.extrinsic:
            util.write_json(config.CAMERA_EXTRINSIC_FILE, self.extrinsic)
            util.log("外参已读取：%d 路相机 + IMU %s（参考 cam0）"
                     % (len(self.extrinsic["cameras"]),
                        "/".join(sorted(self.extrinsic["imu"])) or "无"))

    def _read_extrinsics(self):
        """读取四目之间及 IMU→cam0 的外参（SDK 出厂标定）。"""
        ext = {"schema": "ego-camera-extrinsic-v1",
               "source": "orbbec-sdk",
               "reference": "cam0",
               "note": "rot 为 3x3 行优先旋转矩阵，trans 平移单位 mm，表示 source→cam0",
               "cameras": {}, "imu": {}}
        profs = {}
        for i, (sensor, _ft, _name) in enumerate(config.CAMERAS):
            lst = self.get_profile_list(self.pipe, sensor, C.byref(self._err()))
            if not lst:
                continue
            p = self.video_profile(lst, config.CAM_W, config.CAM_H,
                                   config.CAM_FPS, 5, C.byref(self._err()))
            if not p:
                p = self.profile_at(lst, 0, C.byref(self._err()))
            if p:
                profs[i] = p
        ref = profs.get(0)
        if not ref:
            return None
        for i, p in sorted(profs.items()):
            if i == 0:
                ext["cameras"]["0"] = {"rot": [1, 0, 0, 0, 1, 0, 0, 0, 1],
                                       "trans": [0, 0, 0], "identity": True}
                continue
            e = self._err()
            x = self.extrinsic_to(p, ref, C.byref(e))
            if e:
                util.log("相机 %d→cam0 外参读取失败: %s" % (i, self.errmsg(e)))
                continue
            ext["cameras"][str(i)] = {
                "rot": [round(float(v), 8) for v in x.rot],
                "trans": [round(float(v), 4) for v in x.trans],
            }
        for sensor, kind, getter, fs, rate in (
                (4, "accel", self.accel_profile, config.IMU_ACCEL_FS, config.IMU_RATE),
                (5, "gyro", self.gyro_profile, config.IMU_GYRO_FS, config.IMU_RATE)):
            if not config.IMU_ENABLED:
                continue
            lst = self.get_profile_list(self.pipe, sensor, C.byref(self._err()))
            if not lst:
                continue
            p = getter(lst, fs, rate, C.byref(self._err()))
            if not p:
                p = self.profile_at(lst, 0, C.byref(self._err()))
            if not p:
                continue
            e = self._err()
            x = self.extrinsic_to(p, ref, C.byref(e))
            if e:
                util.log("IMU %s→cam0 外参读取失败: %s" % (kind, self.errmsg(e)))
                continue
            ext["imu"][kind] = {
                "rot": [round(float(v), 8) for v in x.rot],
                "trans": [round(float(v), 4) for v in x.trans],
            }
        ext["read_at"] = util.now_iso()
        return ext

    def stop(self):
        if self.pipe:
            try:
                self.stop_pipeline(self.pipe, C.byref(self._err()))
            except Exception:
                pass
            self.pipe = None

    def stream_calib(self, frame):
        """从帧的流配置读取该路相机的真实内参与畸变系数（原生分辨率）。"""
        e = self._err()
        prof = self.frame_profile(frame, C.byref(e))
        if not prof:
            return None
        try:
            e = self._err()
            intr = self.vs_intrinsic(prof, C.byref(e))
            e = self._err()
            dist = self.vs_distortion(prof, C.byref(e))
        finally:
            self.del_profile(prof, C.byref(self._err()))
        model = int(dist.model)
        if int(intr.width) <= 0 or float(intr.fx) <= 0:
            return None
        return {
            "width": int(intr.width), "height": int(intr.height),
            "fx": round(float(intr.fx), 3), "fy": round(float(intr.fy), 3),
            "cx": round(float(intr.cx), 3), "cy": round(float(intr.cy), 3),
            "distortion": {
                "model": DISTORTION_MODELS[model] if 0 <= model < len(DISTORTION_MODELS) else str(model),
                "k1": round(float(dist.k1), 8), "k2": round(float(dist.k2), 8),
                "k3": round(float(dist.k3), 8), "k4": round(float(dist.k4), 8),
                "k5": round(float(dist.k5), 8), "k6": round(float(dist.k6), 8),
                "p1": round(float(dist.p1), 8), "p2": round(float(dist.p2), 8),
            },
        }


def build_calib(cam, parts):
    """把四路 SDK 内参整理成可落盘的标定记录（含缩放到落盘分辨率的内参）。"""
    cams = []
    for i, (sensor, _ft, name) in enumerate(config.CAMERAS):
        info = parts.get(i)
        if not info:
            continue
        scale = float(config.CAM_PREVIEW_WIDTH) / max(1, info["width"])
        cams.append({
            "camera": i,
            "stream_name": name,
            "sensor": sensor,
            "intrinsic": {k: info[k] for k in ("width", "height", "fx", "fy", "cx", "cy")},
            "distortion": info["distortion"],
            "scaled_intrinsic": {
                "width": config.CAM_PREVIEW_WIDTH,
                "height": int(round(info["height"] * scale)),
                "fx": round(info["fx"] * scale, 3),
                "fy": round(info["fy"] * scale, 3),
                "cx": round(info["cx"] * scale, 3),
                "cy": round(info["cy"] * scale, 3),
            },
        })
    return {
        "schema": "ego-camera-calib-v1",
        "source": "orbbec-sdk",
        "device": {"name": cam.name, "sn": cam.sn},
        "read_at": util.now_iso(),
        "note": "intrinsic/distortion 为设备原生分辨率下的真实参数；scaled_intrinsic 按落盘宽度等比缩放",
        "cameras": cams,
    }


def encode_jpeg(raw, width=config.CAM_PREVIEW_WIDTH, quality=config.CAM_PREVIEW_QUALITY):
    try:
        from PIL import Image
        img = Image.open(io.BytesIO(raw))
        img.draft("RGB", (width, int(width * 3 / 4)))
        img = img.convert("RGB")
        w, h = img.size
        if w > width:
            img = img.resize((width, max(1, int(h * width / w))), Image.BILINEAR)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=quality)
        return buf.getvalue()
    except Exception:
        return raw


class CamEncoder(threading.Thread):
    """每路一个编码线程，避免 1920x1200 解码阻塞取流线程。"""

    def __init__(self, index):
        threading.Thread.__init__(self, daemon=True)
        self.index = index
        self.name_cn = CAM_NAMES[index]
        self.queue = collections.deque()
        self.cond = threading.Condition()
        self.last_preview = 0.0
        self.last_submission = None
        self.dropped = 0

    def submit(self, raw, fid, ts_us, host):
        if raw[:2] == b"\xff\xd8":
            RECORDER.enqueue_sample("camera", self.index, raw, None, fid, ts_us, host)
        elif RECORDER.capturing:
            RECORDER.last_error = "Camera delivered non-MJPEG data; recording frame rejected"
        # Preview is optional: never make SDK draining wait for UI locks.
        now = time.monotonic()
        interval = config.CAM_RECORD_PREVIEW_INTERVAL if RECORDER.capturing else config.CAM_PREVIEW_INTERVAL
        if self.last_submission is not None and now-self.last_submission < interval:
            return
        if not Hub.lock.acquire(blocking=False):
            return
        try:
            if not Hub.clients:
                return
        finally:
            Hub.lock.release()
        if not self.cond.acquire(blocking=False):
            return
        try:
            if self.queue:
                self.queue.popleft()
            self.queue.append((raw, fid, ts_us, host))
            self.last_submission = now
            self.cond.notify()
        finally:
            self.cond.release()

    def run(self):
        while True:
            try:
                with self.cond:
                    while not self.queue:
                        self.cond.wait()
                    raw, fid, ts_us, host = self.queue.popleft()
                jpg = encode_jpeg(raw, config.CAM_PREVIEW_WIDTH,
                                  config.CAM_PREVIEW_QUALITY)
                self.last_preview = host
                Hub.broadcast({
                    "type": "camera",
                    "camera": self.index,
                    "stream_name": self.name_cn,
                    "image": "data:image/jpeg;base64," + base64.b64encode(jpg).decode("ascii"),
                    "frame_id": int(fid),
                    "t": round(host - RECORDER.epoch, 3),
                    "host": round(host, 6),
                })
            except Exception as e:
                util.log("相机 %d 编码异常（丢弃）:" % self.index, str(e))
                # 单次坏帧不杀线程，继续等下一帧


class CameraSource(threading.Thread):
    def __init__(self):
        threading.Thread.__init__(self, daemon=True)
        self.hz_counter = [[0, time.time()] for _ in config.CAMERAS]
        self.last_fid = [None] * len(config.CAMERAS)
        self.drops = [0] * len(config.CAMERAS)
        self.last_hosts = [0.0] * len(config.CAMERAS)
        self.last_health_update = 0.0
        self.calib = None
        self.imu_seen = False
        self._restart = threading.Event()

    def restart(self):
        """请求断开并立即重连头环。"""
        self._restart.set()

    def run(self):
        bin_dir = util.find_orbbec_bin()
        if not bin_dir:
            state.update(camera_message="未找到 OrbbecSDK")
            util.log("未找到 OrbbecSDK.dll，头环不可用")
            return
        util.log("OrbbecSDK 目录:", bin_dir)
        encoders = [CamEncoder(i) for i in range(len(config.CAMERAS))]
        for enc in encoders:
            enc.start()

        backoff = 2.0  # 初始 2 秒，拔插后快速响应
        while True:
            cam = ObCamera(bin_dir)
            try:
                cam.load()
                util.log("头环已识别 %s SN=%s" % (cam.name, cam.sn))
                cam.start()
                # 连上后重置编码器状态与计数器，丢弃断联期间残留帧
                DROP_STATS["sdk"] = [0] * len(config.CAMERAS)
                DROP_STATS["encoder"] = [0] * len(config.CAMERAS)
                for enc in encoders:
                    with enc.cond:
                        enc.queue.clear()
                        enc.dropped = 0
                        enc.last_preview = 0.0
                        enc.last_submission = None
                for i in range(len(config.CAMERAS)):
                    self.hz_counter[i] = [0, time.time()]
                    self.last_fid[i] = None
                self.drops = [0] * len(config.CAMERAS)
                state.update(camera_ok=True, camera_message="四目在线 %s" % cam.name,
                             camera_sn=cam.sn,
                             camera_fps=[0.0] * len(config.CAMERAS),
                             last_camera_at=[0.0] * len(config.CAMERAS))
                util.log("头环四目视频流已启动")
                backoff = 2.0  # 连上后退避复位
                self.calib = None
                parts = {}
                while True:
                    if self._restart.is_set():
                        self._restart.clear()
                        util.log("手动重连头环")
                        raise RuntimeError("手动重连")
                    e = cam._err()
                    fs = cam.wait_frameset(cam.pipe, 1000, C.byref(e))
                    if not fs:
                        if e:
                            raise RuntimeError(cam.errmsg(e))
                        continue
                    now = time.time()
                    self._consume_frameset(cam, fs, encoders, now, parts)
                    if self.calib is None and len(parts) == len(config.CAMERAS):
                        self.calib = build_calib(cam, parts)
                        self._save_calib(self.calib)
            except Exception as e:
                manual = str(e) == "手动重连"
                if not manual:
                    util.log("相机异常:", str(e))
                state.update(camera_ok=False, camera_message="头环不可用: %s" % str(e),
                             camera_fps=[0.0] * len(config.CAMERAS),
                             last_camera_at=[0.0] * len(config.CAMERAS))
                try:
                    cam.stop()
                except Exception:
                    pass
                if manual:
                    backoff = 2.0
                else:
                    # 等待 USB 重枚举
                    util.log("%.1fs 后重试相机..." % backoff)
                    time.sleep(backoff)
                    backoff = min(backoff * 1.5, 10.0)  # 指数退避，上限 10s

    def _consume_frameset(self, cam, fs, encoders, now, parts):
        try:
            n = int(cam.frameset_count(fs, C.byref(cam._err())))
            for k in range(n):
                frame = cam.frameset_at(fs, k, C.byref(cam._err()))
                if not frame:
                    continue
                try:
                    ftype = int(cam.frame_type(frame, C.byref(cam._err())))
                    i = VIDEO_INDEX.get(ftype)
                    if i is not None:
                        self._handle_video(cam, i, frame, encoders, now, parts)
                    elif config.IMU_ENABLED and ftype in (4, 7):
                        self._read_imu_frame(cam, frame, "accel" if ftype == 4 else "gyro", now)
                finally:
                    cam.del_frame(frame, C.byref(cam._err()))
            if n <= 0:
                for i, (_sensor, ftype, _name) in enumerate(config.CAMERAS):
                    frame = cam.get_frame(fs, ftype, C.byref(cam._err()))
                    if frame:
                        try:
                            self._handle_video(cam, i, frame, encoders, now, parts)
                        finally:
                            cam.del_frame(frame, C.byref(cam._err()))
        finally:
            cam.del_frame(fs, C.byref(cam._err()))

    def _save_calib(self, calib):
        util.write_json(config.CAMERA_CALIB_FILE, calib)
        state.update(camera_calibration=calib)
        for c in calib.get("cameras") or []:
            it, d = c["intrinsic"], c["distortion"]
            util.log("内参 CAM%d %s: %dx%d fx=%.1f fy=%.1f cx=%.1f cy=%.1f · 畸变 %s "
                     "k1=%.5f k2=%.5f k3=%.5f p1=%.5f p2=%.5f" % (
                         c["camera"], c["stream_name"], it["width"], it["height"],
                         it["fx"], it["fy"], it["cx"], it["cy"], d["model"],
                         d["k1"], d["k2"], d["k3"], d["p1"], d["p2"]))

    def _handle_video(self, cam, i, frame, encoders, now, parts):
        size = cam.frame_size(frame, C.byref(cam._err()))
        ptr = cam.frame_data(frame, C.byref(cam._err()))
        fid = cam.frame_index(frame, C.byref(cam._err()))
        ts = cam.frame_ts(frame, C.byref(cam._err()))
        if ptr and size:
            raw = C.string_at(ptr, size)
            encoders[i].submit(raw, int(fid), int(ts), now)
            self._count(i, int(fid), now)
        if self.calib is None and i not in parts:
            info = cam.stream_calib(frame)
            if info:
                parts[i] = info

    def _read_imu_frame(self, cam, frame, kind, now):
        """读单帧加速度/角速度，录制时写入 imu.jsonl。"""
        e = cam._err()
        v = (cam.accel_value if kind == "accel" else cam.gyro_value)(frame, C.byref(e))
        if e:
            return
        ts = int(cam.frame_ts(frame, C.byref(cam._err())))
        idx = int(cam.frame_index(frame, C.byref(cam._err())))
        RECORDER.enqueue_sample("imu", kind, float(v.x), float(v.y), float(v.z), ts, idx, now)
        if not self.imu_seen:
            self.imu_seen = True
            util.log("IMU 数据已接入（accel m/s²，gyro rad/s）")

    def _count(self, i, fid, now):
        self.last_hosts[i] = now
        if now - self.last_health_update >= 0.25:
            state.update(last_camera_at=list(self.last_hosts))
            self.last_health_update = now
        if self.last_fid[i] is not None and fid > self.last_fid[i] + 1:
            self.drops[i] += fid - self.last_fid[i] - 1
            DROP_STATS["sdk"][i] = self.drops[i]
        self.last_fid[i] = fid
        self.hz_counter[i][0] += 1
        elapsed = now - self.hz_counter[i][1]
        if elapsed >= 1.0:
            fps = self.hz_counter[i][0] / elapsed
            self.hz_counter[i] = [0, now]
            fps_list = list(state.get_state()["camera_fps"])
            fps_list[i] = round(fps, 1)
            state.update(camera_fps=fps_list)
            # 丢帧诊断：sdk=设备未交付（帧号跳号），encoder=本地编码队列溢出
            state.update(camera_drops={"sdk": list(self.drops),
                                       "encoder": list(DROP_STATS["encoder"])})


def _replace_at(i, now):
    arr = list(state.get_state()["last_camera_at"])
    arr[i] = now
    return arr
