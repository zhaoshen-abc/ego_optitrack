# -*- coding: utf-8 -*-
"""采集任务：创建、审批、状态流转与进度统计。"""
import threading
import time
import math

from . import config, episodes, util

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
    for task in data["tasks"]:
        if "target_count" not in task:
            per_episode = float(task.get("duration_per_session") or 0)
            task["target_count"] = max(0, math.ceil(float(task.get("target_duration") or 0)/per_episode)) if per_episode > 0 else 0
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
        stats = episodes.task_stats()
        for t in tasks:
            s = stats.get(t["id"], {})
            t["progress"] = {
                "episodes": s.get("episodes", 0),
                "duration": round(s.get("duration", 0.0), 1),
                "target": int(t.get("target_count") or 0),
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
    target_count = _target_count(payload.get("target_count"))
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
            "target_count": target_count,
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


def _target_count(value):
    try:
        count = float(value)
    except (ValueError, TypeError):
        raise ValueError("目标数据量必须为正整数") from None
    if isinstance(value, bool) or not math.isfinite(count) or count < 1 or not count.is_integer():
        raise ValueError("目标数据量必须为正整数")
    return int(count)


def update_task(task_id, payload):
    """修改任务配置（不改动状态、创建人与创建时间）。"""
    editable = ("name", "description", "scene", "hand_requirement", "occlusion",
                "duration_per_session", "target_count", "notes")
    with LOCK:
        data = _load()
        for t in data["tasks"]:
            if t["id"] != task_id:
                continue
            if "name" in payload:
                name = (payload.get("name") or "").strip()
                if not name:
                    raise ValueError("任务名称不能为空")
                t["name"] = name
            for key in editable:
                if key == "name" or key not in payload:
                    continue
                if key == "target_count":
                    t[key] = _target_count(payload[key])
                    t.pop("target_duration", None)
                elif key == "duration_per_session":
                    t[key] = int(payload.get(key) or 0)
                else:
                    t[key] = (payload.get(key) or "").strip()
            t["updated_at"] = util.now_iso()
            _save(data)
            util.log("修改任务", task_id, t["name"])
            return t
    raise KeyError("任务不存在: %s" % task_id)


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
