// Run with node tests/replay.test.js. Exercise the actual browser replay functions.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync("web/app.js", "utf8");
// A syntax error anywhere in this shared script also disables the live preview.
new vm.Script(source, { filename: "web/app.js" });
let now = 1000, sent = [], painted = [], errors = [];
const elements = {};
function element(selector) {
  if (!elements[selector]) {
    let text = "", value = "0";
    elements[selector] = {
      textWrites: 0, valueWrites: 0,
      get textContent() { return text; },
      set textContent(next) { text = next; this.textWrites++; },
      get value() { return value; },
      set value(next) { value = String(next); this.valueWrites++; },
    };
  }
  return elements[selector];
}
const ctx = {
  S: { replay: null }, RP: { trails: {} }, OV: { repOn: false },
  performance: { now: () => now }, requestAnimationFrame: () => 1,
  $: element, fmtT: (time) => String(Math.floor(time)),
  toast: (message) => errors.push(message), console,
  sendWS: (command, data) => { sent.push(data); return "r" + sent.length; },
  paintReplayMocap: () => {}, applyReplayPose: () => {}, drawProjectionOn: () => {},
  fetch: async () => ({ blob: async () => ({}) }),
  createImageBitmap: async () => ({ close() {} }),
};
vm.createContext(ctx);
vm.runInContext(source.slice(source.indexOf("function toggleReplay("), source.indexOf("async function reviewSession(")), ctx);
function reset() {
  sent = []; errors = []; painted = [];
  for (const key of Object.keys(elements)) delete elements[key];
  ctx.S.replay = { job: "task", eid: "episode_1", cameraIds: [0], duration: 10, t: 0,
    playing: true, speed: 1, caches: [[],[],[],[]], cells: [{cv: {width:480,height:300},
      ctx: {drawImage: (...args) => painted.push(args)}, key:""}],
    lastSeek: 0, lastPaint: now, pending: null, pendingAck: false, pendingAt:0,
    pendingCameras: new Set(), pendingTarget:0, availableThrough:0, inflight:0,
    generation:0, forceSeek:false };
  return ctx.S.replay;
}
async function run() {
  // Network receipt must not paint overlays; display the pose bound to the selected bitmap.
  let projected = [];
  ctx.drawProjectionOn = (ctx, camera, rigids) => projected.push(rigids.id);
  let sync = reset();
  ctx.OV.repOn = true;
  ctx.OV.repCtx = [{canvas:{width:480,height:300,style:{}},clearRect(){}}];
  sync.caches[0].push({t:0,key:"old",bmp:{},pose:{rigids:{id:"old"},hands:[]}},
    {t:.1,key:"new",bmp:{},pose:{rigids:{id:"new"},hands:[]}});
  ctx.paintReplay();
  assert.deepEqual(projected,["old"]);
  sync.t=.1; ctx.paintReplay();
  assert.deepEqual(projected,["old","new"],"Overlay must advance only with its video frame");
  let projectedRigids;
  ctx.drawProjectionOn = (ctx, camera, rigids) => { projectedRigids = rigids; };
  const triangle = {display_only:true,markers:[[1,2,3],[4,5,6],[7,8,9]]};
  sync.caches[0].push({t:.2,key:"hdf5",bmp:{},pose:{source:"delivery_hdf5",
    rigids:{0:{track:false},"triangle_iron:7":triangle},hands:[],
    projection:{world_camera:{p:[0,0,0],q:[0,0,0,1]},intrinsic:{}}}});
  sync.t=.2; ctx.paintReplay();
  assert.equal(projectedRigids["triangle_iron:7"],triangle,"Camera pose substitution must retain helper markers");
  assert.equal(projectedRigids[0].track,true);
  ctx.OV.repOn = false;
  let rp = reset();
  ctx.seekNow(false);
  for (let i=0; i<50; i++) { now += 20; ctx.replayLoop(now); }
  assert.equal(sent.length, 1, "No new seeks while one response is pending");
  assert.equal(rp.t, 0, "Progress must not advance without decoded pictures");
  assert.equal(element("#rp-play").textWrites, 0, "Buffering must not rewrite the play/pause button");
  rp.inflight = 1;
  ctx.replayReply({request_id:rp.pending, ok:true});
  now += 20; ctx.replayLoop(now);
  assert.equal(rp.t, 0, "A reply alone cannot advance time before JPEG decode");
  rp.inflight = 0; rp.pendingCameras.add(0);
  rp.caches[0].push({t:.02,key:"initial",bmp:{close(){}}});
  now += 20; ctx.replayLoop(now);
  assert.ok(rp.t > 0);
  assert.equal(painted.length, 1, "First frame later than zero must still draw");

  rp = reset(); ctx.seekNow(false);
  rp.t = 3; ctx.seekNow(true);
  rp.t = 5; ctx.seekNow(true);
  assert.equal(sent.length,1, "Drag seeks replace queued target without flooding transport");
  ctx.replayReply({request_id:rp.pending,ok:true});
  now += 20; ctx.replayLoop(now);
  assert.equal(sent.length,2);
  assert.equal(sent[1].time_s,5);

  ctx.replayReply({request_id:rp.pending,ok:false,error:"bad video"});
  assert.equal(rp.playing,false);
  assert.deepEqual(errors,["bad video"]);

  rp = reset(); ctx.seekNow(false);
  const message = {episode_id:rp.eid,job_name:rp.job,camera:0,t:.02,frame_id:1,request_id:rp.pending,image:"data:image/jpeg;base64,AA=="};
  ctx.replayFeed(message);
  ctx.S.replay = null;
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(rp.caches[0].length,0,"Closing replay during decode must discard the result");

  rp = reset();
  for (let i=0; i<100; i++) ctx.updateRange();
  assert.equal(element("#rp-range").valueWrites,0,"Identical slider values must not be rewritten each frame");
  assert.equal(element("#rp-time").textWrites,1,"Identical time text must only be written once");
  for (let i=0; i<10; i++) {
    rp.buffering=true; ctx.renderReplayStatus(now);
    now+=100; ctx.renderReplayStatus(now);
    rp.buffering=false; ctx.renderReplayStatus(now);
  }
  assert.equal(element("#rp-status").textContent,"","Short fetch intervals must not blink a buffering label");
  assert.equal(element("#rp-play").textWrites,0);
  rp.buffering=true; ctx.renderReplayStatus(now);
  now+=350; ctx.renderReplayStatus(now);
  assert.equal(element("#rp-status").textContent,"缓冲中");
  rp.t=4; rp.scrubbing=true; rp.availableThrough=10;
  const writes=element("#rp-range").valueWrites;
  now+=100; ctx.replayLoop(now);
  assert.equal(rp.t,4,"Playback must not overwrite the dragged position");
  assert.equal(element("#rp-range").valueWrites,writes);
  ctx.finishReplayScrub();
  assert.equal(rp.scrubbing,false);
  assert.equal(rp.playing,true,"Dragging must not toggle play/pause state");
  console.log("Replay transport, buffering, seek, first-frame and stale-decode checks passed");
}
run().catch((error) => { console.error(error); process.exitCode = 1; });
