# -*- coding: utf-8 -*-
"""采集任务：创建、审批、状态流转与进度统计。"""
import threading
import time

from . import config, sessions, util

LOCK = threading.RLock()

STATUS_LABELS = {
    "pending": "待审批",
    "approved": "已通过",
    "recording": "采集中",
    "paused": "已暂停",
    "completed": "已完成",
    "rejected": "已驳回",
}


def _load():
    data = util.read_json(config.TASKS_FILE, None)
    if not data:
        data = {"version": 1, "tasks": []}
    data.setdefault("tasks", [])
    return data


def _save(data):
    util.write_json(config.TASKS_FILE, data)


def _next_id(tasks):
    n = 1
    for t in tasks:
        try:
            n = max(n, int(str(t.get("id", "")).split("-")[-1]) + 1)
        except Exception:
            pass
    return "TASK-%04d" % n


def list_tasks(with_progress=True):
    with LOCK:
        tasks = list(_load()["tasks"])
    if with_progress:
        stats = sessions.task_stats()
        for t in tasks:
            s = stats.get(t["id"], {})
            t["progress"] = {
                "sessions": s.get("sessions", 0),
                "duration": round(s.get("duration", 0.0), 1),
                "target": float(t.get("target_duration") or 0),
            }
    return tasks


def get_task(task_id):
    with LOCK:
        for t in _load()["tasks"]:
            if t["id"] == task_id:
                return dict(t)
    return None


def create_task(payload):
    name = (payload.get("name") or "").strip()
    if not name:
        raise ValueError("任务名称不能为空")
    now = util.now_iso()
    with LOCK:
        data = _load()
        task = {
            "id": _next_id(data["tasks"]),
            "name": name,
            "description": (payload.get("description") or "").strip(),
            "scene": (payload.get("scene") or "").strip(),
            "hand_requirement": payload.get("hand_requirement") or "both",
            "occlusion": (payload.get("occlusion") or "").strip(),
            "duration_per_session": int(payload.get("duration_per_session") or 0),
            "target_duration": int(payload.get("target_duration") or 0),
            "notes": (payload.get("notes") or "").strip(),
            "status": "pending",
            "creator": (payload.get("creator") or "").strip(),
            "approver": "",
            "created_at": now,
            "updated_at": now,
        }
        data["tasks"].insert(0, task)
        _save(data)
    util.log("新建任务", task["id"], name)
    return task


def set_status(task_id, status, actor=""):
    if status not in STATUS_LABELS:
        raise ValueError("未知任务状态: %s" % status)
    with LOCK:
        data = _load()
        for t in data["tasks"]:
            if t["id"] != task_id:
                continue
            t["status"] = status
            t["updated_at"] = util.now_iso()
            if status in ("approved", "rejected"):
                t["approver"] = actor or t.get("approver") or ""
            _save(data)
            util.log("任务状态", task_id, STATUS_LABELS[status])
            return t
    raise KeyError("任务不存在: %s" % task_id)


def approved_tasks():
    return [t for t in list_tasks() if t.get("status") in ("approved", "paused", "recording")]
