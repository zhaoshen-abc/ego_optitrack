"""Independent, persistent upload queue for immutable delivery directories."""
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import threading
import time

from . import config, util
from .layout import control_path, state_root, compact

_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ego-tos-upload")
_LOCK = threading.RLock()
_FUTURES = {}
_CANCEL_EVENTS = {}
_ACTIVE = set()
_PAUSED = True
_STATE = "tos_upload.json"
_CHECKPOINTS = ".tos_checkpoints"


class _UploadPaused(Exception):
    pass


def control_status():
    with _LOCK:
        return {"paused": _PAUSED, "active": len(_ACTIVE)}


def set_paused(paused):
    global _PAUSED
    with _LOCK:
        _PAUSED = bool(paused)
        return control_status()


def _check_pause():
    with _LOCK:
        if _PAUSED:
            raise _UploadPaused()


def busy(output):
    with _LOCK:
        future = _FUTURES.get(str(Path(output).resolve()))
        return future is not None and not future.done()


@contextmanager
def deletion_guard(output, action="删除"):
    """Cancel pending work and exclude upload startup until deletion finishes."""
    output = str(Path(output).resolve())
    with _LOCK:
        if output in _ACTIVE:
            raise RuntimeError("该 Episode 正在上传，暂不可" + action)
        event = _CANCEL_EVENTS.get(output)
        if event is not None:
            event.set()
        future = _FUTURES.get(output)
        if future is not None and future.cancel():
            _FUTURES.pop(output, None)
            _CANCEL_EVENTS.pop(output, None)
        yield


def status(output):
    return util.read_json(str(control_path(output, _STATE)), {}) or {}


def payload_files(directory):
    directory = Path(directory)
    if compact(directory):
        files = list(directory.glob("episode_*.hdf5"))
        if len(files) != 1:
            raise ValueError("Expected exactly one delivery HDF5")
        files += [directory/name for name in ("images_manifest.json", "source_manifest.json", "validation_report.json")]
        if (directory/"triangle_iron_pose.json").is_file():
            files.append(directory/"triangle_iron_pose.json")
        files += list((directory/"rgb").glob("CAMERA_*.avi"))
        files += list((directory/"imu").glob("IMU_*.csv"))
        if not all(file.is_file() for file in files) or not list((directory/"imu").glob("IMU_*.csv")):
            raise ValueError("Incomplete delivery payload")
        if set(files) != {p for p in directory.rglob("*") if p.is_file()}:
            raise ValueError("Unexpected file in final delivery directory")
        if any(file.is_symlink() or directory.resolve() not in file.resolve().parents for file in files):
            raise ValueError("Unsafe delivery file")
        from .validation import validate_episode
        if validate_episode(directory)["errors"]:
            raise ValueError("Delivery validation failed; refusing upload")
        return sorted(files)
    return sorted(p for p in directory.rglob("*") if p.is_file() and not p.is_symlink()
                  and p.relative_to(directory).parts[0] != _CHECKPOINTS
                  and not p.name.endswith(".tmp")
                  and p.relative_to(directory).as_posix() not in (_STATE, "processing.json", "recording_identity.json"))


def digest(file, respect_pause=True):
    from .workload import wait_for_capture_idle
    result = hashlib.sha256()
    with open(file, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024*1024), b""):
            wait_for_capture_idle()
            if respect_pause:
                _check_pause()
            result.update(chunk)
    return result.hexdigest()


def _promote_pending(output, saved):
    """Re-submit only waiting workers; the active transfer is never interrupted."""
    pending = []
    for path, future in list(_FUTURES.items()):
        if path in _ACTIVE or future.done():
            continue
        event = _CANCEL_EVENTS.get(path)
        if event is not None:
            event.set()
        future.cancel()
        if path != output and Path(path).is_dir():
            pending.append((path, status(path)))
    pending.sort(key=lambda item: item[1].get("priority", 0), reverse=True)
    for path, job in [(output, saved)] + pending:
        cancelled = threading.Event()
        _CANCEL_EVENTS[path] = cancelled
        _FUTURES[path] = _POOL.submit(_run, path, job, cancelled)


def enqueue(output, priority=False):
    if not config.TOS_ENABLED:
        return {"state": "disabled"}
    output = str(Path(output).resolve())
    if not compact(output) and not (Path(output) / "processing_report.json").is_file():
        raise ValueError("Only fully published delivery directories can be uploaded")
    with _LOCK:
        future = _FUTURES.get(output)
        if output in _ACTIVE or (future is not None and not future.done() and not priority):
            return status(output)
        saved = status(output)
        if priority and saved.get("state") == "completed":
            return saved
        if not saved:
            directory = Path(output)
            identity = util.read_json(str(control_path(directory, "metadata.json")), {}) or {}
            saved = {"bucket": config.TOS_BUCKET, "region": config.TOS_REGION,
                     "session_uuid": identity.get("session_uuid"),
                     "endpoint": config.TOS_ENDPOINT,
                     "prefix": "/".join(filter(None, (config.TOS_PREFIX,
                                                      directory.parent.name, directory.name))),
                     "uploaded": [], "queued_at": util.now_iso()}
        saved.update(state="queued", error=None, current_file=None)
        if priority:
            saved["priority"] = time.time_ns()
        util.write_json(str(control_path(output, _STATE)), saved)
        if priority:
            _promote_pending(output, saved)
        else:
            cancelled = threading.Event()
            _CANCEL_EVENTS[output] = cancelled
            _FUTURES[output] = _POOL.submit(_run, output, saved, cancelled)
        return dict(saved)


