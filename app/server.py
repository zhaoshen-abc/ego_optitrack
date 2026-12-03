# -*- coding: utf-8 -*-
"""服务入口：HTTP 静态页 + REST API + WebSocket 实时通道。"""
import json
import os
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

from . import analysis, config, handeye, hub, episodes, state, tasks, tos_upload, util
from .recorder import RECORDER
from .rigids import display_only
from .sensors.camera import CameraSource
from .sensors.mocap import MocapSource

MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}


# --------------------------------------------------------------------- 实时告警
def _effective_rid(settings, key, rigids):
    """绑定编号在动捕软件里失效时，按名称自动匹配当前刚体（不修改设置文件）。"""
    rid = settings.get(key)
    if rid is not None and str(rid) in rigids:
        return rid
    if key != "head_rigid":
        return rid
    for r in state.get_state().get("rigids") or []:
        name = str(r.get("name") or "")
        if "头" in name or "head" in name.lower():
            return r.get("id")
    return rid


def tracking_state(settings=None, frame=None):
    settings = settings or config.load_settings()
    frame = frame if frame is not None else (state.get_state().get("latest_mocap") or {})
    rigids = frame.get("rigids") or {}
    out = {}
    for key, role in (("head_rigid", "head"), ("left_hand_rigid", "left"),
                      ("right_hand_rigid", "right")):
        rid = settings.get(key)
        if rid is not None:
            rid = _effective_rid(settings, key, rigids)
        if rid is None:
            out[role] = "unbound"
            continue
        rb = rigids.get(str(rid))
        out[role] = "ok" if (rb and rb.get("track")) else "missing"
    return out


def live_alerts():
    h = state.device_health()
    alerts = []
    if not h["mocap_ok"] or h["mocap_age"] > 0.8:
        alerts.append({"level": "error", "text": "位姿数据中断"})
    for i, age in enumerate(h["camera_age"]):
        if age > 1.5:
            alerts.append({"level": "error", "text": "CAM %d 视频中断" % i})
        elif 0 < h["camera_fps"][i] < 20:
            alerts.append({"level": "warn", "text": "CAM %d 掉帧（%.0f fps）" % (i, h["camera_fps"][i])})

    settings = config.load_settings()
    frame = (state.get_state().get("latest_mocap") or {})
    rigids = frame.get("rigids") or {}
    for key, label in (("head_rigid", "头环"), ("left_hand_rigid", "左手"),
                       ("right_hand_rigid", "右手")):
        rid = settings.get(key)
        if rid is None:
            continue
        rid = _effective_rid(settings, key, rigids)
        rb = rigids.get(str(rid))
        if not rb or not rb.get("track"):
            alerts.append({"level": "warn", "text": "%s Marker 丢失" % label})

    if RECORDER.capturing and frame:
        inside = hand_in_frame(frame, settings)
        if inside is False:
            alerts.append({"level": "warn", "text": "手部疑似出画"})
    return alerts


def hand_in_frame(frame, settings):
    rigids = frame.get("rigids") or {}
    head_id = _effective_rid(settings, "head_rigid", rigids)
    hands = [settings.get("left_hand_rigid"), settings.get("right_hand_rigid")]
    if head_id is None or all(h is None for h in hands):
        return None
    hr = rigids.get(str(head_id))
    if not hr or not hr.get("track") or not hr.get("q") or not hr.get("p"):
        return None
    intr = settings.get("camera_intrinsic") or {}
    ext = (settings.get("extrinsic_transform") or {}).get("matrix")
    if not ext:
        return None
    seen = False
    for hid in hands:
        if hid is None:
            continue
        rb = rigids.get(str(hid))
        if not rb or not rb.get("track") or not rb.get("p") or not rb.get("q"):
            continue
        seen = True
        rel = analysis.relative_pose(hr["p"], hr["q"], rb["p"], rb["q"])
        cam_p = analysis.mat4_apply(ext, rel["position"])
        if analysis.project_inside(cam_p, intr):
            return True
    return False if seen else None


