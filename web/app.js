/* Ego 手部操作数据采集系统 · 前端 */
const $ = (s) => document.querySelector(s);
const $$ = (s) => Array.from(document.querySelectorAll(s));
const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g,
  (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmtT = (s) => {
  s = Math.max(0, Math.floor(Number(s) || 0));
  return String(Math.floor(s / 60)).padStart(2, "0") + ":" + String(s % 60).padStart(2, "0");
};
const fmtDur = (s) => (Number(s) || 0).toFixed(1) + " s";

async function API(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" }, ...opts,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok || data.ok === false) throw new Error(data.error || ("HTTP " + res.status));
  return data;
}

const S = {
  ws: null, wsPort: 8765, status: {}, settings: {}, metrics: null, tracking: {},
  tasks: [], sessions: [], cams: [], rec: { state: "idle", elapsed: 0, at: 0 },
  replay: null, seq: 0,
};

/* ------------------------------------------------------------------ 提示 */
let toastTimer = null;
function toast(text, isErr) {
  const el = $("#toast");
  el.textContent = text;
  el.className = "toast show" + (isErr ? " err" : "");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.className = "toast"; }, 3000);
}

/* ------------------------------------------------------------------ 路由 */
function goto(page) {
  S.page = page;
  $$(".nav-item").forEach((b) => b.classList.toggle("active", b.dataset.page === page));
  $$(".page").forEach((p) => p.classList.toggle("active", p.id === "page-" + page));
  if (page === "data") loadEpisodes();
  if (page === "tasks") loadTasks();
  if (page === "settings") fillSettings();
  if (page === "capture") startMocapView(); else stopMocapView();
}

/* ------------------------------------------------------------------ 启动 */
let BOOTED = false;

async function loadBootstrap() {
  const b = await API("/api/bootstrap");
  S.settings = b.settings || {};
  S.wsPort = b.ws_port || 8765;
  S.dataDir = b.data_dir || "";
  renderStatus(b.status);
  renderMetrics({ device: b.status, recorder: b.recording, alerts: b.alerts,
    tracking: b.tracking, hand_in_frame: b.hand_in_frame });
  fillCaptureDefaults();
  fillSettings();
  buildCamGrid();
  await Promise.all([loadTasks(), loadEpisodes()]);
  BOOTED = true;
}

async function boot() {
  try {
    await loadBootstrap();
  } catch (e) {
    toast("连接本机服务失败：" + e.message, true);
    BOOTED = false;  // 连上 WS 后自动补拉一次
  }
  connectWS();  // 无论初始化是否成功都要连，避免页面永久停留在"连接中"
  bindUI();
  startMocapView();  // 动捕预览常驻采集页
  // 手部投影默认开启
  if ($("#cap-overlay").checked) toggleCapOverlay(true);
  setInterval(tickTimer, 200);
}

/* 首次 bootstrap 失败（例如页面加载时服务正在重启）时，WS 连上后补拉一次 */
async function recoverBootstrap() {
  try { await loadBootstrap(); } catch (e) { /* 下次重连再试 */ }
}

function connectWS() {
  const url = "ws://" + location.hostname + ":" + S.wsPort + "/ws";
  const ws = new WebSocket(url);
  S.ws = ws;
  ws.onopen = () => {
    sendWS("status.get", {});
    if (!BOOTED) recoverBootstrap();
  };
  ws.onmessage = (ev) => {
    let m;
    try { m = JSON.parse(ev.data); } catch (e) { return; }
    if (m.type === "status") renderStatus(m);
    else if (m.type === "metrics") renderMetrics(m);
    else if (m.type === "camera") renderLiveCamera(m);
    else if (m.type === "mocap.pose") onPose(m);
    else if (m.type === "replay.camera") replayFeed(m);
    else if (m.type === "replay.pose") onReplayPose(m);
    else if (m.type === "reply") replayReply(m);
  };
  ws.onclose = () => setTimeout(connectWS, 2000);
}

function sendWS(command, extra) {
  if (!S.ws || S.ws.readyState !== 1) return null;
  S.seq += 1;
  const rid = "u" + S.seq;
  S.ws.send(JSON.stringify(Object.assign({
    type: "command", command, request_id: rid,
  }, extra || {})));
  return rid;
}

/* ------------------------------------------------------------------ 状态 */
function renderStatus(st) {
  if (st && st.time_sync && st.time_sync.timestamp_offset_ms !== undefined) {
    S.timeSync = st.time_sync;
    if (OV.params) OV.params.time_sync = st.time_sync;
    const capInfo = $("#cap-overlay-info");
    if (capInfo && OV.capOn && OV.params && OV.params.handeye) {
      capInfo.textContent = (OV.params.handeye.name || OV.params.handeye.id) + " · 时间戳补偿 " + fmtMs(st.time_sync.timestamp_offset_ms);
    }
    const info = $("#he-time-sync");
    if (info) info.textContent = "独立时间戳补偿：" + fmtMs(st.time_sync.timestamp_offset_ms) + "（通过数据回放写入并记录更新）";
  }
  if (!st) return;
  S.status = st;
  const ok = st.ready && st.camera_ok;
  const dot = $("#dev-dot");
  dot.className = "dot " + (ok ? "ok" : "warn");
  $("#dev-title").textContent = ok ? "设备就绪" : "设备异常";
  $("#dev-sub").textContent = st.message || "";
  $("#s-mocap").textContent = st.ready ? ("在线 · " + st.mocap_hz + " Hz") : "未连接";
  $("#s-camera").textContent = st.camera_ok ? "在线" : "未连接";
  $("#s-rigids").textContent = (st.rigids || []).length + " 个";
  $("#s-path").textContent = S.dataDir || "—";
  fillRigidSelects(st.rigids || []);
}

function renderMetrics(m) {
  S.metrics = m;
  if (m.tracking) S.tracking = m.tracking;
  const rec = m.recorder || { state: "idle", elapsed: 0 };
  S.rec = { state: rec.state, elapsed: rec.elapsed || 0, at: performance.now(),
    episodeId: rec.episode_id || "", jobName: rec.job_name || "", timeSync: rec.time_sync || null };

  const badge = $("#rec-badge");
  badge.className = "badge " + (rec.state === "recording" ? "rec" : "idle");
  badge.textContent = rec.state === "recording" ? "录制中" : "待机";
  const tag = $("#rec-session");
  tag.textContent = rec.episode_id || "";
  tag.classList.toggle("hidden", !rec.episode_id);

  renderChecks(m);
  renderAlerts(m.alerts || []);
  const recording = rec.state === "recording";
  $("#btn-start").disabled = recording || !$("#cap-task").value;
  const recBtn = $("#btn-reconnect");
  if (recBtn && !recBtn.dataset.busy) recBtn.disabled = recording;
  $("#btn-start").classList.toggle("hidden", recording);
  $("#btn-stop").classList.toggle("hidden", !recording);
  $("#cap-hint").textContent = "";
}

/* 采集检查：现场只需要知道“能不能继续采” */
function renderChecks(m) {
  const dev = m.device || {};
  const track = m.tracking || {};
  const poseOk = !!dev.mocap_ok && (dev.mocap_age == null || dev.mocap_age < 0.8);
  const fps = dev.camera_fps || [];
  const ages = dev.camera_age || [];

  if (m.hand_in_frame === true) setCheck("#c-hand", "画面内", "ok");
  else if (m.hand_in_frame === false) setCheck("#c-hand", "未检测到", "err");
  else setCheck("#c-hand", "未绑定", "warn");

  const bound = [track.head, track.left, track.right].filter((x) => x === "ok" || x === "missing");
  if (!bound.length) setCheck("#c-marker", "未绑定", "warn");
  else if (bound.includes("missing")) setCheck("#c-marker", "丢失", "err");
  else setCheck("#c-marker", "正常", "ok");

  setCheck("#c-pose", poseOk ? "正常" : "中断", poseOk ? "ok" : "err");

  if (!dev.camera_ok) setCheck("#c-video", "未连接", "err");
  else if (ages.some((a) => a > 1.5) || fps.some((f) => !f)) setCheck("#c-video", "中断", "err");
  else if (fps.some((f) => f < 20)) setCheck("#c-video", "掉帧", "warn");
  else setCheck("#c-video", "正常", "ok");

  if (poseOk && dev.camera_ok) setCheck("#c-sync", "软件同步", "ok");
  else setCheck("#c-sync", "不可用", "warn");
}

function setCheck(sel, text, cls) {
  const el = $(sel);
  if (!el) return;
  el.textContent = text;
  el.className = cls;
}

function renderAlerts(list) {
  const box = $("#alerts");
  if (!list.length) {
    box.innerHTML = '<div class="empty">暂无异常</div>';
    return;
  }
  box.innerHTML = list.map((a) =>
    '<div class="alert ' + (a.level === "error" ? "error" : "") + '">' + esc(a.text) + "</div>").join("");
}

function tickTimer() {
  const rec = S.rec;
  let elapsed = rec.elapsed;
  if (rec.state === "recording") elapsed += (performance.now() - rec.at) / 1000;
  $("#rec-timer").textContent = fmtT(elapsed);
  $("#rec-timer-sub").textContent = rec.state === "recording" ? "录制中" : "未开始";
  renderTaskBrief(elapsed);
}

/* ------------------------------------------------------------------ 相机 */
function buildCamGrid() {
  const grid = $("#cam-grid");
  const names = ["左目 LEFT", "右目 RIGHT", "侧左 SIDE-L", "侧右 SIDE-R"];
  grid.innerHTML = names.map((n, i) =>
    '<div class="cam" data-cam="' + i + '">' +
    '<span class="cam-label">CAM ' + i + " · " + n + "</span>" +
    '<div class="cam-empty">等待视频流</div>' +
    '<img alt="" style="display:none">' +
    '<canvas class="cam-overlay" width="480" height="300"></canvas></div>').join("");
  S.cams = $$("#cam-grid .cam").map((box) => ({
    box, img: box.querySelector("img"), empty: box.querySelector(".cam-empty"),
    ov: box.querySelector(".cam-overlay"), octx: box.querySelector(".cam-overlay").getContext("2d"),
  }));
}

function renderLiveCamera(m) {
  const c = S.cams[m.camera];
  if (!c) return;
  if (S.replay) return;  // 回放时不显示实时画面
  if (S.page && S.page !== "capture") return;  // 仅在采集页解码视频
  c.img.src = m.image;
  c.img.style.display = "block";
  c.empty.style.display = "none";
  if (OV.capOn) drawLiveOverlay(m.camera, m.host, m.t);
}

/* ------------------------------------------------------------------ 头眼标定投影 */
const OV = {
  capOn: false, repOn: false,
  params: null,          // GET /api/overlay 结果
  repParams: null,       // 回放用（可能来自 Session 归档标定）
  liveRetryAt: 0, liveRefreshing: false,
  buf: [],               // 采集页位姿缓存（最近约 4 秒）
  list: [], active: null, repHe: "",   // repHe: 回放对比时强制使用的候选标定 id
  repGroups: {}, repOrder: [], repCtx: [],
};

function fmtMs(v) { return (Number(v) || 0).toFixed(3) + " ms"; }

function clearOverlay(ctxs) {
  (ctxs || []).forEach((ctx) => {
    try { ctx.clearRect(0, 0, 480, 300); } catch (e) {}
  });
}

function clearCaptureOverlays() {
  (S.cams || []).forEach((c) => {
    if (c.octx) c.octx.clearRect(0, 0, 480, 300);
    if (c.ov) c.ov.style.display = "none";
  });
}

function clearReplayOverlays() {
  clearOverlay(OV.repCtx);
  $$("#modal-root .cam-overlay").forEach((el) => { el.style.display = "none"; });
}

async function refreshOverlay(sid, heId, episode) {
  const replay = !!(sid || heId || episode);
  let url = "/api/overlay";
  const qs = [];
  if (sid) qs.push("session=" + encodeURIComponent(sid));
  if (heId) qs.push("handeye=" + encodeURIComponent(heId));
  if (episode) {
    qs.push("job_name=" + encodeURIComponent(episode.job));
    qs.push("episode_id=" + encodeURIComponent(episode.eid));
  }
  if (qs.length) url += "?" + qs.join("&");
  let params;
  try {
    params = await API(url);
  } catch (e) {
    return null; // A transient request failure must not erase a usable live calibration.
  }
  if (replay) OV.repParams = params;
  else OV.params = params;
  const he = params && params.handeye;
  const info = $(replay ? "#rp-overlay-info" : "#cap-overlay-info");
  if (info && (replay ? OV.repOn : OV.capOn)) {
    info.textContent = he ? (he.name || he.id) + (replay ? "" : " · 时间戳补偿 " + fmtMs(params.time_sync ? params.time_sync.timestamp_offset_ms : -he.offset_ms)) : "未选用标定";
  }
  return params;
}

