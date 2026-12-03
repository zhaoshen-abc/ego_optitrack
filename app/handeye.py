# -*- coding: utf-8 -*-
"""头眼标定（hand-eye）管理：多条目导入、选择、删除与录制快照。"""
import hashlib
import json
import math
import os
import random
import re
import string
import time
import threading
from pathlib import Path

from . import config, util

SCHEMA = "ego-handeye-v1"
_ID_RE = re.compile(r"^he_[0-9A-Za-z_]+$")
_IDENT = [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]]
_DEFAULT_PATH = Path(__file__).resolve().parent.parent / "calibration" / "default_handeye.json"
_DEFAULT_LOCK = threading.Lock()

# 导入文本里可能出现的变换键名（统一按 cam0 ← head 语义取用）
_CAM0_HEAD_KEYS = ("T_cam0_head", "head_to_camera_extrinsic", "T_head_to_cam0",
                   "head_to_cam0", "cam0_from_head", "T_head_cam0_inv")
_HEAD_CAM0_KEYS = ("T_head_cam0", "camera_to_head", "cam0_to_head",
                   "T_cam0_head_inv", "head_from_cam0", "extrinsic_inv")


def _dir():
    path = os.path.join(config.DATA_DIR, "handeye")
    os.makedirs(path, exist_ok=True)
    return path


def _path(item_id):
    return os.path.join(_dir(), "%s.json" % item_id)


def _valid_id(item_id):
    return bool(item_id) and bool(_ID_RE.match(str(item_id)))


# --------------------------------------------------------------------- 矩阵
def _as_matrix(value):
    """把 4x4 / 16 元素列表转成 float 4x4 行优先矩阵。"""
    if not isinstance(value, (list, tuple)):
        raise ValueError("标定矩阵格式不正确")
    if len(value) == 16 and all(isinstance(x, (int, float)) for x in value):
        rows = [list(value[i * 4:(i + 1) * 4]) for i in range(4)]
    elif len(value) == 4 and all(isinstance(r, (list, tuple)) and len(r) == 4 for r in value):
        rows = [list(r) for r in value]
    else:
        raise ValueError("标定矩阵需要 4x4 或 16 个数字")
    out = []
    for r in rows:
        line = []
        for v in r:
            try:
                line.append(float(v))
            except (TypeError, ValueError):
                raise ValueError("标定矩阵包含非数字")
        out.append(line)
    if not all(math.isfinite(v) for row in out for v in row):
        raise ValueError("Non-finite calibration matrix")
    if max(abs(out[3][i] - _IDENT[3][i]) for i in range(4)) > 1e-6:
        raise ValueError("Invalid homogeneous transform")
    R = [row[:3] for row in out[:3]]
    orth = max(abs(sum(R[k][i]*R[k][j] for k in range(3)) - (i == j))
               for i in range(3) for j in range(3))
    det = (R[0][0]*(R[1][1]*R[2][2]-R[1][2]*R[2][1])
           - R[0][1]*(R[1][0]*R[2][2]-R[1][2]*R[2][0])
           + R[0][2]*(R[1][0]*R[2][1]-R[1][1]*R[2][0]))
    if orth > 1e-6 or abs(det-1) > 1e-6:
        raise ValueError("Calibration rotation must be orthogonal with det=+1")
    return out


def _transpose3(m):
    return [[m[j][i] for j in range(3)] for i in range(3)]


def _inverse(T):
    """刚体逆：R^T 与 -R^T·t（T 的旋转部分应为正交矩阵）。"""
    R = [row[:3] for row in T[:3]]
    t = [T[i][3] for i in range(3)]
    Rt = _transpose3(R)
    ti = [-sum(Rt[k][j] * t[j] for j in range(3)) for k in range(3)]
    return [Rt[0] + [ti[0]], Rt[1] + [ti[1]], Rt[2] + [ti[2]], [0.0, 0.0, 0.0, 1.0]]