def resolve_head_rigid():
    """头环刚体：优先按名称（头/head/helmet），其次设置绑定，最后取当前可跟踪者。"""
    settings = config.load_settings()
    st = state.get_state()
    rigids = st.get("rigids") or []
    ids = {str(r.get("id")) for r in rigids}
    for r in rigids:
        name = str(r.get("name") or "").lower()
        if "头" in name or "head" in name or "helmet" in name:
            return r.get("id")
    rid = settings.get("head_rigid")
    if rid is not None and str(rid) in ids:
        return rid
    frame = st.get("latest_mocap") or {}
    for key, rb in (frame.get("rigids") or {}).items():
        if rb and rb.get("track") and rb.get("p") and not display_only(rb.get("name")) and not rb.get("display_only"):
            return int(key)
    return None


def overlay_payload(sid=None, he_id=None, job=None, eid=None):
    """前端投影所需的全部参数：标定、cam0→cam_i 外参、480 宽内参。

    he_id 指定时强制使用该标定（用于回放对比多组候选外参）；
    否则指定 session 时优先用该数据归档时的头眼标定（calibration/handeye.json），
    旧数据没有快照则回退到当前选中的标定。
    """
    if job and eid:
        from .layout import compact
        if compact(episodes._episode_root(job, eid)):
            return {"handeye": {"id": "delivery_hdf5", "name": "交付 HDF5 内置相机姿态", "source": "delivery"},
                    "cameras": {}, "head_rigid_id": 0, "source": "delivery_hdf5"}
    calib = state.get_state().get("camera_calibration") or \
        util.read_json(config.CAMERA_CALIB_FILE, None) or {}
    ext = util.read_json(config.CAMERA_EXTRINSIC_FILE, None) or {}
    if job and eid:
        root = episodes._episode_root(job, eid)
        from .layout import control_path
        calib = util.read_json(str(control_path(root, "calibration/camera_calibration.json")), None) or calib
        ext = util.read_json(str(control_path(root, "calibration/camera_extrinsic.json")), None) or ext
    intrinsics = {}
    distortions = {}
    for cam in calib.get("cameras") or []:
        info = cam.get("scaled_intrinsic") or cam.get("intrinsic")
        if not info:
            continue
        try:
            i = int(cam.get("camera"))
        except (TypeError, ValueError):
            continue
        intrinsics[i] = {k: info.get(k) for k in ("width", "height", "fx", "fy", "cx", "cy")}
        d = cam.get("distortion") or {}
        distortions[i] = {k: d.get(k) for k in
                          ("model", "k1", "k2", "k3", "k4", "k5", "k6", "p1", "p2")}
    cameras = {}
    for key, ce in (ext.get("cameras") or {}).items():
        try:
            i = int(key)
        except (TypeError, ValueError):
            continue
        if i not in intrinsics:
            continue
        rot = [float(v) for v in (ce.get("rot") or [1, 0, 0, 0, 1, 0, 0, 0, 1])]
        trans = [float(v) for v in (ce.get("trans") or [0, 0, 0])]
        R = [rot[0:3], rot[3:6], rot[6:9]]
        # 文件里是 p_cam0 = R·p_src + t，求逆得到 cam0 → cam_i
        Rt = [[R[j][k] for j in range(3)] for k in range(3)]
        ti = [-sum(R[j][k] * trans[j] for j in range(3)) for k in range(3)]
        cameras[str(i)] = {
            "rot": [round(v, 10) for row in Rt for v in row],
            "trans": [round(v, 4) for v in ti],
            "intrinsic": intrinsics[i],
            "distortion": distortions.get(i) or {},
        }
    item = None
    if job and eid:
        item = episodes.replay_handeye(job, eid, he_id)
        if item:
            item = dict(item, source="candidate" if he_id else "session")
    if he_id and item is None:
        rec = handeye.active() if he_id == "active" else handeye.get(he_id)
        if rec and rec.get("T_cam0_head"):
            item = {"id": rec.get("id"), "name": rec.get("name") or "",
                    "offset_ms": rec.get("offset_ms"),
                    "T_cam0_head": rec.get("T_cam0_head"), "source": "candidate"}
    if item is None and sid:
        # 遍历所有 episode 目录找最近的 handeye 快照
        ep_root = config.EPISODES_DIR
        if os.path.isdir(ep_root):
            for job in sorted(os.listdir(ep_root), reverse=True):
                job_dir = os.path.join(ep_root, job)
                if not os.path.isdir(job_dir):
                    continue
                for eid in sorted(os.listdir(job_dir), reverse=True):
                    snap_path = os.path.join(job_dir, eid, "calibration", "handeye.json")
                    if os.path.isfile(snap_path):
                        snap = util.read_json(snap_path, None)
                        if snap and snap.get("T_cam0_head"):
                            item = {"id": snap.get("id"), "name": snap.get("name") or "Episode 标定",
                                    "offset_ms": snap.get("offset_ms"),
                                    "T_cam0_head": snap.get("T_cam0_head"), "source": "session"}
                            break
                if item: break
    if item is None:
        item = handeye.active()
        if item:
            item = {"id": item.get("id"), "name": item.get("name") or "",
                    "offset_ms": item.get("offset_ms"),
                    "T_cam0_head": item.get("T_cam0_head"), "source": "active"}
    he = None
    if item:
        he = {"id": item.get("id"), "name": item.get("name") or "",
              "offset_ms": item.get("offset_ms"),
              "T_cam0_head": item.get("T_cam0_head"),
              "source": item.get("source") or "active"}
    from . import time_sync
    sync = (episodes.get_metadata(job, eid) or {}).get("time_sync") if job and eid else None
    if sync is None:
        sync = {"timestamp_offset_ms": -float((item or {}).get("offset_ms") or 0)} if job and eid else time_sync.current()
    if he:
        he["offset_ms"] = -sync["timestamp_offset_ms"]
    return {"reference": "cam0", "handeye": he, "cameras": cameras,
            "time_sync": sync,
            "head_rigid": resolve_head_rigid()}