/* 头环刚体：后端解析优先，其次名称匹配，最后取当前可跟踪刚体 */
function displayOnlyRigid(id, rigid) {
  return !!(rigid && rigid.display_only) ||
    String((rigid && rigid.name) || rigidName(id)).trim() === "三角铁";
}

function rigidMarkerPoints(rigid) {
  return Array.from({ length: 3 }, (_, index) => ({ slot: index + 1, p: (rigid.markers || [])[index] }))
    .filter((point) => Array.isArray(point.p) && point.p.length === 3 && point.p.every(Number.isFinite));
}

function headRigidId(rigids, params) {
  const valid = (id) => {
    const rb = rigids[String(id)];
    return rb && !displayOnlyRigid(id, rb) && rb.track !== false && rb.p && rb.q ? String(id) : null;
  };
  if (params && params.head_rigid != null) {
    const hit = valid(params.head_rigid);
    if (hit) return hit;
  }
  for (const r of (S.status && S.status.rigids) || []) {
    const nm = String(r.name || "").toLowerCase();
    if (nm.indexOf("头") >= 0 || nm.indexOf("head") >= 0 || nm.indexOf("helmet") >= 0) {
      const hit = valid(r.id);
      if (hit) return hit;
    }
  }
  for (const id in rigids) {
    if (valid(id)) return id;
  }
  return null;
}

function nearestPose(buf, t) {
  if (!buf || !buf.length) return null;
  let lo = 0, hi = buf.length - 1;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (buf[mid].t < t) lo = mid + 1; else hi = mid;
  }
  let best = buf[lo];
  if (lo > 0 && Math.abs(buf[lo - 1].t - t) < Math.abs(best.t - t)) best = buf[lo - 1];
  return best;
}

/* 世界(mm) → 头环局部 → cam0 → cam_i → 480×300 像素 */
function drawProjectionOn(ctx, camIndex, rigids, hands, params) {
  ctx.clearRect(0, 0, 480, 300);
  const P = params || OV.params;
  if (!P || !P.handeye || !P.cameras) return;
  const cam = P.cameras[String(camIndex)];
  if (!cam || !cam.intrinsic || !cam.rot || !cam.trans) return;
  const hid = headRigidId(rigids, P);
  if (hid == null) return;
  const hr = rigids[hid];
  if (!hr || !hr.p || !hr.q) return;
  const T = P.handeye.T_cam0_head || [];
  if (T.length < 3) return;
  const Rhc = [
    [T[0][0], T[0][1], T[0][2]],
    [T[1][0], T[1][1], T[1][2]],
    [T[2][0], T[2][1], T[2][2]],
  ];
  const thc = [T[0][3] * 1000, T[1][3] * 1000, T[2][3] * 1000];
  const R = cam.rot, tr = cam.trans, it = cam.intrinsic;
  const qc = [-hr.q[0], -hr.q[1], -hr.q[2], hr.q[3]];
  const hp = hr.p;
  const project = (p) => {
    const d = [p[0] - hp[0], p[1] - hp[1], p[2] - hp[2]];
    const ph = qrot(qc, d);
    const p0 = [
      Rhc[0][0] * ph[0] + Rhc[0][1] * ph[1] + Rhc[0][2] * ph[2] + thc[0],
      Rhc[1][0] * ph[0] + Rhc[1][1] * ph[1] + Rhc[1][2] * ph[2] + thc[1],
      Rhc[2][0] * ph[0] + Rhc[2][1] * ph[1] + Rhc[2][2] * ph[2] + thc[2],
    ];
    const pi = [
      R[0] * p0[0] + R[1] * p0[1] + R[2] * p0[2] + tr[0],
      R[3] * p0[0] + R[4] * p0[1] + R[5] * p0[2] + tr[1],
      R[6] * p0[0] + R[7] * p0[1] + R[8] * p0[2] + tr[2],
    ];
    if (pi[2] <= 1e-6) return null;
    const dis = cam.distortion || {};
    const model = String(dis.model || "").toLowerCase();
    /* 鱼眼（Kannala-Brandt4）：θd = θ(1 + k1θ² + k2θ⁴ + k3θ⁶ + k4θ⁸) */
    if (model.indexOf("kannala") >= 0 || model.indexOf("fisheye") >= 0 || model.indexOf("kb") >= 0 || model.indexOf("equidistant") >= 0) {
      const r = Math.hypot(pi[0], pi[1]);
      const th = Math.atan2(r, pi[2]);
      const t2 = th * th;
      const td = th * (1 + (dis.k1 || 0) * t2 + (dis.k2 || 0) * t2 * t2 +
        (dis.k3 || 0) * Math.pow(t2, 3) + (dis.k4 || 0) * Math.pow(t2, 4));
      const s = r > 1e-9 ? td / r : 1;
      return [it.fx * pi[0] * s + it.cx, it.fy * pi[1] * s + it.cy];
    }
    /* 针孔 + Brown-Conrady（径向 k1..k3、切向 p1/p2） */
    let xn = pi[0] / pi[2], yn = pi[1] / pi[2];
    if (dis.k1 || dis.k2 || dis.k3 || dis.p1 || dis.p2) {
      const r2 = xn * xn + yn * yn;
      const rad = 1 + (dis.k1 || 0) * r2 + (dis.k2 || 0) * r2 * r2 +
        (dis.k3 || 0) * r2 * r2 * r2;
      const xd = xn * rad + 2 * (dis.p1 || 0) * xn * yn + (dis.p2 || 0) * (r2 + 2 * xn * xn);
      const yd = yn * rad + (dis.p1 || 0) * (r2 + 2 * yn * yn) + 2 * (dis.p2 || 0) * xn * yn;
      xn = xd; yn = yd;
    }
    return [it.fx * xn + it.cx, it.fy * yn + it.cy];
  };

  (hands || []).forEach((hd) => {
    const bones = (hd.bones || []).filter((b) => b && b.p);
    if (!bones.length) return;
    const nm = String(hd.name || "").toLowerCase();
    const color = (nm.indexOf("左") >= 0 || nm.indexOf("left") >= 0) ? "#35d07f"
      : (nm.indexOf("右") >= 0 || nm.indexOf("right") >= 0) ? "#4ea1ff" : "#fbbf24";
    const pts = bones.map((b) => project(b.p));
    const map = {}, groups = [];
    let wrist = -1;
    bones.forEach((b, i) => {
      const bn = String(b.name || "");
      if (wrist < 0 && (Number(b.id) === 0 ||
          /(lefthand|righthand|wrist|palm)$/i.test(bn))) {
        wrist = i;
      }
      const m = /^(.*?)(\d+)$/.exec(bn);
      if (!m) return;
      let g = map[m[1]];
      if (!g) { g = map[m[1]] = { uv: [], items: [] }; groups.push(g); }
      g.items.push({ i, n: Number(m[2]) });
    });
    if (wrist < 0) wrist = 0;   // 兜底：FZMotion 第 0 个骨骼即腕关节
    groups.forEach((g) => {
      g.items.sort((a, b) => a.n - b.n);
      g.uv = g.items.map((it2) => pts[it2.i]);
    });

    ctx.strokeStyle = color;
    ctx.lineWidth = 1.5;
    ctx.globalAlpha = 0.9;
    groups.forEach((g) => {
      let prev = null;
      g.uv.forEach((uv) => {
        if (uv && prev) {
          ctx.beginPath();
          ctx.moveTo(prev[0], prev[1]);
          ctx.lineTo(uv[0], uv[1]);
          ctx.stroke();
        }
        prev = uv;
      });
    });
    if (wrist >= 0 && pts[wrist]) {
      const w = pts[wrist];
      groups.forEach((g) => {
        const first = g.uv.find(Boolean);
        if (!first) return;
        ctx.beginPath();
        ctx.moveTo(w[0], w[1]);
        ctx.lineTo(first[0], first[1]);
        ctx.stroke();
      });
    }
    ctx.globalAlpha = 1;
    ctx.fillStyle = color;
    groups.forEach((g) => {
      g.uv.forEach((uv) => {
        if (!uv) return;
        ctx.beginPath();
        ctx.arc(uv[0], uv[1], 4 / 3, 0, Math.PI * 2);
        ctx.fill();
      });
    });
    if (wrist >= 0 && pts[wrist]) {
      ctx.beginPath();
      ctx.arc(pts[wrist][0], pts[wrist][1], 5.2 / 3, 0, Math.PI * 2);
      ctx.fill();
    }
  });
  // Project only the three measured Marker points, never a synthetic rigid origin/axes.
  for (const id in rigids) {
    const rb = rigids[id];
    if (!displayOnlyRigid(id, rb)) continue;
    const markers = rigidMarkerPoints(rb).map((point) => ({ slot: point.slot, uv: project(point.p) }))
      .filter((point) => point.uv && point.uv.every(Number.isFinite));
    if (!markers.length) continue;
    ctx.save();
    ctx.strokeStyle = "#ffb84a";
    ctx.fillStyle = "#ffb84a";
    ctx.font = "12px sans-serif";
    markers.forEach(({ slot, uv }) => {
      ctx.beginPath(); ctx.arc(uv[0], uv[1], 2, 0, Math.PI * 2); ctx.fill();
      ctx.fillText("P" + slot, uv[0] + 5, uv[1] - 5);
    });
    ctx.restore();
  }
}

function drawLiveOverlay(camIndex, host, t) {
  const c = S.cams[camIndex];
  if (!c || !c.octx) return;
  const P = OV.params;
  if (!P || !P.handeye || !P.cameras || !P.cameras[String(camIndex)]) {
    c.octx.clearRect(0, 0, 480, 300);
    const info = $("#cap-overlay-info");
    if (info) info.textContent = "投影等待标定参数就绪";
    const now = performance.now();
    if (!OV.liveRefreshing && now >= OV.liveRetryAt) {
      OV.liveRetryAt = now + 2000;
      OV.liveRefreshing = true;
      refreshOverlay().finally(() => { OV.liveRefreshing = false; });
    }
    return;
  }
  const sync = (S.rec && S.rec.state === "recording" && S.rec.timeSync) || P.time_sync;
  const off = sync ? -(Number(sync.timestamp_offset_ms) || 0) / 1000 : (Number(P.handeye.offset_ms) || 0) / 1000;
  /* 实时链路统一用主机接收时间（host）检索，避免相机与动捕各自的时间基准不同 */
  const base = Number(host);
  const pose = nearestPose(OV.buf, (isFinite(base) ? base : Number(t) || 0) + off);
  c.ov.style.display = "block";
  if (!pose) { c.octx.clearRect(0, 0, 480, 300); return; }
  drawProjectionOn(c.octx, camIndex, pose.rigids, pose.hands);
}

async function toggleCapOverlay(on) {
  OV.capOn = !!on;
  const info = $("#cap-overlay-info");
  if (!OV.capOn) {
    clearCaptureOverlays();
    if (info) info.textContent = "";
    return;
  }
  const p = await refreshOverlay();
  if (!p) {
    if (info) info.textContent = "投影参数加载失败，等待自动重试";
    return;
  }
  if (!p.handeye) {
    OV.capOn = false;
    $("#cap-overlay").checked = false;
    if (info) info.textContent = "未选用头眼标定";
    toast("未选用头眼标定，无法显示投影", true);
    return;
  }
  if (info) info.textContent = (p.handeye.name || p.handeye.id) + " · 时间戳补偿 " + fmtMs(p.time_sync ? p.time_sync.timestamp_offset_ms : -p.handeye.offset_ms);
}

/* ---- 设置页：头眼标定列表与导入 ---- */
async function loadHandeye() {
  try {
    const d = await API("/api/handeye");
    OV.list = d.items || [];
    OV.active = d.active;
    renderHandeye();
  } catch (e) {
    const box = $("#he-list");
    if (box) box.innerHTML = '<div class="empty">标定加载失败：' + esc(e.message) + "</div>";
  }
}

function renderHandeye() {
  const box = $("#he-list");
  if (!box) return;
  if (!OV.list.length) {
    box.innerHTML = '<div class="empty">尚无标定，请导入</div>';
    return;
  }
  box.innerHTML = OV.list.map((it) => {
    const sha = (it.source_sha256 || "").slice(0, 12) || "—";
    return '<div class="he-item' + (it.active ? " active" : "") + '">' +
      '<div class="he-main"><b>' + esc(it.name || it.id) + "</b>" +
      (it.active ? ' <span class="tag valid">当前</span>' : "") +
      '<div class="he-meta">' + esc(it.id) +
      " · SHA256 " + esc(sha) + "</div>" +
      '<div class="he-meta">创建 ' + esc(it.created_at || "—") + "</div></div>" +
      '<div class="he-ops"><button class="btn small' + (it.active ? "" : " primary") +
      '" onclick="selectHandeye(\'' + it.id + '\')"' + (it.active ? " disabled" : "") +
      '>选用</button><button class="btn small danger" onclick="deleteHandeye(\'' +
      it.id + "')\">删除</button></div></div>";
  }).join("");
}