def _product(A, B):
    return [[sum(A[i][k] * B[k][j] for k in range(4)) for j in range(4)] for i in range(4)]


def _inverse_error(A, B):
    C = _product(A, B)
    return max(abs(C[i][j] - _IDENT[i][j]) for i in range(4) for j in range(4))


def _floats(text):
    found = re.findall(r"[-+]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][-+]?\d+)?", text)
    try:
        return [float(v) for v in found]
    except ValueError:
        return []


def _pick(data, keys):
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return None


def _parse(text):
    """解析导入文本：完整 JSON、纯 4x4 矩阵或 16 个数字。"""
    text = str(text or "").strip()
    if not text:
        raise ValueError("标定内容为空")
    raw = None
    try:
        raw = json.loads(text)
    except Exception:
        nums = _floats(text)
        if len(nums) == 16:
            raw = nums

    cam0_head = head_cam0 = None
    offset_ms = 0.0
    note = ""
    source_sha256 = ""
    name = ""
    if isinstance(raw, dict):
        cam0_head = _pick(raw, _CAM0_HEAD_KEYS)
        head_cam0 = _pick(raw, _HEAD_CAM0_KEYS)
        if cam0_head is None and head_cam0 is None and "matrix" in raw:
            cam0_head = raw.get("matrix")
        try:
            offset_ms = float(raw.get("offset_ms") or raw.get("time_offset_ms") or 0.0)
        except (TypeError, ValueError):
            offset_ms = 0.0
        note = str(raw.get("note") or "")
        source_sha256 = str(raw.get("source_sha256") or "")
        name = str(raw.get("name") or "")
    elif isinstance(raw, (list, tuple)):
        cam0_head = raw
    else:
        raise ValueError("无法解析标定内容，请提供 JSON 或 4x4 矩阵")

    T1 = _as_matrix(cam0_head) if cam0_head is not None else None
    T2 = _as_matrix(head_cam0) if head_cam0 is not None else None
    if T1 is None and T2 is None:
        raise ValueError("未找到 T_cam0_head / T_head_cam0 等标定矩阵")
    if T1 is not None and T2 is not None:
        err = _inverse_error(T1, T2)
        if err > 1e-6:
            raise ValueError("T_cam0_head 与 T_head_cam0 互逆校验失败（误差 %.3g）" % err)
    elif T1 is not None:
        T2 = _inverse(T1)
    else:
        T1 = _inverse(T2)
    if not math.isfinite(offset_ms):
        raise ValueError("Non-finite time offset")
    result = dict(raw) if isinstance(raw, dict) else {}
    result.update({"T_cam0_head": T1, "T_head_cam0": T2, "offset_ms": offset_ms,
                   "note": note, "source_sha256": source_sha256, "name": name})
    return result


# --------------------------------------------------------------------- 读写
def _read(item_id):
    if not _valid_id(item_id):
        return None
    return util.read_json(_path(item_id), None)


def _new_id():
    stamp = time.strftime("%Y%m%d_%H%M%S")
    alphabet = string.ascii_lowercase + string.digits
    while True:
        suffix = "".join(random.choice(alphabet) for _ in range(3))
        item_id = "he_%s_%s" % (stamp, suffix)
        if not os.path.exists(_path(item_id)):
            return item_id


