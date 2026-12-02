"""Persistent, serial background jobs for finalized episodes."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import os
from pathlib import Path
import threading
import time
import uuid
import shutil
from .layout import control_path, compact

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
    result = util.read_json(str(control_path(root, "processing.json")), {}) or {}
    if result.get("output"):
        from . import tos_upload
        result["upload"] = tos_upload.status(result["output"])
    return result


def busy(root):
    with _LOCK:
        future = _FUTURES.get(str(Path(root).resolve()))
        return future is not None and not future.done()


def cancel_pending(root):
    """Called under session_guard before deleting a queued conversion."""
    root = str(Path(root).resolve())
    with _LOCK:
        future = _FUTURES.get(root)
        if future is not None and not future.done() and not future.cancel():
            raise RuntimeError("该 Episode 正在后台处理，暂不可删除")


def enqueue(root, patch=None):
    root = str(Path(root).resolve())
    with _LOCK:
        if compact(root):
            if patch:
                raise ValueError("Raw capture has been compacted; cannot rerun raw conversion")
            from . import tos_upload
            tos_upload.enqueue(root)
            return status(root)
        meta = util.read_json(os.path.join(root, "metadata.json"), {})
        if meta.get("data_status") != "recorded":
            raise ValueError("Only finalized recorded episodes can be queued")
        if busy(root):
            return status(root)
        previous = status(root)
        # 每个 episode 对应一个稳定的、唯一的 session_uuid；
        # 已有就复用（同一次录制重复后处理不会改变交付路径），没有（老数据）就兜底生成。
        session_uuid = meta.get("session_uuid") or uuid.uuid4().hex
        if not meta.get("session_uuid"):
            meta["session_uuid"] = session_uuid
            util.write_json(os.path.join(root, "metadata.json"), meta)
        task_slug = meta.get("job_name") or Path(root).parent.name or "untitled"
        request = {"state": "queued",
                   "job_id": uuid.uuid4().hex,
                   "task_slug": task_slug,
                   "session_uuid": session_uuid,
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
    job = dict(request, state="running", stage="delivery", started_at=util.now_iso())
    path = os.path.join(root, "processing.json")
    util.write_json(path, job)
    meta = util.read_json(os.path.join(root, "metadata.json"), {})
    # 兜底：如果 quality 还没写（异常退出后 recover 到 queued 状态），在这里补齐
    if not meta.get("quality_status") or meta.get("quality_status") == "checking":
        job.update(stage="quality")
        util.write_json(path, job)
        try:
            quality = analysis.analyze_session(root, meta)
            with episodes.META_LOCK:
                current = util.read_json(os.path.join(root, "metadata.json"), {})
                current["quality_status"] = quality
                util.write_json(os.path.join(root, "metadata.json"), current)
        except Exception:
            pass
    try:
        # ---- 交付后处理（失败不影响已写入的 quality_status）----
        from .delivery import configuration, convert_session
        job.update(stage="delivery")
        util.write_json(path, job)
        cfg = configuration(request.get("config") if request.get("config") is not None else
                            util.read_json(os.path.join(root, "calibration", "delivery_config.json"), {}))
        if not cfg["enabled"]:
            job.update(state="completed", stage="quality_only",
                       warnings=["Delivery disabled by configuration"])
        else:
            from .workload import wait_for_capture_idle
            wait_for_capture_idle()
            output = root
            cfg.update(unified_directory=True, compact_directory=True, preserve_recording=True, video_format="avi")
            from . import tos_upload
            if tos_upload.busy(output):
                raise RuntimeError("Upload is active; retry processing after it finishes")
            # Reprocessing invalidates per-file upload checkpoints, not recording identity.
            upload_state = Path(output)/"tos_upload.json"
            if upload_state.exists():
                upload_state.unlink()
            report_file = Path(output)/"processing_report.json"
            if report_file.exists():
                report_file.unlink()

            def progress(done, total):
                job.update(episodes_done=done, episodes_total=total)
                util.write_json(path, job)

            report = convert_session(root, output, cfg, progress)
            path = str(control_path(root, "processing.json"))
            job.update(state="completed", stage="finished", output=output,
                       warnings=report["warnings"], episodes=len(report["episodes"]),
                       strict_compliant=report["strict_compliant"])
            # Persist completion before dispatch; uploads never occupy this worker.
            util.write_json(path, job)
            try:
                from . import tos_upload
                tos_upload.enqueue(output)
            except Exception:
                util.log("TOS upload enqueue failed", Path(root).name)
    except Exception as error:
        job.update(state="completed", stage="quality_only",
                   delivery_error=str(error),
                   warnings=["交付后处理失败：" + str(error)])
        util.log("Episode 交付后处理失败（质检已完成）", Path(root).name, repr(error))
    finally:
        path = str(control_path(root, "processing.json"))
        job.update(finished_at=util.now_iso(),
                   elapsed_seconds=round(time.monotonic() - started, 3))
        util.write_json(path, job)
        util.log("Episode 后处理", Path(root).name, job["state"])


def recover():
    """Retry jobs persisted as queued/running after an interrupted server."""
    count = 0
    for backup in Path(config.EPISODES_DIR).glob("*/*.raw-backup"):
        target = backup.with_name(backup.name[:-len(".raw-backup")])
        if not target.exists():
            os.replace(backup, target)
        elif compact(target):
            shutil.rmtree(backup)
    from . import tos_upload
    tos_upload.recover()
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
            meta = util.read_json(str(control_path(root, "metadata.json")), {})
            if saved.get("state") in ("queued", "running") and meta.get("data_status") == "recorded":
                if compact(root):
                    saved.update(state="completed", stage="finished", output=root)
                    util.write_json(str(control_path(root, "processing.json")), saved)
                enqueue(root, None if compact(root) else saved.get("config"))
                count += 1
    return count


def wait(root, timeout=None):
    """For CLI/tests; HTTP callers should poll processing.json instead."""
    with _LOCK:
        future = _FUTURES.get(str(Path(root).resolve()))
    if future:
        future.result(timeout=timeout)
    return status(root)
