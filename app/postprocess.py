"""Persistent, serial background jobs for finalized episodes."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import os
from pathlib import Path
import threading
import time
import uuid

from . import config, util

_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ego-postprocess")
_LOCK = threading.RLock()
_FUTURES = {}


@contextmanager
def session_guard():
    """Serialize deletion and job creation; capture writes do not take this lock."""
    with _LOCK:
        yield


def status(root):
    return util.read_json(os.path.join(str(root), "processing.json"), {}) or {}


def busy(root):
    with _LOCK:
        future = _FUTURES.get(str(Path(root).resolve()))
        return future is not None and not future.done()


def enqueue(root, patch=None):
    root = str(Path(root).resolve())
    with _LOCK:
        meta = util.read_json(os.path.join(root, "metadata.json"), {})
        if meta.get("data_status") != "recorded":
            raise ValueError("Only finalized recorded episodes can be queued")
        if busy(root):
            return status(root)
        previous = status(root)
        request = {"state": "queued", "job_id": uuid.uuid4().hex,
                   "queued_at": util.now_iso(), "config": patch,
                   "previous_output": previous.get("output")}
        util.write_json(os.path.join(root, "processing.json"), request)
        future = _POOL.submit(_run, root, request)
        _FUTURES[root] = future

        def discard(done):
            with _LOCK:
                if _FUTURES.get(root) is done:
                    _FUTURES.pop(root, None)

        future.add_done_callback(discard)
        return dict(request)


def _run(root, request):
    from . import analysis, episodes
    started = time.monotonic()
    job = dict(request, state="running", stage="quality", started_at=util.now_iso())
    path = os.path.join(root, "processing.json")
    util.write_json(path, job)
    quality_written = False
    try:
        # ---- 阶段 1：质检（独立于 delivery，无论后处理成败都落盘 ----
        meta = util.read_json(os.path.join(root, "metadata.json"), {})
        quality = analysis.analyze_session(root, meta)
        with episodes.META_LOCK:
            current = util.read_json(os.path.join(root, "metadata.json"), {})
            current["quality_status"] = quality
            util.write_json(os.path.join(root, "metadata.json"), current)
        quality_written = True

        # ---- 阶段 2：交付后处理（失败不影响 quality 结果）----
        from .delivery import configuration, convert_session
        cfg = configuration(request.get("config") if request.get("config") is not None else
                            util.read_json(os.path.join(root, "calibration", "delivery_config.json"), {}))
        if not cfg["enabled"]:
            job.update(state="completed", stage="quality_only",
                       warnings=["Delivery disabled by configuration"])
        else:
            job.update(stage="delivery")
            util.write_json(path, job)
            output = os.path.join(config.EXPORT_DIR, "deliveries",
                                  Path(root).name, request["job_id"])

            def progress(done, total):
                job.update(episodes_done=done, episodes_total=total)
                util.write_json(path, job)

            report = convert_session(root, output, cfg, progress)
            job.update(state="completed", stage="finished", output=output,
                       warnings=report["warnings"], episodes=len(report["episodes"]),
                       strict_compliant=report["strict_compliant"])
    except Exception as error:
        # quality 没写成 → 整体失败；quality 已写 → delivery 只影响自己
        if quality_written:
            job.update(state="completed", stage="quality_only",
                       delivery_error=str(error),
                       warnings=["交付后处理失败：" + str(error)])
            util.log("Episode 交付后处理失败（质检已完成）", Path(root).name, repr(error))
        else:
            job.update(state="failed", error=str(error))
            util.log("Episode 后处理失败", Path(root).name, repr(error))
    finally:
        job.update(finished_at=util.now_iso(),
                   elapsed_seconds=round(time.monotonic() - started, 3))
        util.write_json(path, job)
        util.log("Episode 后处理", Path(root).name, job["state"])


def recover():
    """Retry jobs persisted as queued/running after an interrupted server."""
    count = 0
    if not os.path.isdir(config.EPISODES_DIR):
        return count
    for job in os.listdir(config.EPISODES_DIR):
        job_dir = os.path.join(config.EPISODES_DIR, job)
        if not os.path.isdir(job_dir):
            continue
        for eid in os.listdir(job_dir):
            root = os.path.join(job_dir, eid)
            if not os.path.isdir(root):
                continue
            saved = status(root)
            meta = util.read_json(os.path.join(root, "metadata.json"), {})
            if saved.get("state") in ("queued", "running") and meta.get("data_status") == "recorded":
                enqueue(root, saved.get("config"))
                count += 1
    return count


def wait(root, timeout=None):
    """For CLI/tests; HTTP callers should poll processing.json instead."""
    with _LOCK:
        future = _FUTURES.get(str(Path(root).resolve()))
    if future:
        future.result(timeout=timeout)
    return status(root)
