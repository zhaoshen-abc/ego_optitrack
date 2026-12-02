# -*- coding: utf-8 -*-
"""全局配置：端口、硬件参数、存储路径、可持久化设置。"""
import json
import os
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEB_DIR = os.path.join(ROOT, "web")
DATA_DIR = os.path.join(ROOT, "data")
EPISODES_DIR = os.path.join(DATA_DIR, "episodes")
EXPORT_DIR = os.path.join(DATA_DIR, "exports")
TASKS_FILE = os.path.join(DATA_DIR, "tasks.json")
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
CAMERA_CALIB_FILE = os.path.join(DATA_DIR, "camera_calibration.json")
CAMERA_EXTRINSIC_FILE = os.path.join(DATA_DIR, "camera_extrinsic.json")
LOG_DIR = os.path.join(DATA_DIR, "logs")

def _load_tos_config(path):
    try:
        with open(path, "r", encoding="utf-8") as file:
            data = json.load(file)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        raise RuntimeError("Cannot read local TOS configuration") from error
    if not isinstance(data, dict):
        raise ValueError("Local TOS configuration must be a JSON object")
    return data


# Local credentials stay outside Git and HTTP settings. Environment takes priority.
TOS_CONFIG_FILE = os.environ.get("TOS_CONFIG_FILE", os.path.join(ROOT, "tos.local.json"))
_TOS_CONFIG = _load_tos_config(TOS_CONFIG_FILE)


def _tos_value(name, default):
    return str(os.environ.get(name, _TOS_CONFIG.get(name, default)) or "")


TOS_ENABLED = _tos_value("TOS_ENABLED", "1").lower() not in ("0", "false", "no", "")
TOS_ACCESS_KEY = _tos_value("TOS_ACCESS_KEY", "")
TOS_SECRET_KEY = _tos_value("TOS_SECRET_KEY", "")
TOS_BUCKET = _tos_value("TOS_BUCKET", "ego-motion-capture")
TOS_REGION = _tos_value("TOS_REGION", "cn-beijing")
TOS_ENDPOINT = _tos_value("TOS_ENDPOINT", "tos-cn-beijing.volces.com")
TOS_PREFIX = _tos_value("TOS_PREFIX", "ego_optitrack/deliveries").strip("/")

HTTP_PORTS = [8899, 8900, 8901, 8902]
WS_PORTS = [8765, 8766, 8767]

MOCAP_IP = os.environ.get("LUMO_IP", "127.0.0.1")
MOCAP_PORT = int(os.environ.get("LUMO_PORT", "6868"))
LUOMO_CANDIDATES = [
    r"C:\Users\admin\Downloads\数据手套测试\数据手套测试\LuMo_采集上位机_便携版\sample\Python\LuMoSDKPy",
]
ORBBEC_BIN_CANDIDATES = [
    r"D:\OrbbecSDK_v2.10.6_202611162234_42c35cfb_win_x64\bin",
    r"C:\Users\admin\Downloads\EGOViewer_v2.0.25_202611170009_de42d2c4_win_x64",
]

# 四目：左 / 右 / 左侧 / 右侧（sensor 类型, 帧类型, 名称）
CAMERAS = [
    (11, 13, "左目 LEFT"),
    (12, 14, "右目 RIGHT"),
    (14, 16, "侧左 SIDE-L"),
    (15, 17, "侧右 SIDE-R"),
]
CAM_W, CAM_H, CAM_FPS = 1920, 1200, 30
CAM_PREVIEW_WIDTH = 480        # 实时预览宽度
CAM_PREVIEW_QUALITY = 72
CAM_PREVIEW_INTERVAL = 0.10    # 空闲预览每路 10fps
CAM_REC_QUALITY = 72           # 非 MJPG 原始帧转码时的落盘质量
CAM_REC_FULL_RES = True        # 录制保存设备原始 1920x1200 MJPG（不做缩图）
MOCAP_FPS = 120

# 头环 IMU（Orbbec 内置加速度计/陀螺仪）：量程/采样率交给设备默认档
# （EGOPro 不提供 4g/200Hz 档，显式指定会导致四目流启动失败）
IMU_ENABLED = os.environ.get("EGO_IMU_ENABLED", "1").lower() not in ("0", "false", "no")
CAM_RECORD_PREVIEW_INTERVAL = 0.25  # 录制时预览 4fps；原始视频仍为 30fps
CAPTURE_BUILD = "capture-diagnostics-v2"
IMU_ACCEL_FS = -1      # OB_ACCEL_FS_UNKNOWN = 由设备决定
IMU_GYRO_FS = -1       # OB_GYRO_FS_UNKNOWN = 由设备决定
IMU_RATE = 0           # 设备默认档（显式 200Hz/4g 档 EGOPro 不支持）

DEFAULT_SETTINGS = {
    "operator": "",
    "device_id": "EGO-4B-01",
    "head_rigid": None,        # 头环对应的刚体 id
    "left_hand_rigid": None,   # 左手工装刚体 id
    "right_hand_rigid": None,  # 右手工装刚体 id
    "camera_intrinsic": {
        "width": 480, "height": 300,
        "fx": 320.0, "fy": 320.0, "cx": 240.0, "cy": 150.0,
    },
    "extrinsic_transform": {
        "description": "头环刚体 -> RGB 相机 的 4x4 变换（行优先），默认单位阵",
        "matrix": [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]],
    },
    "min_duration_s": 3.0,
    "sync_p95_limit_ms": 33.0,
    "delivery": {"enabled": True, "images": True, "video_format": "images"},
}

_SETTINGS_LOCK = threading.Lock()


def ensure_dirs():
    for p in (DATA_DIR, EPISODES_DIR, EXPORT_DIR, LOG_DIR):
        os.makedirs(p, exist_ok=True)


def load_settings():
    ensure_dirs()
    data = dict(DEFAULT_SETTINGS)
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            data.update(json.load(f) or {})
    except Exception:
        pass
    return data


def save_settings(patch):
    with _SETTINGS_LOCK:
        data = load_settings()
        data.update(patch or {})
        tmp = SETTINGS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, SETTINGS_FILE)
        return data