async function selectHandeye(id) {
  try {
    await API("/api/handeye/select", { method: "POST", body: JSON.stringify({ id }) });
    toast("已选用标定");
    await loadHandeye();
    await refreshOverlay();
    if (OV.capOn) clearCaptureOverlays();
    if (OV.repOn) { OV.repGroups = {}; OV.repOrder = []; if (S.replay) seekNow(true); }
  } catch (e) { toast(e.message, true); }
}

async function deleteHandeye(id) {
  if (!confirm("确认删除标定 " + id + "？")) return;
  try {
    await API("/api/handeye/delete", { method: "POST", body: JSON.stringify({ id }) });
    toast("已删除标定");
    await loadHandeye();
    await refreshOverlay();
    clearCaptureOverlays();
    if (OV.repOn) { OV.repGroups = {}; OV.repOrder = []; clearReplayOverlays(); }
  } catch (e) { toast(e.message, true); }
}

function handeyeFilePicked(ev) {
  const file = ev.target.files && ev.target.files[0];
  if (!file) return;
  const reader = new FileReader();
  reader.onload = () => {
    $("#he-text").value = String(reader.result || "");
    if (!$("#he-name").value.trim()) {
      $("#he-name").value = file.name.replace(/\.json$/i, "");
    }
  };
  reader.readAsText(file);
}

async function importHandeye() {
  const text = $("#he-text").value.trim();
  if (!text) { toast("请选择文件或粘贴标定内容", true); return; }
  const btn = $("#btn-he-import");
  btn.disabled = true;
  try {
    await API("/api/handeye/import", {
      method: "POST",
      body: JSON.stringify({ name: $("#he-name").value.trim(), text, note: "", select: true }),
    });
    $("#he-text").value = "";
    $("#he-name").value = "";
    $("#he-file").value = "";
    toast("标定已导入并选用");
    await loadHandeye();
    await refreshOverlay();
    if (OV.capOn) clearCaptureOverlays();
    if (OV.repOn) { OV.repGroups = {}; OV.repOrder = []; if (S.replay) seekNow(true); }
  } catch (e) {
    toast(e.message, true);
  }
  btn.disabled = false;
}

/* ------------------------------------------------------------------ 动捕可视化 */
const MO = {
  rigids: {}, hands: [], frame: 0, at: 0, trails: {},
  yaw: 0.72, pitch: 0.26, zoom: 1,
  active: false, raf: 0, dpr: 1, w: 0, h: 0, drag: null,
  seq: 0, hzAt: 0, hz: 0,
};

const MO_COLORS = ["#22d3ee", "#f59e0b", "#a78bfa", "#34d399", "#fb7185", "#94a3b8"];

function onPose(m) {
  /* 头眼投影缓存：最近约 4 秒的位姿，按主机时间 host 检索（与相机消息同一基准） */
  const h = Number(m.host);
  const pt = isFinite(h) ? h : (Number(m.t) || 0);
  OV.buf.push({ t: pt, rigids: m.rigids || {}, hands: m.hands || [] });
  while (OV.buf.length > 1 && OV.buf[0].t < OV.buf[OV.buf.length - 1].t - 4) OV.buf.shift();
  if (OV.buf.length > 1200) OV.buf.splice(0, OV.buf.length - 1200);

  MO.rigids = m.rigids || {};
  MO.hands = m.hands || [];
  MO.frame = m.frame || 0;
  MO.at = performance.now();
  for (const id in MO.rigids) {
    const p = MO.rigids[id].p;
    if (!p) continue;
    const tr = MO.trails[id] || (MO.trails[id] = []);
    tr.push(p);
    if (tr.length > 360) tr.shift();  // 120Hz 下约 3 秒轨迹
  }
  // 统计实际收到的位姿消息频率
  MO.seq += 1;
  if (!MO.hzAt) MO.hzAt = MO.at;
  if (MO.at - MO.hzAt >= 1000) {
    MO.hz = Math.round(MO.seq * 1000 / (MO.at - MO.hzAt));
    MO.seq = 0;
    MO.hzAt = MO.at;
  }
  const n = Object.keys(MO.rigids).length;
  const empty = $("#mocap-empty");
  if (empty && (n || MO.hands.length)) empty.style.display = "none";
  // 位姿 120Hz 到达，但界面文字与列表按 10Hz 刷新即可
  if (MO.at - (MO.uiAt || 0) >= 100) {
    MO.uiAt = MO.at;
    const hz = $("#mocap-hz");
    if (hz) {
      hz.textContent = (MO.hz ? MO.hz + " Hz · " : "") + "帧 " + MO.frame +
        " · " + n + " 刚体" + (MO.hands.length ? " · " + MO.hands.length + " 手部" : "");
    }
    renderMocapList();
  }
}

function rigidRole(id) {
  const s = S.settings || {};
  if (String(s.head_rigid) === String(id)) return "头环";
  if (String(s.left_hand_rigid) === String(id)) return "左手";
  if (String(s.right_hand_rigid) === String(id)) return "右手";
  return "";
}

function rigidName(id) {
  const list = (S.status && S.status.rigids) || [];
  const hit = list.find((r) => String(r.id) === String(id));
  return hit && hit.name ? hit.name : "刚体 " + id;
}

function renderMocapList() {
  const box = $("#mocap-list");
  if (!box) return;
  const ids = Object.keys(MO.rigids);
  const hands = MO.hands || [];
  if (!ids.length && !hands.length) {
    box.innerHTML = '<div class="empty">未收到刚体或手部数据</div>';
    return;
  }
  const rows = ids.map((id, i) => {
    const rb = MO.rigids[id] || {};
    const p = rb.p || [0, 0, 0];
    const role = rigidRole(id);
    const helper = displayOnlyRigid(id, rb);
    const points = rigidMarkerPoints(rb);
    const diagnostics = rb.marker_diagnostics;
    const lost = rb.track === false || !rb.p;
    return '<div class="pose-row' + (lost ? " pose-lost" : "") + '">' +
      '<span class="pose-dot" style="background:' +
      (lost ? "#64748b" : MO_COLORS[i % MO_COLORS.length]) + '"></span>' +
      '<div class="pose-main"><b>' + esc(displayOnlyRigid(id, rb) ? "Triangle" : role || rigidName(id)) + "</b>" +
      '<span class="pose-sub">' + esc(rb.name || rigidName(id)) + (lost ? " · 丢失" : "") +
      (displayOnlyRigid(id, rb) ? " · ID " + esc(id) + " · 仅显示，不记录" : "") + "</span>" +
      (helper ? [1,2,3].map((slot) => {
        const point = points.find((item) => item.slot === slot);
        return '<span class="pose-sub">P' + slot + " (mm): " +
          (point ? point.p.map((v) => v.toFixed(1)).join(" / ") : "未收到点坐标") + "</span>";
      }).join("") : "") +
      (helper && !points.length && !lost ? '<span class="pose-sub">刚体跟踪正常，三个 Marker 未收到或未关联</span>' : "") +
      (helper && diagnostics && points.length < 3 ? '<span class="pose-sub">SDK Marker: ' +
        esc(diagnostics.raw_count) + " 个 · ID " + esc((diagnostics.raw_ids || []).join(" / ") || "无") +
        '</span><span class="pose-sub">关联: ' + esc(diagnostics.source) +
        " · 点字段: " + esc((diagnostics.marker_fields || []).join(", ")) +
        '</span><span class="pose-sub">刚体字段: ' + esc((diagnostics.rigid_fields || []).join(", ")) +
        " · 资产字段: " + esc((diagnostics.asset_fields || []).join(", ")) + "</span>" : "") + "</div>" +
      '<span class="pose-xyz">' + (helper ? points.length + "/3 点" :
        lost ? "—" : p.map((v) => Math.round(v)).join(" / ")) +
      "</span></div>";
  });
  hands.forEach((hd) => {
    const bones = hd.bones || [];
    const b0 = bones.find((b) => b.p);
    const angles = Object.keys(hd.hand_motors || {}).length ||
      Object.keys(hd.motors || {}).length;
    rows.push('<div class="pose-row' + (hd.track ? "" : " pose-lost") + '">' +
      '<span class="pose-dot" style="background:#fbbf24"></span>' +
      '<div class="pose-main"><b>' + esc(hd.name || ("手部 " + hd.id)) + "</b>" +
      '<span class="pose-sub">' + bones.length + " 骨骼 · " + angles + " 电机" +
      (hd.hand_type ? " · " + esc(hd.hand_type) : "") + "</span></div>" +
      '<span class="pose-xyz">' +
      (b0 ? b0.p.map((v) => Math.round(v)).join(" / ") : "—") + "</span></div>");
  });
  box.innerHTML = rows.join("");
}

function mocapResize() {
  const cv = $("#mocap-canvas");
  if (!cv) return;
  const stage = cv.parentElement;
  const dpr = window.devicePixelRatio || 1;
  MO.dpr = dpr;
  MO.w = stage.clientWidth;
  MO.h = stage.clientHeight;
  cv.width = Math.max(1, Math.round(MO.w * dpr));
  cv.height = Math.max(1, Math.round(MO.h * dpr));
  cv.style.width = MO.w + "px";
  cv.style.height = MO.h + "px";
}

function qrot(q, v) {
  const x = q[0] || 0, y = q[1] || 0, z = q[2] || 0, w = q[3] == null ? 1 : q[3];
  const tx = 2 * (y * v[2] - z * v[1]);
  const ty = 2 * (z * v[0] - x * v[2]);
  const tz = 2 * (x * v[1] - y * v[0]);
  return [
    v[0] + w * tx + (y * tz - z * ty),
    v[1] + w * ty + (z * tx - x * tz),
    v[2] + w * tz + (x * ty - y * tx),
  ];
}

function startMocapView() {
  MO.active = true;
  mocapResize();
  if (!MO.raf) MO.raf = requestAnimationFrame(mocapLoop);
}

function stopMocapView() {
  MO.active = false;
  if (MO.raf) cancelAnimationFrame(MO.raf);
  MO.raf = 0;
}

function mocapLoop() {
  MO.raf = 0;
  if (!MO.active) return;
  drawMocap();
  MO.raf = requestAnimationFrame(mocapLoop);
}

function labelForRigid(id) {
  return rigidRole(id) || rigidName(id);
}