# --------------------------------------------------------------------- 应用
class App(object):
    def start(self):
        util.init_log()
        fixed = episodes.recover_incomplete()
        from .postprocess import recover
        recover()
        if fixed:
            util.log("发现未完成的录制，已标记为中断:", ", ".join(fixed))
        self.ws_port = hub.start_ws(config.WS_PORTS, self.on_ws_command)
        util.log("数据通道: ws://127.0.0.1:%d/ws" % self.ws_port)
        self.mocap = MocapSource()
        self.camera = CameraSource()
        self.mocap.start()
        self.camera.start()
        threading.Thread(target=self._status_loop, daemon=True).start()
        threading.Thread(target=self._metrics_loop, daemon=True).start()
        threading.Thread(target=self._pose_loop, daemon=True).start()
        self.http_port = self._start_http()
        util.log("页面地址: http://127.0.0.1:%d/" % self.http_port)
        return self.http_port

    # ------------------------------------------------------------ 后台广播
    def _status_loop(self):
        while True:
            try:
                hub.Hub.broadcast(state.snapshot())
            except Exception:
                pass
            time.sleep(1.0)

    def _metrics_loop(self):
        while True:
            try:
                settings = config.load_settings()
                frame = state.get_state().get("latest_mocap") or {}
                hub.Hub.broadcast({
                    "type": "metrics",
                    "device": state.device_health(),
                    "recorder": RECORDER.status(),
                    "alerts": live_alerts(),
                    "tracking": tracking_state(settings, frame),
                    "hand_in_frame": hand_in_frame(frame, settings),
                    "at": round(time.time(), 3),
                })
            except Exception:
                pass
            time.sleep(0.5)

    def _pose_loop(self):
        """动捕可视化数据：按 120Hz 推送全部刚体与手部（骨骼/灵巧手）消息。"""
        last_frame = None
        while True:
            try:
                frame = state.get_state().get("latest_mocap")
                if frame and frame.get("frame") != last_frame:
                    last_frame = frame.get("frame")
                    rigids = {
                        rid: {"p": rb.get("p"), "q": rb.get("q"),
                              "track": bool(rb.get("track")), "name": rb.get("name"),
                              "display_only": bool(rb.get("display_only")),
                              "markers": rb.get("markers") if rb.get("display_only") else None,
                              "marker_diagnostics": rb.get("marker_diagnostics") if rb.get("display_only") else None}
                        for rid, rb in (frame.get("rigids") or {}).items()
                    }
                    hands = frame.get("hands") or []
                    if rigids or hands:
                        hub.Hub.broadcast({
                            "type": "mocap.pose",
                            "t": frame.get("t"),
                            "host": frame.get("host"),
                            "frame": frame.get("frame"),
                            "rigids": rigids,
                            "hands": hands,
                        })
            except Exception:
                pass
            time.sleep(0.004)

    # ------------------------------------------------------------ WS
    def on_ws_command(self, client, msg):
        cmd = msg.get("command")
        rid = msg.get("request_id")
        try:
            if cmd == "status.get":
                client.send(state.snapshot())
                client.send({"type": "metrics", "device": state.device_health(),
                             "recorder": RECORDER.status(), "alerts": live_alerts()})
                self._reply(client, rid, True)
            elif cmd == "replay.seek":
                eid = msg.get("episode_id") or msg.get("session_id")
                job = msg.get("job_name")
                t = float(msg.get("time_s") or 0)
                if not job:
                    loc = episodes._locate_episode(eid)
                    if not loc:
                        self._reply(client, rid, False, "Episode 不存在")
                        return
                    job = loc[0]
                if not episodes.exists(job, eid):
                    self._reply(client, rid, False, "Episode 不存在")
                    return
                for m in episodes.frame_message(job, eid, t, rid, msg.get("handeye_id"), msg.get("offset_ms", 0)):
                    client.send(m)
                self._reply(client, rid, True)
            else:
                self._reply(client, rid, False, "未知命令: %s" % cmd)
        except Exception as e:
            util.log("WS 命令失败:", cmd, repr(e))
            self._reply(client, rid, False, str(e))

    @staticmethod
    def _reply(client, rid, ok, error=None):
        client.send({"type": "reply", "request_id": rid, "ok": ok, "error": error})

    # ------------------------------------------------------------ HTTP
    def _start_http(self):
        handler = make_handler(self)
        for port in config.HTTP_PORTS:
            try:
                class Server(ThreadingHTTPServer):
                    allow_reuse_address = False
                    daemon_threads = True

                srv = Server(("127.0.0.1", port), handler)
                threading.Thread(target=srv.serve_forever, daemon=True).start()
                return port
            except OSError:
                continue
        raise RuntimeError("HTTP 端口全部被占用: %s" % config.HTTP_PORTS)

    # ------------------------------------------------------------ REST 处理
    def api(self, method, path, query, body):
        if path == "/api/bootstrap":
            from . import time_sync
            time_sync.current()
            settings = config.load_settings()
            frame = state.get_state().get("latest_mocap") or {}
            return {
                "status": state.snapshot(),
                "settings": settings,
                "recording": RECORDER.status(),
                "alerts": live_alerts(),
                "tracking": tracking_state(settings, frame),
                "hand_in_frame": hand_in_frame(frame, settings),
                "camera_calibration": state.get_state().get("camera_calibration"),
                "ws_port": self.ws_port,
                "data_dir": config.DATA_DIR,
                "version": "1.0.0",
            }
        if path == "/api/status":
            return state.snapshot()
        if path == "/api/time-sync":
            from . import time_sync
            return time_sync.current()
        if path == "/api/settings":
            if method == "POST":
                return config.save_settings(body)
            return config.load_settings()
        if path == "/api/handeye":
            return {"active": handeye.active_id(), "items": handeye.list_items()}
        if path == "/api/handeye/import" and method == "POST":
            record = handeye.import_item(body.get("name") or "", body.get("text") or "",
                                         body.get("note") or "")
            if body.get("select", True):
                handeye.select(record["id"])
            return record
        if path == "/api/handeye/select" and method == "POST":
            return handeye.select(body.get("id"))
        if path == "/api/handeye/delete" and method == "POST":
            return handeye.delete(body.get("id"))
        if path == "/api/overlay":
            return overlay_payload(query.get("session"), query.get("handeye"),
                                   query.get("job_name"), query.get("episode_id"))
        if path == "/api/tasks":
            if method == "POST":
                return tasks.create_task(body)
            return {"tasks": tasks.list_tasks()}
        if path.startswith("/api/tasks/") and path.endswith("/status") and method == "POST":
            tid = path.split("/")[3]
            return tasks.set_status(tid, body.get("status"), body.get("actor") or "")
        if path.startswith("/api/tasks/") and method == "POST":
            tid = path.strip("/").split("/")[2]
            return tasks.update_task(tid, body)
        if path == "/api/episodes":
            return {"episodes": episodes.list_episodes({
                "task_id": query.get("task_id", ""),
                "operator": query.get("operator", ""),
                "device": query.get("device", ""),
                "date": query.get("date", ""),
                "status": query.get("status", ""),
                "review": query.get("review", ""),
                "quality": query.get("quality", ""),
            }), "upload_control": tos_upload.control_status()}
        if path == "/api/uploads/control":
            if method == "POST":
                if body.get("paused") is not True and body.get("paused") is not False:
                    raise ValueError("paused must be a boolean")
                tos_upload.set_paused(body["paused"])
                if not body["paused"]:
                    tos_upload.recover(queued_only=True)
            return tos_upload.control_status()
        if path == "/api/episodes/upload-all" and method == "POST":
            result = episodes.trigger_upload_all()
            tos_upload.set_paused(False)
            tos_upload.recover(queued_only=True)
            return result
        if path.startswith("/api/episodes/"):
            parts = path.strip("/").split("/")
            job, eid = None, None
            if len(parts) >= 4:
                job = parts[2]
                eid = parts[3]
            if not job:
                loc = episodes._locate_episode(eid) if eid else None
                if loc:
                    job = loc[0]
            if len(parts) == 3 and not eid:
                # /api/episodes?job=xxx&eid=yyy 形式
                eid = query.get("episode_id") or query.get("session_id")
                job = query.get("job_name") or job
            if len(parts) == 4:
                # /api/episodes/<job>/<eid> 详情
                detail = episodes.detail(job, eid)
                if not detail:
                    raise KeyError("Episode 不存在")
                return detail
            if len(parts) == 5 and parts[4] == "timeline":
                return episodes.timeline(job, eid)
            if len(parts) == 5 and parts[4] == "alignment" and method == "POST":
                return episodes.confirm_alignment(job, eid, body.get("offset_ms"), body.get("revision"))
            if len(parts) == 5 and parts[4] == "review" and method == "POST":
                return episodes.set_review(job, eid, body.get("status"),
                                           body.get("note") or "", body.get("reviewer") or "")
            if len(parts) == 5 and parts[4] == "export" and method == "POST":
                return {"file": episodes.export_episode(job, eid)}
            if len(parts) == 5 and parts[4] == "delivery":
                if method == "POST":
                    return episodes.process_delivery(job, eid, body.get("config"))
                if method == "GET":
                    return episodes.delivery_status(job, eid)
            if len(parts) == 5 and parts[4] == "upload" and method == "POST":
                return episodes.trigger_upload(job, eid)
            if len(parts) == 5 and parts[4] == "upload-priority" and method == "POST":
                return episodes.trigger_upload(job, eid, priority=True)
            if len(parts) == 5 and parts[4] == "delete" and method == "POST":
                return episodes.delete_episode(job, eid)
            if len(parts) == 5 and parts[4] == "open-folder" and method == "POST":
                if not episodes.exists(job, eid):
                    raise KeyError("Episode 不存在")
                path = os.path.join(config.EPISODES_DIR, job, eid)
                if os.name == "nt":
                    os.startfile(path)
                else:
                    import subprocess
                    subprocess.Popen(["xdg-open", path])
                return {"file": path}
            if len(parts) == 5 and parts[4] == "realign" and method == "POST":
                return episodes.process_delivery(job, eid)
        # 兼容旧 API：/api/sessions/* 自动转到 /api/episodes/*
        if path == "/api/sessions":
            return self.api(method, "/api/episodes", query, body)
        if path.startswith("/api/sessions/"):
            rest = path[len("/api/sessions/"):]
            return self.api(method, "/api/episodes/" + rest, query, body)
        if path == "/api/reconnect" and method == "POST":
            if RECORDER.recording:
                raise RuntimeError("录制中无法重连，请先结束录制")
            self.mocap.restart()
            self.camera.restart()
            util.log("手动重连：动捕 + 头环")
            return {"ok": True}
        if path == "/api/record/start" and method == "POST":
            return self._record_start(body)
        if path == "/api/record/stop" and method == "POST":
            tid = (RECORDER.meta or {}).get("task_id")
            result = RECORDER.stop()
            if tid:
                tasks.set_status(tid, "approved")
            return result
        raise KeyError("未知接口 %s %s" % (method, path))

    @staticmethod
    def _task_status_from_recorder(status):
        tid = (RECORDER.meta or {}).get("task_id")
        if tid:
            try:
                tasks.set_status(tid, status)
            except Exception:
                pass

    def _record_start(self, body):
        task = tasks.get_task(body.get("task_id") or "")
        if not task:
            raise ValueError("请选择采集任务")
        if task.get("status") not in ("approved", "paused", "recording"):
            raise ValueError("任务未通过审批，不能开始采集")
        if not state.get_state()["mocap_ok"]:
            raise RuntimeError("动捕未连接，无法开始录制")
        if not state.get_state()["camera_ok"]:
            raise RuntimeError("头环视频未就绪，无法开始录制")
        sid = RECORDER.start(task, body.get("operator") or "", body.get("subject") or "",
                             body.get("device") or "")
        tasks.set_status(task["id"], "recording")
        return {"session_id": sid, "state": RECORDER.mode}