def _run(output, saved, cancelled=None):
    cancelled = cancelled or threading.Event()
    from .recorder import RECORDER
    # A worker waiting for capture to finish has not started touching the payload.
    while True:
        with _LOCK:
            if cancelled.is_set() or not Path(output).is_dir():
                if _CANCEL_EVENTS.get(output) is cancelled:
                    _FUTURES.pop(output, None)
                    _CANCEL_EVENTS.pop(output, None)
                return
            if not _PAUSED and not RECORDER.recording:
                _ACTIVE.add(output)
                break
        cancelled.wait(0.1)
    directory = Path(output)
    path = str(control_path(directory, _STATE))
    job = dict(saved, state="running", started_at=util.now_iso())
    client = None
    try:
        util.write_json(path, job)
        # Hash scans belong to the worker, never the queue lock or HTTP caller.
        files = payload_files(directory)
        _check_pause()
        hashes = {p.relative_to(directory).as_posix(): digest(p) for p in files}
        uploaded = {name for name, value in hashes.items() if job.get("uploaded_hashes", {}).get(name) == value}
        job.update(files_total=len(files), files_done=len(uploaded),
                   uri="tos://" + job["bucket"] + "/" + job["prefix"] + "/")
        if len(uploaded) == len(files):
            job.update(state="completed", current_file=None, finished_at=util.now_iso())
            return
        import tos
        _check_pause()
        if not config.TOS_ACCESS_KEY or not config.TOS_SECRET_KEY:
            raise ValueError("TOS credentials are missing")
        client = tos.TosClientV2(config.TOS_ACCESS_KEY, config.TOS_SECRET_KEY,
                                 endpoint=job["endpoint"], region=job["region"],
                                 connection_time=10, socket_timeout=60, max_retry_count=3)
        if job.get("session_uuid"):
            identity = {"session_uuid": job["session_uuid"]}
            is_compact = compact(directory)
            key = job["prefix"] + ("/source_manifest.json" if is_compact else "/recording_identity.json")
            content = (directory/"source_manifest.json").read_bytes() if is_compact else json.dumps(identity).encode("utf-8")
            try:
                client.put_object(job["bucket"], key, content=content,
                                  forbid_overwrite=True)
            except Exception as error:
                if getattr(error, "status_code", None) != 409:
                    raise
                remote = json.loads(client.get_object(job["bucket"], key).read())
                if is_compact:
                    remote = {"session_uuid": remote.get("recording_metadata", {}).get("session_uuid")}
                if remote != identity:
                    raise ValueError("Cloud episode belongs to a different recording; refusing overwrite")
        util.write_json(path, job)
        checkpoints = (state_root(directory) if compact(directory) else directory) / _CHECKPOINTS
        checkpoints.mkdir(exist_ok=True)
        for file in files:
            from .workload import wait_for_capture_idle
            wait_for_capture_idle()
            _check_pause()
            relative = file.relative_to(directory).as_posix()
            if relative in uploaded:
                continue
            key = job["prefix"] + "/" + relative
            job.update(current_file=relative)
            util.write_json(path, job)
            for attempt in range(3):
                _check_pause()
                try:
                    client.upload_file(bucket=job["bucket"], key=key, file_path=str(file),
                                       task_num=2, enable_checkpoint=True,
                                       checkpoint_file=str(checkpoints / hashlib.sha256(
                                           (key+hashes[relative]).encode("utf-8")).hexdigest()))
                    break
                except Exception:
                    if attempt == 2:
                        raise
                    time.sleep(2 ** attempt)
            uploaded.add(relative)
            # Persist completed transfers even when a pause was requested mid-file.
            if digest(file, respect_pause=False) != hashes[relative]:
                raise ValueError("Delivery file changed during upload; retry required")
            job.setdefault("uploaded_hashes", {})[relative] = hashes[relative]
            job.update(uploaded=sorted(uploaded), files_done=len(uploaded))
            util.write_json(path, job)
        job.update(state="completed", current_file=None, finished_at=util.now_iso())
    except _UploadPaused:
        job.update(state="paused", current_file=None, error=None)
    except Exception as error:
        message = str(error)
        for secret in (config.TOS_ACCESS_KEY, config.TOS_SECRET_KEY):
            if secret:
                message = message.replace(secret, "[REDACTED]")
        job.update(state="failed", error=message, finished_at=util.now_iso())
        util.log("TOS upload failed", directory.name, message)
    finally:
        util.write_json(path, job)
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
        with _LOCK:
            if _CANCEL_EVENTS.get(output) is cancelled:
                _FUTURES.pop(output, None)
                _CANCEL_EVENTS.pop(output, None)
            _ACTIVE.discard(output)


def recover(queued_only=False):
    """Resume interrupted/failed uploads, including a crash before enqueue."""
    if not config.TOS_ENABLED or control_status()["paused"]:
        return 0
    count = 0
    outputs = sorted(Path(config.EPISODES_DIR).glob("*/*"),
                     key=lambda output: status(output).get("priority", 0), reverse=True)
    for output in outputs:
        if not output.is_dir() or ".staging-" in output.name:
            continue
        saved = status(output)
        if saved.get("state") == "needs_upload" or (queued_only and not saved):
            continue
        processing = util.read_json(str(control_path(output, "processing.json")), {}) or {}
        if processing.get("state") in ("queued", "running"):
            continue
        # Only complete exports can be uploaded; partial conversions are ignored.
        if compact(output) or saved or (output / "processing_report.json").is_file():
            if saved.get("state") != "completed":
                enqueue(output)
                count += 1
    return count


def wait(output, timeout=None):
    with _LOCK:
        future = _FUTURES.get(str(Path(output).resolve()))
    if future:
        try:
            future.result(timeout=timeout)
        except CancelledError:
            pass
    return status(output)