/* 实时预览与回放共用的刚体 / 手部场景绘制 */
function drawPoseScene(ctx, w, h, dpr, view, rigids, trails, labelOf, hands) {
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);

  const items = [];
  for (const id in rigids) {
    const rb = rigids[id];
    if (rb && displayOnlyRigid(id, rb)) {
      const points = rigidMarkerPoints(rb);
      points.forEach((point) => items.push({
        id: id + ":marker:" + point.slot, p: point.p, track: true, marker: true,
        label: "P" + point.slot,
      }));
      if (!points.length && rb.p) items.push({ id, p: rb.p, track: rb.track !== false, marker: true,
        label: "Triangle (rigid pose, not Marker)" });
      continue;
    }
    if (rb && rb.p) items.push({ id, p: rb.p, q: rb.q, track: rb.track !== false });
  }
  /* 手部骨骼点（灵巧手 / 数据手套的关节位置） */
  const handPts = [];
  (hands || []).forEach((hd) => {
    (hd.bones || []).forEach((b) => {
      if (b.p) handPts.push({ hand: hd, b });
    });
  });
  if (!items.length && !handPts.length) return;

  let cx0 = 0, cy0 = 0, cz0 = 0, cnt = 0;
  items.forEach((it) => { cx0 += it.p[0]; cy0 += it.p[1]; cz0 += it.p[2]; cnt += 1; });
  handPts.forEach((hp) => { cx0 += hp.b.p[0]; cy0 += hp.b.p[1]; cz0 += hp.b.p[2]; cnt += 1; });
  cx0 /= cnt; cy0 /= cnt; cz0 /= cnt;
  let ext = 120;
  items.forEach((it) => {
    ext = Math.max(ext, Math.abs(it.p[0] - cx0), Math.abs(it.p[1] - cy0), Math.abs(it.p[2] - cz0));
  });
  handPts.forEach((hp) => {
    ext = Math.max(ext, Math.abs(hp.b.p[0] - cx0), Math.abs(hp.b.p[1] - cy0),
      Math.abs(hp.b.p[2] - cz0));
  });

  const scale = Math.min(w, h) * 0.30 / ext * view.zoom;
  const ox = w * 0.5, oy = h * 0.55;
  const cy = Math.cos(view.yaw), sy = Math.sin(view.yaw);
  const cp = Math.cos(view.pitch), sp = Math.sin(view.pitch);
  const proj = (p) => {
    const x = p[0] - cx0, y = p[1] - cy0, z = p[2] - cz0;
    const x1 = x * cy + z * sy;
    const z1 = -x * sy + z * cy;
    const y1 = y * cp - z1 * sp;
    return [ox + x1 * scale, oy - y1 * scale, y * sp + z1 * cp];
  };

  /* 世界坐标 XY 平面（y = 0）网格：位置与范围固定，不随刚体/手部内容移动 */
  const floorY = 0;
  const half = 1500;
  const step = 250;
  ctx.strokeStyle = "rgba(130,150,170,.13)";
  ctx.lineWidth = 1;
  for (let g = -half; g <= half; g += step) {
    const a = proj([g, floorY, -half]);
    const b = proj([g, floorY, half]);
    ctx.beginPath(); ctx.moveTo(a[0], a[1]); ctx.lineTo(b[0], b[1]); ctx.stroke();
    const c = proj([-half, floorY, g]);
    const d = proj([half, floorY, g]);
    ctx.beginPath(); ctx.moveTo(c[0], c[1]); ctx.lineTo(d[0], d[1]); ctx.stroke();
  }

  /* 轨迹 */
  items.forEach((it, i) => {
    const tr = trails[it.id] || [];
    if (tr.length < 2) return;
    ctx.strokeStyle = MO_COLORS[i % MO_COLORS.length];
    ctx.globalAlpha = 0.35;
    ctx.lineWidth = 1.5;
    ctx.beginPath();
    tr.forEach((p, k) => {
      const s = proj(p);
      if (k === 0) ctx.moveTo(s[0], s[1]); else ctx.lineTo(s[0], s[1]);
    });
    ctx.stroke();
    ctx.globalAlpha = 1;
  });

  /* 刚体坐标系 */
  const axisLen = Math.max(90, ext * 0.4);
  const axes = [[axisLen, 0, 0, "#ef4444"], [0, axisLen, 0, "#22c55e"], [0, 0, axisLen, "#3b82f6"]];
  items.forEach((it, i) => {
    const o = proj(it.p);
    const color = it.track ? MO_COLORS[i % MO_COLORS.length] : "#64748b";
    if (it.track && !it.marker) {
      axes.forEach((ax) => {
        const v = qrot(it.q || [0, 0, 0, 1], [ax[0], ax[1], ax[2]]);
        const e = proj([it.p[0] + v[0], it.p[1] + v[1], it.p[2] + v[2]]);
        ctx.strokeStyle = ax[3];
        ctx.lineWidth = 2;
        ctx.beginPath(); ctx.moveTo(o[0], o[1]); ctx.lineTo(e[0], e[1]); ctx.stroke();
      });
    }
    ctx.fillStyle = color;
    const r = it.marker ? 2 : 4;
    ctx.beginPath(); ctx.arc(o[0], o[1], r, 0, Math.PI * 2); ctx.fill();
    ctx.fillStyle = "#dbe7f3";
    ctx.font = "11px Segoe UI, Microsoft YaHei, sans-serif";
    ctx.fillText(it.label || labelOf(it.id), o[0] + 8, o[1] - 8);
  });

  /* 手部骨骼：按手指链（名称去掉末尾序号）连线，关节画点，整只手只标一次名称 */
  (hands || []).forEach((hd) => {
    const color = hd.track === false ? "#64748b" : "#fbbf24";
    const chains = {};
    (hd.bones || []).forEach((b) => {
      if (!b.p) return;
      const m = /^(.*?)(\d+)$/.exec(b.name || "");
      const chain = m ? m[1] : (b.name || "chain");
      (chains[chain] || (chains[chain] = [])).push(b);
    });
    Object.keys(chains).forEach((name) => {
      const list = chains[name];
      if (list.length < 2) return;
      ctx.strokeStyle = color;
      ctx.globalAlpha = 0.75;
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      list.forEach((b, i) => {
        const s = proj(b.p);
        if (i === 0) ctx.moveTo(s[0], s[1]); else ctx.lineTo(s[0], s[1]);
      });
      ctx.stroke();
      ctx.globalAlpha = 1;
    });
    (hd.bones || []).forEach((b) => {
      if (!b.p) return;
      const s = proj(b.p);
      ctx.fillStyle = color;
      ctx.beginPath(); ctx.arc(s[0], s[1], 2.2, 0, Math.PI * 2); ctx.fill();
    });
    const first = (hd.bones || []).find((b) => b.p);
    if (first) {
      const s = proj(first.p);
      ctx.fillStyle = color;
      ctx.font = "11px Segoe UI, Microsoft YaHei, sans-serif";
      ctx.fillText(hd.name || ("手部 " + hd.id), s[0] + 8, s[1] - 8);
    }
  });
}

function drawMocap() {
  const cv = $("#mocap-canvas");
  if (!cv || !MO.w) return;
  const ctx = cv.getContext("2d");
  const stale = performance.now() - MO.at > 1500;
  const hasPose = MO.hands.length ||
    Object.keys(MO.rigids).some((id) => MO.rigids[id] && MO.rigids[id].p);
  const empty = $("#mocap-empty");
  if (empty) empty.style.display = (stale || !hasPose) ? "" : "none";
  ctx.setTransform(MO.dpr, 0, 0, MO.dpr, 0, 0);
  ctx.clearRect(0, 0, MO.w, MO.h);
  if (stale || !hasPose) return;
  drawPoseScene(ctx, MO.w, MO.h, MO.dpr, MO, MO.rigids, MO.trails, labelForRigid, MO.hands);
}

function bindMocapUI() {
  const cv = $("#mocap-canvas");
  if (!cv) return;
  cv.addEventListener("pointerdown", (e) => {
    MO.drag = { x: e.clientX, y: e.clientY };
    if (cv.setPointerCapture) cv.setPointerCapture(e.pointerId);
  });
  cv.addEventListener("pointermove", (e) => {
    if (!MO.drag) return;
    MO.yaw += (e.clientX - MO.drag.x) * 0.008;
    MO.pitch = Math.max(-1.4, Math.min(1.4, MO.pitch + (e.clientY - MO.drag.y) * 0.006));
    MO.drag = { x: e.clientX, y: e.clientY };
  });
  const up = () => { MO.drag = null; };
  cv.addEventListener("pointerup", up);
  cv.addEventListener("pointercancel", up);
  cv.addEventListener("wheel", (e) => {
    e.preventDefault();
    MO.zoom = Math.max(0.3, Math.min(4, MO.zoom * Math.exp(-e.deltaY * 0.001)));
  }, { passive: false });
  $("#mocap-reset").addEventListener("click", () => {
    MO.yaw = 0.72; MO.pitch = 0.26; MO.zoom = 1;
  });
  window.addEventListener("resize", () => { if (MO.active) mocapResize(); });
}

/* ------------------------------------------------------------------ 采集控制 */
function fillCaptureDefaults() {
  $("#cap-operator").value = S.settings.operator || "";
  $("#cap-device").value = S.settings.device_id || "";
}

function currentTask() {
  const id = $("#cap-task").value;
  return S.tasks.find((t) => t.id === id) || null;
}

/* 面板里只展示现场需要的信息：任务要求、单次目标、整体进度 */
function renderTaskBrief(elapsed) {
  const box = $("#task-brief");
  if (!box) return;
  const t = currentTask();
  if (!t) {
    box.innerHTML = '<span class="empty">未选择采集任务</span>';
    return;
  }
  const p = t.progress || { episodes: 0, target: 0 };
  const target = Number(t.duration_per_session) || 0;
  const now = Number(elapsed) || 0;
  box.innerHTML =
    "<b>" + esc(t.name) + "</b>" +
    (target ? ' <span class="brief-sub">本次 ' + fmtT(now) + " / " + fmtT(target) + "</span>" : "") +
    (t.description ? '<div class="brief-sub">动作：' + esc(t.description) + "</div>" : "") +
    '<div class="brief-sub">本地有效数据 ' + p.episodes + '/' + p.target + ' 条</div>';
}

function bindUI() {
  $$(".nav-item").forEach((b) => b.addEventListener("click", () => goto(b.dataset.page)));
  $("#btn-start").addEventListener("click", startRecording);
  $("#btn-stop").addEventListener("click", stopRecording);
  $("#btn-reconnect").addEventListener("click", reconnectDevices);
  $("#cap-task").addEventListener("change", () => {
    $("#btn-start").disabled = !$("#cap-task").value || S.rec.state !== "idle";
    renderTaskBrief(0);
  });
  $("#btn-new-task").addEventListener("click", () => openTaskForm());
  $("#btn-refresh-data").addEventListener("click", loadEpisodes);
  $("#btn-upload-all").addEventListener("click", uploadAll);
  $("#btn-start-upload").addEventListener("click", startUploads);
  $("#btn-pause-upload").addEventListener("click", pauseUploads);
  ["#f-task", "#f-operator", "#f-date", "#f-device", "#f-quality", "#f-review"]
    .forEach((s) => $(s).addEventListener("change", loadEpisodes));
  $("#btn-save-settings").addEventListener("click", saveSettings);
  $("#cap-overlay").addEventListener("change", (e) => toggleCapOverlay(e.target.checked));
  $("#btn-he-import").addEventListener("click", importHandeye);
  $("#he-file").addEventListener("change", handeyeFilePicked);
  bindMocapUI();
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") closeModal();
  });
}

async function startRecording() {
  const taskId = $("#cap-task").value;
  if (!taskId) { toast("请先选择已审批的采集任务", true); return; }
  try {
    await API("/api/record/start", {
      method: "POST",
      body: JSON.stringify({
        task_id: taskId,
        operator: $("#cap-operator").value.trim(),
        subject: $("#cap-subject").value.trim(),
        device: $("#cap-device").value.trim(),
      }),
    });
    toast("开始录制");
    loadTasks();
  } catch (e) { toast(e.message, true); }
}

async function recordAction(action) {
  try {
    await API("/api/record/" + action, { method: "POST", body: "{}" });
    toast(action === "pause" ? "已暂停" : "继续录制");
  } catch (e) { toast(e.message, true); }
}

async function stopRecording() {
  try {
    const r = await API("/api/record/stop", { method: "POST", body: "{}" });
    showResult(r);
    loadTasks();
    loadEpisodes();
  } catch (e) { toast(e.message, true); }
}

/* 重新建立头环与动捕的数据通信连接 */
async function reconnectDevices() {
  const btn = $("#btn-reconnect");
  if (btn.dataset.busy) return;
  btn.dataset.busy = "1";
  btn.disabled = true;
  const label = btn.textContent;
  btn.textContent = "重连中…";
  try {
    await API("/api/reconnect", { method: "POST", body: "{}" });
    toast("已发起重连，正在重新建立头环与动捕连接");
  } catch (e) {
    toast("重连失败：" + e.message, true);
  }
  setTimeout(() => {
    delete btn.dataset.busy;
    btn.textContent = label;
    btn.disabled = S.rec.state !== "idle";
  }, 5000);
}

function showResult(r) {
  const q = { pass: ["通过", "pass"], warn: ["警告", "warn"], fail: ["不通过", "fail"],
    error: ["处理异常", "fail"], pending: ["后台处理中", "warn"] }[r.quality_status] || ["未检查", ""];
  openModal(
    '<div class="modal-head"><h2>录制完成</h2>' +
    '<button class="icon-btn" onclick="closeModal()">×</button></div>' +
    '<div class="modal-body"><dl class="detail-kv">' +
    "<dt>Episode</dt><dd class=\"mono\">" + esc((r.job_name || "") + "/" + (r.episode_id || "")) + "</dd>" +
    "<dt>时长</dt><dd>" + fmtDur(r.duration) + "</dd>" +
    "<dt>质检</dt><dd><span class=\"tag " + q[1] + "\">" + q[0] + "</span></dd>" +
    "</dl><p class=\"tip\">原始数据已保存。</p></div>" +
    '<div class="modal-foot"><button class="btn" onclick="closeModal()">关闭</button>' +
    '<button class="btn primary" onclick="closeModal();goto(\'data\')">查看数据</button></div>');
}

/* ------------------------------------------------------------------ 任务 */
const TASK_STATUS = {
  pending: "待审批", approved: "已通过", recording: "采集中",
  paused: "已暂停", completed: "已完成", rejected: "已驳回",
};

async function loadTasks() {
  try {
    const d = await API("/api/tasks");
    S.tasks = d.tasks || [];
    renderTasks();
    renderTaskOptions();
    renderTaskFilter();
  } catch (e) { toast("任务加载失败：" + e.message, true); }
}

function renderTaskOptions() {
  const sel = $("#cap-task");
  const keep = sel.value;
  const items = S.tasks.filter((t) => ["approved", "paused", "recording"].includes(t.status));
  sel.innerHTML = '<option value="">选择任务…</option>' + items.map((t) =>
    '<option value="' + esc(t.id) + '">' + esc(t.id + " · " + t.name) + "</option>").join("");
  if (items.some((t) => t.id === keep)) sel.value = keep;
  else if (items.length === 1) sel.value = items[0].id;
  $("#btn-start").disabled = !sel.value || S.rec.state !== "idle";
  renderTaskBrief(0);
}