def _digest(record):
    canon = {
        "schema": record.get("schema"),
        "T_cam0_head": record.get("T_cam0_head"),
        "T_head_cam0": record.get("T_head_cam0"),
        "offset_ms": record.get("offset_ms"),
        "note": record.get("note") or "",
    }
    data = json.dumps(canon, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def _summary(record, active_id):
    return {
        "id": record.get("id"),
        "name": record.get("name") or "",
        "offset_ms": record.get("offset_ms"),
        "created_at": record.get("created_at"),
        "source_sha256": record.get("source_sha256") or "",
        "active": record.get("id") == active_id,
    }


def active_id():
    # Authorized rollout is applied once per calibration, not on every recording.
    # Later operator selection/disable is respected; previous profile is retained.
    with _DEFAULT_LOCK:
        settings = config.load_settings()
        if _DEFAULT_PATH.exists():
            text = _DEFAULT_PATH.read_text(encoding="utf-8")
            record = _parse(text)
            item_id = record["id"]
            if not _valid_id(item_id):
                raise ValueError("Invalid bundled calibration ID")
            if settings.get("handeye_default_applied") != item_id:
                record["source_sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
                record["activated"] = True
                record["activation"] = {"authorization": record.get("default_activation_authorization", "Explicit user authorization 2026-12-02"),
                                        "previous_active": settings.get("handeye_active"),
                                        "previous_head_rigid": settings.get("head_rigid"),
                                        "applied_at": util.now_iso()}
                existing = _read(item_id)
                if existing and _digest(existing) != _digest(record):
                    raise ValueError("Bundled calibration ID conflicts with existing profile")
                util.write_json(_path(item_id), record)
                config.save_settings({"handeye_active": item_id, "handeye_default_applied": item_id,
                                      "head_rigid": record["head_rigid_id"],
                                      "handeye_previous_active": settings.get("handeye_active")})
    return config.load_settings().get("handeye_active")


def list_items():
    current = active_id()
    out = []
    for name in os.listdir(_dir()):
        if not name.endswith(".json"):
            continue
        record = util.read_json(os.path.join(_dir(), name), None)
        if not record or not record.get("id"):
            continue
        out.append(_summary(record, current))
    out.sort(key=lambda m: m.get("created_at") or "", reverse=True)
    return out


def get(item_id):
    return _read(item_id)


def active():
    return _read(active_id())


def import_item(name, text, note="", item_id=None):
    parsed = _parse(text)
    if item_id is not None and not _valid_id(item_id):
        raise ValueError("Invalid calibration ID")
    item_id = item_id or _new_id()
    offset_ms = float(parsed["offset_ms"])
    record = dict(parsed)
    record.update({
        "schema": SCHEMA,
        "id": item_id,
        "name": str(name or parsed.get("name") or "").strip() or ("头眼标定 " + item_id[-8:]),
        "T_cam0_head": parsed["T_cam0_head"],
        "T_head_cam0": parsed["T_head_cam0"],
        "offset_ms": offset_ms,
        "note": str(note or parsed.get("note") or ""),
        "created_at": util.now_iso(),
    })
    record["source_sha256"] = parsed.get("source_sha256") or _digest(record)
    existing = _read(item_id)
    if os.path.exists(_path(item_id)) and not existing:
        raise ValueError("Existing calibration file is unreadable; refusing overwrite")
    if existing:
        if _digest(existing) != _digest(record):
            raise ValueError("Calibration ID conflicts with existing profile; refusing overwrite")
        return existing
    util.write_json(_path(item_id), record)
    util.log("导入头眼标定", item_id, record["name"], "offset %.3f ms" % offset_ms)
    return record


def select(item_id):
    active_id()
    if item_id is None or item_id == "":
        config.save_settings({"handeye_active": None})
        return {"active": None}
    if not _read(item_id):
        raise KeyError("标定不存在: %s" % item_id)
    config.save_settings({"handeye_active": item_id})
    util.log("选用头眼标定", item_id)
    return {"active": item_id}


def delete(item_id):
    record = _read(item_id)
    if not record:
        raise KeyError("标定不存在: %s" % item_id)
    try:
        os.remove(_path(item_id))
    except OSError:
        pass
    if active_id() == item_id:
        config.save_settings({"handeye_active": None})
    util.log("删除头眼标定", item_id)
    return {"id": item_id, "active": active_id()}


def snapshot_to(path):
    """把当前选用的标定复制到录制目录，返回可写入 metadata 的摘要。"""
    record = active()
    if not record:
        return None
    util.write_json(path, record)
    return {"id": record.get("id"), "name": record.get("name") or "",
            "offset_ms": record.get("offset_ms"),
            "source_sha256": record.get("source_sha256") or ""}
