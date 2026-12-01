# -*- coding: utf-8 -*-
"""通用工具：日志、原子写 JSON、时间格式化、SDK 路径查找。"""
import json
import os
import time

from . import config

_LOG_FILE = None


def init_log():
    global _LOG_FILE
    config.ensure_dirs()
    _LOG_FILE = os.path.join(config.LOG_DIR, "service-%s.log" % time.strftime("%Y%m%d"))
    log("=" * 60)
    log("Ego 手部操作数据采集系统 启动")


def log(*args):
    line = "[%s] %s" % (time.strftime("%H:%M:%S"), " ".join(str(a) for a in args))
    try:
        print(line, flush=True)
    except Exception:
        pass  # 控制台编码（GBK）无法表示某些字符时，不能影响业务线程
    if _LOG_FILE:
        try:
            with open(_LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())


def read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def write_jsonl_line(fh, obj):
    fh.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")


def find_sdk_dir(candidates, probe_file):
    env = os.environ.get("LUMO_SDK_DIR")
    cands = ([env] if env else []) + candidates
    for p in cands:
        if p and os.path.isfile(os.path.join(p, probe_file)):
            return p
    return None


def find_orbbec_bin():
    env = os.environ.get("ORBBEC_BIN")
    for p in ([env] if env else []) + config.ORBBEC_BIN_CANDIDATES:
        if p and os.path.isfile(os.path.join(p, "OrbbecSDK.dll")):
            return p
    for drive in ("D:\\", "C:\\", "E:\\"):
        if not os.path.isdir(drive):
            continue
        for dirpath, dirnames, filenames in os.walk(drive):
            if dirpath.count(os.sep) - drive.count(os.sep) > 3:
                dirnames[:] = []
                continue
            if "OrbbecSDK.dll" in filenames:
                return dirpath
    return None