function renderTaskFilter() {
  const sel = $("#f-task");
  const keep = sel.value;
  sel.innerHTML = '<option value="">全部任务</option>' + S.tasks.map((t) =>
    '<option value="' + esc(t.id) + '">' + esc(t.id + " · " + t.name) + "</option>").join("");
  if (S.tasks.some((t) => t.id === keep)) sel.value = keep;
}

function renderTasks() {
  const box = $("#task-list");
  if (!S.tasks.length) {
    box.innerHTML = '<div class="empty">还没有任务，点击右上角「新建任务」创建。</div>';
    return;
  }
  box.innerHTML = S.tasks.map((t) => {
    const p = t.progress || { episodes: 0, target: 0 };
    const pct = p.target > 0 ? Math.min(100, (p.episodes / p.target) * 100) : 0;
    const ops = [];
    if (t.status === "pending") {
      ops.push('<button class="btn small primary" onclick="taskStatus(\'' + t.id + "','approved')\">通过</button>");
      ops.push('<button class="btn small" onclick="taskStatus(\'' + t.id + "','rejected')\">驳回</button>");
    } else if (t.status === "approved") {
      ops.push('<button class="btn small primary" onclick="pickTask(\'' + t.id + "')\">开始采集</button>");
      ops.push('<button class="btn small" onclick="taskStatus(\'' + t.id + "','completed')\">标记完成</button>");
    } else if (t.status === "recording" || t.status === "paused") {
      ops.push('<button class="btn small" onclick="pickTask(\'' + t.id + "')\">查看采集</button>");
    }
    return '<div class="task"><div><h3>' + esc(t.name) +
      '<span class="chip ' + esc(t.status) + '">' + (TASK_STATUS[t.status] || t.status) + "</span></h3>" +
      '<div class="meta">' + esc(t.id) +
      (t.scene ? " · 场景 " + esc(t.scene) : "") +
      " · 单次 " + (t.duration_per_session || 0) + "s · 本地有效数据 " +
      p.episodes + "/" + p.target + " 条" +
      (t.creator ? " · 创建 " + esc(t.creator) : "") +
      (t.approver ? " · 审批 " + esc(t.approver) : "") + "</div>" +
      (t.description ? '<div class="meta">动作：' + esc(t.description) + "</div>" : "") +
      (t.notes ? '<div class="meta">注意：' + esc(t.notes) + "</div>" : "") +
      '<div class="progress"><i style="width:' + pct.toFixed(1) + '%"></i></div></div>' +
      '<div class="ops">' +
      '<button class="btn small" onclick="openTaskForm(\'' + t.id + "')\">修改</button>" +
      ops.join("") + "</div></div>";
  }).join("");
}

async function taskStatus(id, status) {
  const actor = S.settings.operator || "管理员";
  try {
    await API("/api/tasks/" + id + "/status", {
      method: "POST", body: JSON.stringify({ status, actor }),
    });
    toast("任务已更新");
    loadTasks();
  } catch (e) { toast(e.message, true); }
}

function pickTask(id) {
  goto("capture");
  $("#cap-task").value = id;
  $("#btn-start").disabled = S.rec.state !== "idle";
  renderTaskBrief(0);
}

function openTaskForm(taskId) {
  const t = taskId ? S.tasks.find((x) => x.id === taskId) : null;
  const v = (k, d) => (t && t[k] != null ? t[k] : d);
  openModal(
    '<div class="modal-head"><h2>' + (t ? "修改采集任务 · " + esc(t.id) : "新建采集任务") + "</h2>" +
    '<button class="icon-btn" onclick="closeModal()">×</button></div>' +
    '<div class="modal-body"><div class="form-grid">' +
    '<label class="full">任务名称<input id="t-name" placeholder="例如：双手拧瓶盖" value="' +
    esc(v("name", "")) + '"></label>' +
    '<label class="full">动作要求<textarea id="t-desc" rows="2" placeholder="描述受试者需要完成的动作">' +
    esc(v("description", "")) + "</textarea></label>" +
    '<label>采集场景<input id="t-scene" placeholder="桌面 / 厨房 / 工具台" value="' +
    esc(v("scene", "")) + '"></label>' +
    '<label>出镜要求<select id="t-hand">' +
    ["both:双手出镜", "right:右手出镜", "left:左手出镜", "any:不限制"].map((s) => {
      const kv = s.split(":");
      return '<option value="' + kv[0] + '"' + (v("hand_requirement", "both") === kv[0] ? " selected" : "") +
        ">" + kv[1] + "</option>";
    }).join("") + "</select></label>" +
    '<label>遮挡要求<input id="t-occl" placeholder="例如：手部不得被遮挡" value="' +
    esc(v("occlusion", "")) + '"></label>' +
    '<label>单次采集时长（秒）<input id="t-duration" type="number" min="1" value="' +
    esc(v("duration_per_session", 60)) + '"></label>' +
    '<label>目标数据量（条）<input id="t-target" type="number" min="1" step="1" value="' +
    esc(v("target_count", 100)) + '"></label>' +
    (t ? "" : '<label>创建人<input id="t-creator"></label>') +
    '<label class="full">注意事项<textarea id="t-notes" rows="2">' + esc(v("notes", "")) +
    "</textarea></label>" +
    "</div></div>" +
    '<div class="modal-foot"><button class="btn" onclick="closeModal()">取消</button>' +
    '<button class="btn primary" onclick="saveTask(\'' + (t ? t.id : "") + "')\">" +
    (t ? "保存" : "创建") + "</button></div>");
  const creator = $("#t-creator");
  if (creator) creator.value = S.settings.operator || "";
}

async function saveTask(editId) {
  const payload = {
    name: $("#t-name").value.trim(),
    description: $("#t-desc").value.trim(),
    scene: $("#t-scene").value.trim(),
    hand_requirement: $("#t-hand").value,
    occlusion: $("#t-occl").value.trim(),
    duration_per_session: Number($("#t-duration").value) || 0,
    target_count: Number($("#t-target").value),
    notes: $("#t-notes").value.trim(),
  };
  if ($("#t-creator")) payload.creator = $("#t-creator").value.trim();
  if (!payload.name) { toast("请填写任务名称", true); return; }
  if (!Number.isInteger(payload.target_count) || payload.target_count < 1) { toast("目标数据量必须为正整数", true); return; }
  try {
    if (editId) {
      await API("/api/tasks/" + editId, { method: "POST", body: JSON.stringify(payload) });
    } else {
      await API("/api/tasks", { method: "POST", body: JSON.stringify(payload) });
    }
    closeModal();
    toast(editId ? "任务已保存" : "任务已创建，待审批");
    loadTasks();
  } catch (e) { toast(e.message, true); }
}

/* ------------------------------------------------------------------ 数据 */
async function loadEpisodes() {
  const q = new URLSearchParams();
  const map = { "#f-task": "task_id", "#f-operator": "operator", "#f-date": "date",
    "#f-device": "device", "#f-quality": "quality", "#f-review": "review" };
  Object.keys(map).forEach((sel) => {
    const v = $(sel).value.trim();
    if (v) q.set(map[sel], v);
  });
  try {
    const d = await API("/api/episodes?" + q.toString());
    S.sessions = d.episodes || [];
    if (d.upload_control) {
      const u = d.upload_control;
      $("#upload-control-status").textContent = u.paused
        ? (u.active ? "暂停中：等待当前文件完成" : "上传已暂停") : "上传已开启";
      $("#btn-pause-upload").disabled = u.paused;
    }
    renderSessions();
  } catch (e) { toast("数据加载失败：" + e.message, true); }
}

function renderSessions() {
  const tbody = $("#session-rows");
  $("#session-empty").classList.toggle("hidden", S.sessions.length > 0);
  const qtag = { pass: ["通过", "pass"], warn: ["警告", "warn"], fail: ["不通过", "fail"], pending: ["处理中", "warn"] };
  const rtag = { unchecked: ["未检查", ""], valid: ["有效", "valid"],
    invalid: ["无效", "invalid"], redo: ["需重采", "redo"] };
  const ptag = { queued: ["排队中", ""], running: ["进行中…", "warn"],
    completed: ["已完成", "pass"], failed: ["失败", "fail"] };
  const utag = { paused: ["已暂停", ""], queued: ["排队中", ""], running: ["上传中…", "warn"],
    completed: ["已上传", "pass"], needs_upload: ["已修改，待重新上传", "warn"], failed: ["失败", "fail"], disabled: ["未启用", ""] };
  tbody.innerHTML = S.sessions.map((s) => {
    const q = qtag[s.quality_status] || ["—", ""];
    const r = rtag[s.review_status] || rtag.unchecked;
    const p = s.processing_state ? (ptag[s.processing_state] || [s.processing_state, ""]) : ["—", ""];
    let u = ["—", ""];
    if (s.upload_state) {
      u = utag[s.upload_state] || [s.upload_state, ""];
      if (s.upload_priority && (s.upload_state === "queued" || s.upload_state === "paused")) {
        u = ["优先排队", "warn"];
      }
      if (s.upload_state === "running" && s.upload_total) {
        u = [u[0] + " " + s.upload_done + "/" + s.upload_total, u[1]];
      }
    }
    const job = s.job_name || "";
    const eid = s.episode_id || "";
    const taskDisplay = s.task_name ? (s.task_name + (job && job !== s.task_name ? " · " + job : "")) : (job || "—");
    return "<tr><td>" + esc(taskDisplay) + "</td>" +
      "<td class=\"mono\">" + esc(eid) + (s.session_uuid ? "<span class=\"uuid-suffix\" title=\"session_uuid\"> · " + esc(s.session_uuid.slice(0, 8)) + "</span>" : "") + "</td>" +
      "<td>" + esc(s.operator_id || "—") + "</td>" +
      "<td class=\"mono\">" + esc(s.start_time || "—") + "</td>" +
      "<td>" + fmtT(s.duration) + "</td>" +
      '<td><span class="tag ' + q[1] + '">' + q[0] + "</span></td>" +
      '<td><span class="tag ' + p[1] + '" title="' + esc(s.processing_error || "") + '">' + p[0] + "</span></td>" +
      '<td><span class="tag ' + u[1] + '" title="' + esc(s.upload_error || "") + '">' + u[0] + "</span></td>" +
      '<td><span class="tag ' + r[1] + '">' + r[0] + "</span></td>" +
      '<td><button class="btn small" onclick="openSession(\'' + job + "','" + eid + "')\">查看</button> " +
      ((s.processing_state === "finished" || s.processing_state === "completed" || s.processing_state === "quality_only") && s.upload_state !== "completed" && s.upload_state !== "running" && s.upload_state !== "queued"
        ? '<button class="btn small primary" onclick="uploadSession(\'' + job + "','" + eid + "')\">加入上传队列</button> " : "") +
      ((s.processing_state === "finished" || s.processing_state === "completed" || s.processing_state === "quality_only") && s.upload_state !== "completed" && s.upload_state !== "running"
        ? '<button class="btn small" onclick="priorityUploadSession(\'' + job + "','" + eid + "',this)\">优先上传</button> " : "") +
      '<button class="btn small danger" onclick="deleteSession(\'' + job + "','" + eid + "')\">删除</button></td></tr>";
  }).join("");
  // 有后处理或上传在进行时，每 2 秒自动刷新
  const busy = S.sessions.some((s) =>
    s.processing_state === "queued" || s.processing_state === "running" ||
    s.upload_state === "queued" || s.upload_state === "running");
  if (busy && !_sessionPolling) {
    _sessionPolling = setInterval(() => {
      if ($("#page-data").classList.contains("active")) loadEpisodes();
      else { clearInterval(_sessionPolling); _sessionPolling = null; }
    }, 2000);
  } else if (!busy && _sessionPolling) {
    clearInterval(_sessionPolling);
    _sessionPolling = null;
  }
}

let _sessionPolling = null;

async function uploadSession(job, eid) {
  try {
    const r = await API("/api/episodes/" + job + "/" + eid + "/upload", { method: "POST", body: "{}" });
    toast("已加入上传队列：" + job + " / " + eid);
    loadEpisodes();
  } catch (e) { toast(e.message, true); }
}

async function priorityUploadSession(job, eid, button) {
  if (button) button.disabled = true;
  try {
    const result = await API("/api/episodes/" + job + "/" + eid + "/upload-priority", {method:"POST", body:"{}"});
    toast(result.state === "disabled" ? "未启用 TOS 上传" : result.state === "running" ? "该数据已在上传中" : result.state === "completed" ? "该数据已上传完成" : "已优先加入队列；上传暂停时需点击“开始上传”");
    await loadEpisodes();
  } catch (e) { toast(e.message, true); }
  finally { if (button) button.disabled = false; }
}

