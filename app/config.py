# -*- coding: utf-8 -*-
"""全局配置：端口、硬件参数、存储路径、可持久化设置。"""
import json
import os
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEB_DIR = os.path.join(ROOT, "web")
DATA_DIR = os.path.join(ROOT, "data")
SESSIONS_DIR = os.path.join(DATA_DIR, "sessions")
EXPORT_DIR = os.path.join(DATA_DIR, "exports")
TASKS_FILE = os.path.join(DATA_DIR, "tasks.json")
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
CAMERA_CALIB_FILE = os.path.join(DATA_DIR, "camera_calibration.json")
LOG_DIR = os.path.join(DATA_DIR, "logs")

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
CAM_PREVIEW_WIDTH = 480        # 预览/落盘统一 480 宽
CAM_PREVIEW_QUALITY = 72
CAM_PREVIEW_INTERVAL = 0.10    # 空闲预览每路 10fps
CAM_REC_QUALITY = 72           # 录制质量（480 宽）
MOCAP_FPS = 120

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
}

_SETTINGS_LOCK = threading.Lock()


def ensure_dirs():
    for p in (DATA_DIR, SESSIONS_DIR, EXPORT_DIR, LOG_DIR):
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