def make_handler(app):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass

        def _send(self, code, body, ctype="application/json; charset=utf-8"):
            if isinstance(body, (dict, list)):
                body = json.dumps(body, ensure_ascii=False).encode("utf-8")
            elif isinstance(body, str):
                body = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urlparse(self.path)
            path = unquote(u.path)
            if path == "/" or path == "/index.html":
                return self._static("index.html")
            if path.startswith("/static/"):
                return self._static(path[len("/static/"):])
            if path == "/favicon.ico":
                return self._send(204, b"")
            if path.startswith("/api/"):
                try:
                    query = {k: v[0] for k, v in parse_qs(u.query).items()}
                    return self._send(200, app.api("GET", path, query, {}))
                except KeyError as e:
                    return self._send(404, {"ok": False, "error": str(e)})
                except Exception as e:
                    util.log("API 失败:", repr(e))
                    return self._send(500, {"ok": False, "error": str(e)})
            return self._send(404, "not found", "text/plain; charset=utf-8")

        def do_POST(self):
            u = urlparse(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                body = {}
            try:
                result = app.api("POST", unquote(u.path), {}, body)
                return self._send(200, result if result is not None else {"ok": True})
            except (ValueError, KeyError) as e:
                return self._send(400, {"ok": False, "error": str(e)})
            except Exception as e:
                util.log("请求失败:", repr(e), traceback.format_exc())
                return self._send(500, {"ok": False, "error": str(e)})

        def _static(self, name):
            path = os.path.normpath(os.path.join(config.WEB_DIR, name))
            if not path.startswith(config.WEB_DIR) or not os.path.isfile(path):
                return self._send(404, "not found", "text/plain; charset=utf-8")
            with open(path, "rb") as f:
                data = f.read()
            ext = os.path.splitext(path)[1]
            return self._send(200, data, MIME.get(ext, "application/octet-stream"))

    return Handler


def main():
    app = App()
    app.start()
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()