async function setUploadPaused(paused) {
  try {
    return await API("/api/uploads/control", {
      method: "POST", body: JSON.stringify({paused}),
    });
  } catch (e) {
    if (/未知接口|HTTP 404/.test(e.message)) {
      throw new Error("后台尚未加载上传控制接口：请 git pull 后重新运行启动.bat，再按 Ctrl+F5 刷新（不要在录制中重启）");
    }
    throw e;
  }
}

async function uploadAll() {
  const button = $("#btn-upload-all");
  button.disabled = true;
  try {
    const r = await API("/api/episodes/upload-all", { method: "POST", body: "{}" });
    toast("全部上传已开启：" + r.triggered + " 条加入队列，" + r.skipped + " 条已完成" +
      (r.errors.length ? "，" + r.errors.length + " 条入队失败" : ""), r.errors.length > 0);
    loadEpisodes();
  } catch (e) { toast(e.message, true); }
  finally { button.disabled = false; }
}

async function startUploads() {
  try {
    await setUploadPaused(false);
    toast("上传已开启，继续处理已有上传队列");
    loadEpisodes();
  } catch (e) { toast(e.message, true); }
}

async function pauseUploads() {
  try {
    await setUploadPaused(true);
    toast("已请求暂停上传，正在传输的文件完成后停止");
    loadEpisodes();
  } catch (e) { toast(e.message, true); }
}

async function exportSession(job, eid) {
  try {
    const r = await API("/api/episodes/" + job + "/" + eid + "/export", { method: "POST", body: "{}" });
    toast("已导出：" + r.file);
  } catch (e) { toast(e.message, true); }
}

async function exportDelivery(job, eid) {
  try {
    let r = await API("/api/episodes/" + job + "/" + eid + "/delivery", { method: "POST", body: "{}" });
    toast("交付后处理已排队，可继续采集");
    while (r.state === "queued" || r.state === "running") {
      await new Promise(resolve => setTimeout(resolve, 2000));
      r = await API("/api/episodes/" + job + "/" + eid + "/delivery");
    }
    if (r.state === "failed") throw new Error(r.error || "后处理失败");
    if (r.delivery_error) throw new Error(r.delivery_error);
    if (r.state !== "completed") throw new Error("无法确认后处理完成，请查看状态");
    toast("后处理完成：" + (r.output || "仅质检") + (r.warnings && r.warnings.length ? "（有待核验项）" : ""));
    loadEpisodes();
  } catch (e) { toast(e.message, true); }
}

async function openSessionFolder(job, eid) {
  try {
    await API("/api/episodes/" + job + "/" + eid + "/open-folder", { method: "POST", body: "{}" });
    toast("已在资源管理器中打开");
  } catch (e) { toast(e.message, true); }
}

async function deleteSession(job, eid) {
  if (!confirm("确认删除 " + job + "/" + eid + "？该 Episode 的视频、动捕与质检数据会从本地磁盘删除，且不可恢复。")) return;
  try {
    await API("/api/episodes/" + job + "/" + eid + "/delete", { method: "POST", body: "{}" });
    toast("已删除 " + job + "/" + eid);
    loadEpisodes();
    loadTasks();
  } catch (e) { toast(e.message, true); }
}

/* ------------------------------------------------------------------ 回放 */
/* 回放中的刚体视图：数据来自 Episode 内 120Hz 原始动捕帧 */
const RP = { rigids: {}, hands: [], trails: {}, yaw: 0.72, pitch: 0.26, zoom: 1,
  frame: 0, at: 0, drag: null };

function onReplayPose(m) {
  const rp = S.replay;
  if (!rp || m.episode_id !== rp.eid || m.job_name !== rp.job || m.request_id !== rp.pending || rp.forceSeek) return;
  // Receipt is not presentation: per-camera poses are painted with decoded frames.
}

function applyReplayPose(m) {
  RP.rigids = m.rigids || {};
  RP.hands = m.hands || [];
  RP.frame = m.frame || 0;
  RP.at = performance.now();
  for (const id in RP.rigids) {
    const p = RP.rigids[id].p;
    if (!p) continue;
    const tr = RP.trails[id] || (RP.trails[id] = []);
    tr.push(p);
    if (tr.length > 120) tr.shift();
  }
  const n = Object.keys(RP.rigids).length;
  const tag = $("#rp-mocap-t");
  if (tag) {
    tag.textContent = (n || RP.hands.length)
      ? ("帧 " + RP.frame + " · " + n + " 刚体" +
         (RP.hands.length ? " · " + RP.hands.length + " 手部" : ""))
      : "无刚体/手部数据";
  }
  const empty = $("#rp-mocap-empty");
  if (empty) empty.style.display = (n || RP.hands.length) ? "none" : "";
}

function paintReplayMocap() {
  const cv = $("#rp-mocap-canvas");
  if (!cv) return;
  const dpr = window.devicePixelRatio || 1;
  const w = cv.clientWidth, h = cv.clientHeight;
  if (!w || !h) return;
  if (cv.width !== Math.round(w * dpr) || cv.height !== Math.round(h * dpr)) {
    cv.width = Math.round(w * dpr);
    cv.height = Math.round(h * dpr);
  }
  const ctx = cv.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);
  if (!Object.keys(RP.rigids).length && !RP.hands.length) return;  // 暂停时保留上一帧画面
  drawPoseScene(ctx, w, h, dpr, RP, RP.rigids, RP.trails, labelForRigid, RP.hands);
}

async function openSession(job, eid) {
  let detail, timeline;
  try {
    detail = await API("/api/episodes/" + job + "/" + eid);
    timeline = await API("/api/episodes/" + job + "/" + eid + "/timeline");
  } catch (e) { toast(e.message, true); return; }

  const meta = detail.metadata || {};
  const q = detail.quality || { items: [], overall: "" };
  const sync = detail.sync;
  const qmap = { pass: ["通过", "pass"], warn: ["警告", "warn"], fail: ["不通过", "fail"],
    skip: ["跳过", ""] };

  openModal(
    '<div class="modal-head"><h2>' + esc(job + "/" + eid) + " · " + esc(meta.task_name || "") + "</h2>" +
    '<button class="icon-btn" onclick="closeReplay()">×</button></div>' +
    '<div class="modal-body"><div class="replay-layout"><div>' +
    '<div class="cam-tools"><label class="chk"><input type="checkbox" id="rp-overlay"> ' +
    '显示手部投影</label><select id="rp-he" title="回放对比标定">' +
    '<option value="">本 Episode 标定</option></select>' +
    '<label for="rp-view">显示</label><select id="rp-view" aria-label="回放相机显示模式">' +
    '<option value="all" selected>四路视频</option>' +
    [0, 1, 2, 3].map(i => '<option value="' + i + '">仅 CAM ' + i + '</option>').join('') + '</select>' +
    '<span id="rp-overlay-info" class="hint"></span></div>' +
    '<div class="replay-grid">' +
    [0, 1, 2, 3].map((i) => '<div class="replay-cam" data-replay-camera="' + i + '"><canvas data-rc="' + i + '"></canvas>' +
      '<canvas class="cam-overlay" data-rov="' + i + '" width="480" height="300"></canvas>' +
      '<span class="cam-label" data-projection-label="' + i + '">CAM ' + i + "</span></div>").join("") +
    "</div>" +
    '<div class="replay-bar"><button class="btn small" id="rp-play">播放</button>' +
    '<input id="rp-range" type="range" min="0" max="1000" value="0">' +
    '<span class="replay-time" id="rp-time">00:00 / ' + fmtT(meta.duration) + "</span>" +
    '<span class="replay-status" id="rp-status" role="status"></span>' +
    '<select id="rp-speed" style="padding:4px 6px"><option value="0.5">0.5×</option>' +
    '<option value="1" selected>1×</option><option value="2">2×</option></select></div>' +
    '<div class="replay-alignment"><span>本次动捕时间戳补偿</span>' +
    '<button class="btn small" id="rp-offset-minus">−15 ms</button>' +
    '<input id="rp-offset" aria-label="动捕时间戳补偿毫秒" type="range" min="-500" max="500" step="1" value="0">' +
    '<button class="btn small" id="rp-offset-plus">+15 ms</button>' +
    '<output id="rp-offset-value">0 ms</output><button class="btn small primary" id="rp-offset-confirm">写入并记录</button>' +
    '<span class="tip" id="rp-offset-saved"></span></div>' +
    '<div class="tip">正值将动捕时间戳后移：图像 t 查询动捕 t−offset。调整仅预览，确认后保存；无支持的边界标为无效。</div>' +
    '<div class="tip" id="rp-tip">拖动进度条或点击播放开始回放</div>' +
    '<div class="replay-mocap">' +
    '<div class="replay-mocap-head"><span>头手位姿</span>' +
    '<span class="replay-time" id="rp-mocap-t">—</span></div>' +
    '<div class="replay-mocap-stage"><canvas id="rp-mocap-canvas"></canvas>' +
    '<span class="mocap-empty" id="rp-mocap-empty">无动捕数据</span></div>' +
    "</div>" +
    "</div><aside>" +
    '<dl class="detail-kv"><dt>人员</dt><dd>' + esc(meta.operator_id || "—") + "</dd>" +
    "<dt>设备</dt><dd>" + esc(meta.device_id || "—") + "</dd>" +
    "<dt>开始</dt><dd>" + esc(meta.start_time || "—") + "</dd>" +
    "<dt>时长</dt><dd>" + fmtDur(meta.duration) + "</dd>" +
    "<dt>同步误差</dt><dd>" + (sync ? ("P95 " + sync.p95_ms + " ms · " + (sync.ok ? "已对齐" : "超限"))
      : "—") + "</dd></dl>" +
    '<div class="card-title" style="margin:4px 0 8px">质量检查</div><div class="quality-list">' +
    (q.items || []).map((it) => {
      const t = qmap[it.status] || ["—", ""];
      return '<div class="q-item"><div><div>' + esc(it.label) + '</div>' +
        '<div class="tip">' + esc(it.detail || "") + "</div></div>" +
        '<span class="tag ' + t[1] + '">' + t[0] + "</span></div>";
    }).join("") + "</div>" +
    '<div class="card-title" style="margin:16px 0 8px">人工复核</div>' +
    '<div class="tip">后台交付：' + esc((detail.processing || {}).state || "未处理") +
    ((detail.processing || {}).output ? " · " + esc(detail.processing.output) : "") +
    ((detail.processing || {}).error ? " · " + esc(detail.processing.error) : "") + '</div>' +
    '<div class="tip">TOS 上传：' + esc(((detail.processing || {}).upload || {}).state || "未排队") +
    ' · ' + esc(((detail.processing || {}).upload || {}).files_done || 0) + '/' +
    esc(((detail.processing || {}).upload || {}).files_total || 0) +
    (((detail.processing || {}).upload || {}).uri ? ' · ' + esc(detail.processing.upload.uri) : '') +
    (((detail.processing || {}).upload || {}).error ? ' · ' + esc(detail.processing.upload.error) : '') + '</div>' +
    '<div class="review-btns" id="rv-btns">' +
    [["valid", "有效", "valid"], ["invalid", "无效", "invalid"],
      ["redo", "需重采", "redo"], ["unchecked", "未检查", ""]].map((r) =>
      '<button class="btn small" onclick="reviewSession(\'' + job + "','" + eid + "','" + r[0] + "')\">" +
      r[1] + "</button>").join("") + "</div>" +
    '<div style="margin-top:14px"><button class="btn small" onclick="openSessionFolder(\'' + job +
    "','" + eid + "')\">浏览本地文件夹</button> " +
    '<button class="btn small" onclick="exportSession(\'' + job +
    "','" + eid + "')\">导出 Episode 原始数据</button> " +
    '<button class="btn small" onclick="exportDelivery(\'' + job +
    "','" + eid + "')\">生成交付数据</button> " +
    '<button class="btn small" onclick="realignSession(\'' + job +
    "','" + eid + "')\">重新对齐</button></div>" +
    "</aside></div></div>");
  initReplay(job, eid, timeline, meta);
}

async function realignSession(job, eid) {
  try {
    await API("/api/episodes/" + job + "/" + eid + "/realign", { method: "POST", body: "{}" });
    toast("重新对齐及交付后处理已排队");
    closeReplay();
    await openSession(job, eid);
    loadEpisodes();
  } catch (e) { toast(e.message, true); }
}

function closeReplay() { stopReplay(); closeModal(); }

