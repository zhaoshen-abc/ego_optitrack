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
        s("ob_pipeline_start_with_config", None, C.c_void_p, C.c_void_p, P)
        s("ob_pipeline_stop", None, C.c_void_p, P)
        s("ob_pipeline_wait_for_frameset", C.c_void_p, C.c_void_p, C.c_uint32, P)
        s("ob_frameset_get_frame", C.c_void_p, C.c_void_p, C.c_int, P)
        s("ob_frame_get_data_size", C.c_uint32, C.c_void_p, P)
        s("ob_frame_get_data", C.POINTER(C.c_ubyte), C.c_void_p, P)
        s("ob_frame_get_index", C.c_uint64, C.c_void_p, P)
        s("ob_frame_get_timestamp_us", C.c_uint64, C.c_void_p, P)
        s("ob_delete_frame", None, C.c_void_p, P)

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
        self.start_pipeline = self.dll.ob_pipeline_start_with_config
        self.stop_pipeline = self.dll.ob_pipeline_stop
        self.wait_frameset = self.dll.ob_pipeline_wait_for_frameset
        self.get_frame = self.dll.ob_frameset_get_frame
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
        e = self._err()
        self.start_pipeline(self.pipe, cfg, C.byref(e))
        if e:
            raise RuntimeError("启动四目视频流失败: %s" % self.errmsg(e))

    def stop(self):
        if self.pipe:
            try:
                self.stop_pipeline(self.pipe, C.byref(self._err()))
            except Exception:
                pass
            self.pipe = None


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
        self.dropped = 0

    def submit(self, raw, fid, ts_us, host):
        with self.cond:
            if len(self.queue) > 6:
                self.queue.popleft()
                self.dropped += 1
            self.queue.append((raw, fid, ts_us, host))
            self.cond.notify()

    def run(self):
        while True:
            try:
                with self.cond:
                    while not self.queue:
                        self.cond.wait()
                    raw, fid, ts_us, host = self.queue.popleft()
                capturing = RECORDER.capturing
                width = config.CAM_PREVIEW_WIDTH
                jpg = encode_jpeg(raw, width, config.CAM_REC_QUALITY if capturing else config.CAM_PREVIEW_QUALITY)
                if capturing:
                    RECORDER.add_camera(self.index, jpg, fid, ts_us, host)
                    continue
                if host - self.last_preview < config.CAM_PREVIEW_INTERVAL:
                    continue
                self.last_preview = host
                Hub.broadcast({
                    "type": "camera",
                    "camera": self.index,
                    "stream_name": self.name_cn,
                    "image": "data:image/jpeg;base64," + base64.b64encode(jpg).decode("ascii"),
                    "frame_id": int(fid),
                    "t": round(host - RECORDER.epoch, 3),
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
                for enc in encoders:
                    with enc.cond:
                        enc.queue.clear()
                        enc.dropped = 0
                        enc.last_preview = 0.0
                for i in range(len(config.CAMERAS)):
                    self.hz_counter[i] = [0, time.time()]
                    self.last_fid[i] = None
                state.update(camera_ok=True, camera_message="四目在线 %s" % cam.name,
                             camera_sn=cam.sn,
                             camera_fps=[0.0] * len(config.CAMERAS),
                             last_camera_at=[0.0] * len(config.CAMERAS))
                util.log("头环四目视频流已启动")
                backoff = 2.0  # 连上后退避复位
                while True:
                    e = cam._err()
                    fs = cam.wait_frameset(cam.pipe, 1000, C.byref(e))
                    if not fs:
                        if e:
                            raise RuntimeError(cam.errmsg(e))
                        continue
                    now = time.time()
                    for i, (_sensor, ftype, _name) in enumerate(config.CAMERAS):
                        frame = cam.get_frame(fs, ftype, C.byref(cam._err()))
                        if not frame:
                            continue
                        size = cam.frame_size(frame, C.byref(cam._err()))
                        ptr = cam.frame_data(frame, C.byref(cam._err()))
                        fid = cam.frame_index(frame, C.byref(cam._err()))
                        ts = cam.frame_ts(frame, C.byref(cam._err()))
                        if ptr and size:
                            raw = C.string_at(ptr, size)
                            encoders[i].submit(raw, int(fid), int(ts), now)
                            self._count(i, int(fid), now)
                        cam.del_frame(frame, C.byref(cam._err()))
                    cam.del_frame(fs, C.byref(cam._err()))
            except Exception as e:
                util.log("相机异常:", str(e))
                state.update(camera_ok=False, camera_message="头环不可用: %s" % str(e),
                             camera_fps=[0.0] * len(config.CAMERAS),
                             last_camera_at=[0.0] * len(config.CAMERAS))
                try:
                    cam.stop()
                except Exception:
                    pass
                # 等待 USB 重枚举
                util.log("%.1fs 后重试相机..." % backoff)
                time.sleep(backoff)
                backoff = min(backoff * 1.5, 10.0)  # 指数退避，上限 10s

    def _count(self, i, fid, now):
        state.update(last_camera_at=_replace_at(i, now))
        self.hz_counter[i][0] += 1
        elapsed = now - self.hz_counter[i][1]
        if elapsed >= 1.0:
            fps = self.hz_counter[i][0] / elapsed
            self.hz_counter[i] = [0, now]
            fps_list = list(state.get_state()["camera_fps"])
            fps_list[i] = round(fps, 1)
            state.update(camera_fps=fps_list)
        if self.last_fid[i] is not None and fid > self.last_fid[i] + 1:
            self.drops[i] += fid - self.last_fid[i] - 1
        self.last_fid[i] = fid


def _replace_at(i, now):
    arr = list(state.get_state()["last_camera_at"])
    arr[i] = now
    return arr
