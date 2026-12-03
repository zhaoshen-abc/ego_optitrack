# -*- coding: utf-8 -*-
"""运行期共享状态：设备连接状态、帧率、刚体清单、录制状态。"""
import threading
import time

from . import util

STATE_LOCK = threading.RLock()
STATE = {
    "mocap_ok": False,
    "camera_ok": False,
    "mocap_message": "动捕未连接",
    "camera_message": "头环未连接",
    "mocap_hz": 0.0,
    "camera_fps": [0.0, 0.0, 0.0, 0.0],
    "rigids": [],          # [{id, name}]
    "meta": {},
    "latest_mocap": None,  # 最近一帧动捕（含刚体位姿，供实时告警使用）
    "last_mocap_at": 0.0,
    "last_camera_at": [0.0, 0.0, 0.0, 0.0],
}


def update(**kw):
    with STATE_LOCK:
        STATE.update(kw)


def get_state():
    with STATE_LOCK:
        return dict(STATE, camera_fps=list(STATE["camera_fps"]),
                    last_camera_at=list(STATE["last_camera_at"]))


def status_message():
    with STATE_LOCK:
        m = "动捕 %.0f Hz · %s" % (STATE["mocap_hz"], STATE["mocap_message"]) if STATE["mocap_ok"] \
            else "动捕未连接"
        c = STATE["camera_message"]
    return "%s · %s" % (m, c)


def snapshot():
    with STATE_LOCK:
        return {
            "type": "status",
            "ready": bool(STATE["mocap_ok"]),
            "camera_ok": bool(STATE["camera_ok"]),
            "mocap_hz": round(float(STATE["mocap_hz"]), 1),
            "camera_fps": [round(float(x), 1) for x in STATE["camera_fps"]],
            "rigids": list(STATE["rigids"]),
            "meta": dict(STATE["meta"]),
            "time_sync": dict(STATE.get("time_sync") or {}),
            "message": status_message(),
        }


def device_health():
    """采集前自检 + 录制中告警的原始指标。"""
    now = time.time()
    with STATE_LOCK:
        mocap_age = now - STATE["last_mocap_at"] if STATE["last_mocap_at"] else 999
        cam_ages = [(now - t) if t else 999 for t in STATE["last_camera_at"]]
        return {
            "mocap_ok": STATE["mocap_ok"],
            "camera_ok": STATE["camera_ok"],
            "mocap_hz": round(float(STATE["mocap_hz"]), 1),
            "camera_fps": [round(float(x), 1) for x in STATE["camera_fps"]],
            "mocap_age": round(mocap_age, 2),
            "camera_age": [round(x, 2) for x in cam_ages],
        }