function initReplay(job, eid, timeline, meta) {
  stopReplay();
  const times = (timeline.times || []).slice();
  const rp = {
    job, eid, times, duration: times.length ? times[times.length - 1] : Number(meta.duration) || 0,
    t: 0, playing: false, speed: 1, caches: [[], [], [], []], cells: [],
    next: null, lastSeek: 0, seq: 0, raf: 0, lastPaint: 0,
    pending: null, pendingAt: 0, lastDragSeek: 0, lastFrameAt: 0, inflight: 0,
    pendingAck: false, forceSeek: false, generation: 0, buffering: false,
    pendingTarget: 0, pendingCameras: new Set(), availableThrough: 0,
    scrubbing: false, bufferingAt: null,
    viewCamera: null,
    offsetMs: 0, alignmentRevision: timeline.alignment_revision,
    alignmentTotalMs: timeline.alignment_total_ms || 0, alignmentSaving: false,
    cameraIds: (timeline.cameras || []).filter((c) => c.frames > 0).map((c) => Number(c.camera)),
  };
  S.replay = rp;
  const alignmentSupported = timeline.source === "delivery_hdf5";
  for (const id of ["#rp-offset", "#rp-offset-minus", "#rp-offset-plus", "#rp-offset-confirm"]) {
    $(id).disabled = !alignmentSupported;
  }
  $("#rp-offset-saved").textContent = alignmentSupported ? "本段时间戳补偿 " + fmtMs(timeline.timestamp_offset_ms || 0) : "交付 H5 完成后可调节";
  $("#rp-offset").addEventListener("input", e => setReplayOffset(Number(e.target.value)));
  $("#rp-offset").addEventListener("change", () => seekNow(true));
  $("#rp-offset-minus").addEventListener("click", () => setReplayOffset(rp.offsetMs - 15));
  $("#rp-offset-plus").addEventListener("click", () => setReplayOffset(rp.offsetMs + 15));
  $("#rp-offset-confirm").addEventListener("click", confirmReplayOffset);
  rp.cells = $$("#modal-root canvas[data-rc]").map((cv, i) => {
    cv.width = 480; cv.height = 300;
    return { cv, ctx: cv.getContext("2d"), key: "" };
  });
  OV.repCtx = $$("#modal-root canvas[data-rov]").map((cv) => cv.getContext("2d"));
  const viewSelect = $("#rp-view");
  for (const option of viewSelect.options) {
    option.disabled = option.value !== "all" && !rp.cameraIds.includes(Number(option.value));
  }
  viewSelect.addEventListener("change", e => setReplayView(e.target.value));
  setReplayView("all");
  OV.repGroups = {}; OV.repOrder = []; OV.repOn = false; OV.repHe = "";
  const heSel = $("#rp-he");
  if (heSel) {
    heSel.addEventListener("change", (e) => {
      OV.repHe = e.target.value || "";
      OV.repGroups = {}; OV.repOrder = [];
      if (OV.repOn) toggleReplayOverlay(true);
    });
  }
  const ovChk = $("#rp-overlay");
  if (ovChk) {
    ovChk.checked = true;
    ovChk.addEventListener("change", (e) => toggleReplayOverlay(e.target.checked));
    toggleReplayOverlay(true);  // 手部投影默认开启
  }
  RP.rigids = {}; RP.trails = {}; RP.frame = 0; RP.at = 0;
  RP.yaw = 0.72; RP.pitch = 0.26; RP.zoom = 1;
  bindReplayMocapUI();
  $("#rp-play").addEventListener("click", () => toggleReplay());
  $("#rp-range").addEventListener("pointerdown", (event) => {
    rp.scrubbing = true;
    event.currentTarget.setPointerCapture(event.pointerId);
  });
  $("#rp-range").addEventListener("input", (e) => {
    const cur = S.replay;
    if (!cur) return;
    cur.scrubbing = true;
    cur.t = (Number(e.target.value) / 1000) * cur.duration;
    updateRange();
    // 拖动过程中节流取帧，避免每个像素都发一次 seek 造成解码积压
    const now = performance.now();
    if (now - cur.lastDragSeek < 90) return;
    cur.lastDragSeek = now;
    seekNow(true);
  });
  $("#rp-range").addEventListener("change", finishReplayScrub);
  $("#rp-range").addEventListener("pointerup", () => { if (rp.scrubbing) finishReplayScrub(); });
  $("#rp-range").addEventListener("pointercancel", finishReplayScrub);
  $("#rp-range").addEventListener("lostpointercapture", () => { if (rp.scrubbing) finishReplayScrub(); });
  $("#rp-speed").addEventListener("change", (e) => { rp.speed = Number(e.target.value) || 1; });
  seekNow(true);
  rp.raf = requestAnimationFrame(replayLoop);
  rp.lastPaint = performance.now();
}

async function fillRepHeOptions() {
  const sel = $("#rp-he");
  if (!sel || sel.dataset.filled) return;
  try {
    const d = await API("/api/handeye");
    sel.innerHTML = '<option value="">本 Session 标定</option>' +
      (d.items || []).map((it) =>
        '<option value="' + esc(it.id) + '">' + esc(it.name || it.id) + "</option>").join("");
    sel.dataset.filled = "1";
  } catch (e) { /* 列表加载失败时保持默认项 */ }
}

async function toggleReplayOverlay(on) {
  OV.repOn = !!on;
  OV.repGroups = {}; OV.repOrder = [];
  const info = $("#rp-overlay-info");
  if (!OV.repOn) {
    clearReplayOverlays();
    if (info) info.textContent = "";
    return;
  }
  await fillRepHeOptions();
  const p = await refreshOverlay(null, OV.repHe, S.replay);
  OV.repParams = p;
  if (p && p.source === "delivery_hdf5") {
    OV.repHe = "";
    const selection = $("#rp-he");
    if (selection) { selection.value = ""; selection.disabled = true; }
  }
  if (!p || !p.handeye) {
    OV.repOn = false;
    const chk = $("#rp-overlay");
    if (chk) chk.checked = false;
    if (info) info.textContent = "未选用头眼标定";
    toast("未选用头眼标定，无法显示投影", true);
    return;
  }
  if (info) {
    info.textContent = (p.handeye.name || p.handeye.id) +
      (p.handeye.source === "delivery" ? " · 与上传文件一致"
        : p.handeye.source === "session" ? " · 本 Episode 标定"
        : p.handeye.source === "candidate" ? " · 对比标定" : " · 当前选用标定");
  }
  if (S.replay) seekNow(true);
}

/* 回放按 request_id 分组：位姿与相机帧到齐后逐路绘制 */
function replayOverlayGroup(rid) {
  const key = String(rid || "");
  let g = OV.repGroups[key];
  if (!g) {
    g = OV.repGroups[key] = { pose: null, cams: {} };
    OV.repOrder.push(key);
    while (OV.repOrder.length > 160) delete OV.repGroups[OV.repOrder.shift()];
  }
  return g;
}

function drawReplayOverlay(rid, camIndex) {
  if (!OV.repOn) return;
  const g = OV.repGroups[String(rid || "")];
  if (!g || !g.pose) return;
  const ctx = OV.repCtx[camIndex];
  if (!ctx) return;
  if (camIndex != null && !g.cams[camIndex]) return;
  if (ctx.canvas) ctx.canvas.style.display = "block";
  drawProjectionOn(ctx, camIndex, g.pose.rigids, g.pose.hands, OV.repParams);
}

function drawReplayOverlayAll(rid) {
  for (let i = 0; i < 4; i++) {
    const g = OV.repGroups[String(rid || "")];
    if (g && g.cams[i]) drawReplayOverlay(rid, i);
  }
}

function bindReplayMocapUI() {
  const cv = $("#rp-mocap-canvas");
  if (!cv) return;
  cv.addEventListener("pointerdown", (e) => {
    RP.drag = { x: e.clientX, y: e.clientY };
    if (cv.setPointerCapture) cv.setPointerCapture(e.pointerId);
  });
  cv.addEventListener("pointermove", (e) => {
    if (!RP.drag) return;
    RP.yaw += (e.clientX - RP.drag.x) * 0.008;
    RP.pitch = Math.max(-1.4, Math.min(1.4, RP.pitch + (e.clientY - RP.drag.y) * 0.006));
    RP.drag = { x: e.clientX, y: e.clientY };
  });
  const up = () => { RP.drag = null; };
  cv.addEventListener("pointerup", up);
  cv.addEventListener("pointercancel", up);
  cv.addEventListener("wheel", (e) => {
    e.preventDefault();
    RP.zoom = Math.max(0.3, Math.min(4, RP.zoom * Math.exp(-e.deltaY * 0.001)));
  }, { passive: false });
}

function setReplayView(value) {
  const rp = S.replay;
  if (!rp) return;
  const camera = value === "all" ? null : Number(value);
  if (camera !== null && (!/^[0-3]$/.test(String(value)) || !rp.cameraIds.includes(camera))) return;
  rp.viewCamera = camera;
  $("#rp-view").value = camera === null ? "all" : String(camera);
  $("#modal-root .replay-grid").classList.toggle("single-camera", camera !== null);
  $("#modal-root .modal").classList.toggle("replay-focused", camera !== null);
  for (const cell of $$("#modal-root [data-replay-camera]")) {
    cell.hidden = camera !== null && Number(cell.dataset.replayCamera) !== camera;
  }
  // Existing canvases stay painted, including hidden cameras. No seek or decode restart.
}

function stopReplay() {
  const rp = S.replay;
  if (!rp) return;
  cancelAnimationFrame(rp.raf);
  if (rp.alignmentTimer) clearTimeout(rp.alignmentTimer);
  for (const cache of rp.caches) {
    for (const item of cache) { try { item.bmp.close(); } catch (e) {} }
    cache.length = 0;
  }
  S.replay = null;
  RP.rigids = {}; RP.trails = {}; RP.at = 0;
  OV.repOn = false; OV.repGroups = {}; OV.repOrder = []; OV.repCtx = [];
  OV.repParams = null;
}

function toggleReplay() {
  const rp = S.replay;
  if (!rp) return;
  rp.playing = !rp.playing;
  $("#rp-play").textContent = rp.playing ? "暂停" : "播放";
  if (rp.t >= rp.duration - 0.01) { rp.t = 0; seekNow(true); }
  renderReplayStatus(performance.now());
}

function finishReplayScrub() {
  const rp = S.replay;
  if (!rp) return;
  rp.scrubbing = false;
  rp.lastPaint = performance.now();
  seekNow(true);
}

function renderReplayStatus(now) {
  const rp = S.replay;
  if (!rp) return;
  const waiting = rp.playing && rp.buffering && !rp.scrubbing;
  if (waiting && rp.bufferingAt == null) rp.bufferingAt = now;
  if (!waiting) rp.bufferingAt = null;
  // Normal short frame-fetch intervals must not make the controls blink.
  const label = waiting && now - rp.bufferingAt >= 300 ? "缓冲中" : "";
  const element = $("#rp-status");
  if (element && element.textContent !== label) element.textContent = label;
}

function pruneReplayCaches(rp, winSec) {
  const win = winSec || 1.0;
  for (const cache of rp.caches) {
    for (let j = cache.length - 1; j >= 0; j--) {
      if (Math.abs(cache[j].t - rp.t) > win) {
        try { cache[j].bmp.close(); } catch (e) {}
        cache.splice(j, 1);
      }
    }
  }
}

function setReplayOffset(value) {
  const rp = S.replay;
  if (!rp || rp.alignmentSaving || !Number.isFinite(value)) return;
  rp.offsetMs = Math.max(-500, Math.min(500, Math.round(value)));
  $("#rp-offset").value = String(rp.offsetMs);
  $("#rp-offset-value").textContent = (rp.offsetMs > 0 ? "+" : "") + rp.offsetMs + " ms";
  clearTimeout(rp.alignmentTimer);
  // Invalidate immediately; coalesce slider input before fetching new projections.
  rp.generation += 1;
  rp.forceSeek = true;
  rp.alignmentTimer = setTimeout(() => { if (S.replay === rp) seekNow(true); }, 80);
}

async function confirmReplayOffset() {
  const rp = S.replay;
  if (!rp || rp.alignmentSaving) return;
  const message = rp.offsetMs ? "将动捕时间戳补偿 " + rp.offsetMs + " ms 写入 H5，并记录为后续采集的独立时间同步状态？原 H5 会备份，已上传数据需重新上传。" :
    "将此 H5 已有的时间补偿记录为后续采集的默认状态？不会重写 H5。";
  if (!confirm(message)) return;
  const wasPlaying = rp.playing;
  rp.playing = false;
  rp.alignmentSaving = true;
  clearTimeout(rp.alignmentTimer);
  rp.generation += 1;
  rp.forceSeek = true;
  for (const id of ["#rp-offset", "#rp-offset-minus", "#rp-offset-plus", "#rp-offset-confirm"]) $(id).disabled = true;
  try {
    const result = await API("/api/episodes/" + rp.job + "/" + rp.eid + "/alignment", {
      method: "POST", body: JSON.stringify({offset_ms: rp.offsetMs, revision: rp.alignmentRevision}),
    });
    if (S.replay !== rp) return;
    rp.alignmentRevision = result.revision;
    rp.alignmentTotalMs = result.total_ms;
    if (result.time_sync) {
      S.timeSync = result.time_sync;
      if (OV.params) OV.params.time_sync = result.time_sync;
    }
    rp.offsetMs = 0;
    $("#rp-offset").value = "0";
    $("#rp-offset-value").textContent = "0 ms";
    $("#rp-offset-saved").textContent = result.time_sync ? "已记录：今后采集补偿 " + fmtMs(result.time_sync.timestamp_offset_ms) : "已保存累计 " + result.total_ms.toFixed(3) + " ms";
    toast("H5 已写入，时间同步状态已记录并用于后续采集；需要手动重新上传");
    loadEpisodes();
  } catch (e) { toast(e.message, true); }
  finally {
    rp.alignmentSaving = false;
    if (S.replay === rp) {
      for (const id of ["#rp-offset", "#rp-offset-minus", "#rp-offset-plus", "#rp-offset-confirm"]) $(id).disabled = false;
      rp.playing = wasPlaying;
      seekNow(true);
    }
  }
}

