"""Independent, persistent upload queue for immutable delivery directories."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
import threading
import time

from . import config, util

_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ego-tos-upload")
_LOCK = threading.RLock()
_FUTURES = {}
_STATE = "tos_upload.json"
_CHECKPOINTS = ".tos_checkpoints"


def status(output):
    return util.read_json(str(Path(output) / _STATE), {}) or {}


def enqueue(output):
    if not config.TOS_ENABLED:
        return {"state": "disabled"}
    output = str(Path(output).resolve())
    if not (Path(output) / "processing_report.json").is_file():
        raise ValueError("Only fully published delivery directories can be uploaded")
    with _LOCK:
        future = _FUTURES.get(output)
        if future is not None and not future.done():
            return status(output)
        saved = status(output)
        if saved.get("state") == "completed":
            return saved
        if not saved:
            directory = Path(output)
            saved = {"bucket": config.TOS_BUCKET, "region": config.TOS_REGION,
                     "endpoint": config.TOS_ENDPOINT,
                     "prefix": "/".join(filter(None, (config.TOS_PREFIX,
                                                      directory.parent.name, directory.name))),
                     "uploaded": [], "queued_at": util.now_iso()}
        saved.update(state="queued", error=None)
        util.write_json(str(Path(output) / _STATE), saved)
        _FUTURES[output] = _POOL.submit(_run, output, saved)
        return dict(saved)


def _run(output, saved):
    directory = Path(output)
    path = str(directory / _STATE)
    job = dict(saved, state="running", started_at=util.now_iso())
    client = None
    try:
        util.write_json(path, job)
        import tos
        if not config.TOS_ACCESS_KEY or not config.TOS_SECRET_KEY:
            raise ValueError("TOS credentials are missing")
        client = tos.TosClientV2(config.TOS_ACCESS_KEY, config.TOS_SECRET_KEY,
                                 endpoint=job["endpoint"], region=job["region"],
                                 connection_time=10, socket_timeout=60, max_retry_count=3)
        files = sorted(p for p in directory.rglob("*") if p.is_file()
                       and not p.is_symlink()
                       and p.relative_to(directory).parts[0] != _CHECKPOINTS
                       and p.relative_to(directory).as_posix() not in (_STATE, _STATE + ".tmp"))
        uploaded = set(job.get("uploaded", []))
        job.update(files_total=len(files), files_done=len(uploaded),
                   uri="tos://" + job["bucket"] + "/" + job["prefix"] + "/")
        util.write_json(path, job)
        checkpoints = directory / _CHECKPOINTS
        checkpoints.mkdir(exist_ok=True)
        for file in files:
            relative = file.relative_to(directory).as_posix()
            if relative in uploaded:
                continue
            key = job["prefix"] + "/" + relative
            job.update(current_file=relative)
            util.write_json(path, job)
            for attempt in range(3):
                try:
                    client.upload_file(bucket=job["bucket"], key=key, file_path=str(file),
                                       task_num=2, enable_checkpoint=True,
                                       checkpoint_file=str(checkpoints / hashlib.sha256(
                                           key.encode("utf-8")).hexdigest()))
                    break
                except Exception:
                    if attempt == 2:
                        raise
                    time.sleep(2 ** attempt)
            uploaded.add(relative)
            job.update(uploaded=sorted(uploaded), files_done=len(uploaded))
            util.write_json(path, job)
        job.update(state="completed", current_file=None, finished_at=util.now_iso())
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
            _FUTURES.pop(output, None)


def recover():
    """Resume interrupted/failed uploads, including a crash before enqueue."""
    if not config.TOS_ENABLED:
        return 0
    count = 0
    for output in (Path(config.EXPORT_DIR) / "deliveries").glob("*/*"):
        if not output.is_dir() or ".staging-" in output.name:
            continue
        saved = status(output)
        # Only complete exports can be uploaded; partial conversions are ignored.
        if saved or (output / "processing_report.json").is_file():
            if saved.get("state") != "completed":
                enqueue(output)
                count += 1
    return count


def wait(output, timeout=None):
    with _LOCK:
        future = _FUTURES.get(str(Path(output).resolve()))
    if future:
        future.result(timeout=timeout)
    return status(output)