function seekNow(force) {
  const rp = S.replay;
  if (!rp || rp.alignmentSaving) return;
  const now = performance.now();
  if (force) {
    rp.generation += 1;
    rp.forceSeek = true;
    RP.trails = {};  // 跳转后轨迹从当前位置重新累积
    for (const cache of rp.caches) {
      cache.forEach((item) => item.bmp.close());
      cache.length = 0;
    }
  }
  // One request AND its JPEG decodes at a time. Dragging replaces the queued target.
  if (rp.pending || rp.inflight || (!rp.forceSeek && now - rp.lastSeek < 80)) return;
  rp.lastSeek = now;
  const target = rp.forceSeek || !rp.playing ? rp.t : Math.min(rp.duration, rp.t + 0.08 * rp.speed);
  rp.forceSeek = false;
  rp.pendingAck = false;
  rp.pendingTarget = target;
  rp.pendingCameras = new Set();
  rp.seq += 1;
  rp.pending = sendWS("replay.seek", { episode_id: rp.eid, job_name: rp.job, time_s: target,
    handeye_id: OV.repHe || null, offset_ms: rp.offsetMs || 0 });
  if (!rp.pending) replayError("回放连接已断开，请等待服务重新连接后重试");
  rp.pendingAt = now;
  updateRange();
}

function replayReply(m) {
  const rp = S.replay;
  if (!rp || m.request_id !== rp.pending) return;
  rp.pendingAck = true;
  if (!m.ok) replayError(m.error || "回放取帧失败");
}

function replayError(message) {
  const rp = S.replay;
  if (!rp) return;
  rp.playing = false;
  rp.forceSeek = false;
  rp.pending = null;
  rp.generation += 1;
  const button = $("#rp-play");
  if (button) button.textContent = "重试播放";
  toast(message, true);
}

function updateRange() {
  const rp = S.replay;
  if (!rp) return;
  const pct = rp.duration > 0 ? (rp.t / rp.duration) * 1000 : 0;
  const range = $("#rp-range");
  const value = String(Math.round(pct));
  if (range && !rp.scrubbing && range.value !== value) range.value = value;
  const tEl = $("#rp-time");
  const label = fmtT(rp.t) + " / " + fmtT(rp.duration);
  if (tEl && tEl.textContent !== label) tEl.textContent = label;
}

function replayLoop(now) {
  const rp = S.replay;
  if (!rp) return;
  try {
    const dt = Math.min(0.2, (now - rp.lastPaint) / 1000);
    rp.lastPaint = now;
    if (rp.pending && rp.pendingAck && !rp.inflight) {
      const cameras = rp.cameraIds.length ? rp.cameraIds : [0];
      if (!rp.forceSeek && cameras.some((i) => !rp.pendingCameras.has(i))) {
        replayError("回放未返回完整相机画面，请检查视频文件和时间索引");
      } else if (!rp.forceSeek) {
        rp.availableThrough = rp.pendingTarget;
      }
      rp.pending = null;
    }
    if (rp.pending && now - rp.pendingAt > 5000) replayError("回放取帧超时，请检查服务连接后重试");
    if (rp.forceSeek) seekNow(false);
    if (rp.playing && !rp.scrubbing) {
      const target = Math.min(rp.duration, rp.t + dt * rp.speed);
      rp.buffering = target > rp.availableThrough;
      rp.t = Math.max(rp.t, Math.min(target, rp.availableThrough));
      if (rp.t >= rp.duration) {
        rp.t = rp.duration;
        rp.playing = false;
        const btn = $("#rp-play");
        if (btn) btn.textContent = "播放";
      }
      seekNow(false);
    }
    renderReplayStatus(now);
    paintReplay();
    pruneReplayCaches(rp);
  } catch (e) {
    console.error("回放循环异常", e);  // 单帧异常不打断播放
  }
  rp.raf = requestAnimationFrame(replayLoop);
}

function paintReplay() {
  const rp = S.replay;
  if (!rp) return;
  for (let i = 0; i < 4; i++) {
    const cache = rp.caches[i], cell = rp.cells[i];
    if (!cache.length || !cell) continue;
    let best = null;
    for (let j = cache.length - 1; j >= 0; j--) {
      if (cache[j].t <= rp.t + 0.006) { best = cache[j]; break; }
    }
    // Initial camera frames can be slightly later than t=0; display the nearest supported frame.
    if (!best) best = cache[0];
    if (!best || cell.key === best.key) continue;
    try {
      // Retain decoded detail when a camera is enlarged; projection stays in 480x300 space.
      const width = Math.max(480, best.bmp.width || 480);
      if (cell.cv.width !== width) {
        cell.cv.width = width;
        cell.cv.height = Math.round(width * 300 / 480);
      }
      cell.ctx.drawImage(best.bmp, 0, 0, cell.cv.width, cell.cv.height);
      cell.key = best.key;  // 只在真正画成功后记录，避免绘制失败后永久跳过
      const label = $('[data-projection-label="' + i + '"]');
      if (label) {
        const reason = OV.repOn && best.pose && best.pose.projection_error;
        label.textContent = "CAM " + i + (reason ? " · 投影数据不可用" : "");
        label.title = reason || "";
      }
      if (OV.repOn && OV.repCtx && OV.repCtx[i]) {
        const ctx = OV.repCtx[i];
        ctx.clearRect(0, 0, ctx.canvas.width, ctx.canvas.height);
        if (best.pose) {
          ctx.canvas.style.display = "block";
          let params = best.params, rigids = best.pose.rigids;
          if (best.pose.source === "delivery_hdf5") {
            const projection = best.pose.projection;
            const identity = [[1,0,0,0],[0,1,0,0],[0,0,1,0],[0,0,0,1]];
            params = projection ? {head_rigid_id:0, head_rigid:0, handeye:{T_cam0_head:identity}, cameras:{
              [i]: {rot:[1,0,0,0,1,0,0,0,1],trans:[0,0,0],intrinsic:projection.intrinsic,distortion:projection.distortion}}}
              : {cameras:{}};
            if (projection) rigids = {...rigids, 0:{...projection.world_camera,track:true}};
          }
          drawProjectionOn(ctx, i, rigids, best.pose.hands, params);
        }
      }
      const primary = rp.cameraIds.length ? rp.cameraIds[0] : 0;
      if (i === primary && best.pose) applyReplayPose(best.pose);
      rp.lastFrameAt = performance.now();
    } catch (e) { /* 位图已失效时跳过，等下一帧 */ }
  }
  paintReplayMocap();
  updateRange();
}

function replayFeed(m) {
  const rp = S.replay;
  if (!rp || m.episode_id !== rp.eid || m.job_name !== rp.job || m.request_id !== rp.pending || rp.forceSeek) return;
  const i = m.camera | 0;
  if (i < 0 || i > 3) return;
  const t = Number(m.t);
  if (!isFinite(t)) return;
  const key = i + "|" + m.frame_id + "|" + t + "|" + rp.generation;
  if (rp.caches[i].some((item) => item.key === key)) { rp.pendingCameras.add(i); return; }
  const params = OV.repParams;
  rp.inflight += 1;
  const generation = rp.generation;
  fetch(m.image).then((r) => r.blob()).then((b) => createImageBitmap(b)).then((bmp) => {
    rp.inflight -= 1;
    if (S.replay !== rp || rp.generation !== generation) { bmp.close(); return; }
    rp.pendingCameras.add(i);
    const cache = rp.caches[i];
    let j = cache.length;
    while (j > 0 && cache[j - 1].t > t) j--;
    cache.splice(j, 0, { t, key, bmp, pose: m.pose, params });
    if (cache.length > 24) {
      const cut = cache.splice(0, cache.length - 24);
      cut.forEach((it) => { try { it.bmp.close(); } catch (e) {} });
    }
  }).catch(() => {
    rp.inflight -= 1;
    if (S.replay === rp && rp.generation === generation) replayError("回放图像解码失败，请重试并检查视频完整性");
  });
}

async function reviewSession(job, eid, status) {
  try {
    await API("/api/episodes/" + job + "/" + eid + "/review", {
      method: "POST",
      body: JSON.stringify({ status, note: "", reviewer: S.settings.operator || "" }),
    });
    toast("已标记");
    loadEpisodes();
  } catch (e) { toast(e.message, true); }
}

/* ------------------------------------------------------------------ 设置 */
function fillRigidSelects(rigids) {
  const opts = ['<option value="">不绑定</option>'].concat(rigids.filter((r) => !displayOnlyRigid(r.id, r)).map((r) =>
    '<option value="' + r.id + '">' + esc(r.id + " · " + r.name) + "</option>")).join("");
  [["#s-head", "head_rigid"], ["#s-left", "left_hand_rigid"], ["#s-right", "right_hand_rigid"]]
    .forEach(([sel, key]) => {
      const el = $(sel);
      if (!el) return;
      const cur = S.settings[key];
      el.innerHTML = opts;
      if (cur !== null && cur !== undefined && cur !== "") el.value = String(cur);
    });
}

function fillSettings() {
  const s = S.settings || {};
  fillRigidSelects((S.status && S.status.rigids) || []);
  $("#s-operator").value = s.operator || "";
  $("#s-device").value = s.device_id || "";
  $("#s-mindur").value = s.min_duration_s || 3;
  const intr = s.camera_intrinsic || {};
  $("#s-fx").value = intr.fx || 0;
  $("#s-fy").value = intr.fy || 0;
  $("#s-cx").value = intr.cx || 0;
  $("#s-cy").value = intr.cy || 0;
  const m = (s.extrinsic_transform || {}).matrix || [];
  $("#s-ext").value = m.map((row) => row.join(", ")).join("\n");
  loadHandeye();
}

async function saveSettings() {
  const nums = String($("#s-ext").value).split(/[\s,;]+/).filter(Boolean).map(Number);
  if (nums.length !== 16 || nums.some((n) => !isFinite(n))) {
    toast("外参矩阵需要 16 个数字（4 行 × 4 列）", true);
    return;
  }
  const matrix = [0, 1, 2, 3].map((r) => nums.slice(r * 4, r * 4 + 4));
  const patch = {
    operator: $("#s-operator").value.trim(),
    device_id: $("#s-device").value.trim(),
    min_duration_s: Number($("#s-mindur").value) || 3,
    head_rigid: $("#s-head").value === "" ? null : Number($("#s-head").value),
    left_hand_rigid: $("#s-left").value === "" ? null : Number($("#s-left").value),
    right_hand_rigid: $("#s-right").value === "" ? null : Number($("#s-right").value),
    camera_intrinsic: Object.assign({}, S.settings.camera_intrinsic, {
      fx: Number($("#s-fx").value) || 0,
      fy: Number($("#s-fy").value) || 0,
      cx: Number($("#s-cx").value) || 0,
      cy: Number($("#s-cy").value) || 0,
    }),
    extrinsic_transform: Object.assign({}, S.settings.extrinsic_transform, { matrix }),
  };
  try {
    S.settings = await API("/api/settings", { method: "POST", body: JSON.stringify(patch) });
    $("#set-hint").textContent = "已保存 " + new Date().toLocaleTimeString();
    fillCaptureDefaults();
    toast("设置已保存");
  } catch (e) { toast(e.message, true); }
}

/* ------------------------------------------------------------------ 弹层 */
function openModal(inner) {
  const root = $("#modal-root");
  root.innerHTML = '<div class="modal-mask" onclick="if(event.target===this)closeModal()">' +
    '<div class="modal ' + (inner.indexOf("replay-layout") >= 0 ? "wide" : "") + '">' +
    inner + "</div></div>";
}

function closeModal() {
  stopReplay();
  $("#modal-root").innerHTML = "";
}

window.closeModal = closeModal;
window.closeReplay = closeReplay;
window.goto = goto;
window.pickTask = pickTask;
window.taskStatus = taskStatus;
window.saveTask = saveTask;
window.openSession = openSession;
window.exportSession = exportSession;
window.exportDelivery = exportDelivery;
window.openSessionFolder = openSessionFolder;
window.deleteSession = deleteSession;
window.reviewSession = reviewSession;
window.selectHandeye = selectHandeye;
window.deleteHandeye = deleteHandeye;

boot();
