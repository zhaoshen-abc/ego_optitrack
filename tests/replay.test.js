// Run with node tests/replay.test.js. Exercise the actual browser replay functions.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync("web/app.js", "utf8");
let now = 1000, sent = [], painted = [], errors = [];
const ctx = {
  S: { replay: null }, RP: { trails: {} }, OV: { repOn: false },
  performance: { now: () => now }, requestAnimationFrame: () => 1,
  $: () => ({ value: 0, textContent: "" }), fmtT: String,
  toast: (message) => errors.push(message), console,
  sendWS: (command, data) => { sent.push(data); return "r" + sent.length; },
  paintReplayMocap: () => {},
  fetch: async () => ({ blob: async () => ({}) }),
  createImageBitmap: async () => ({ close() {} }),
};
vm.createContext(ctx);
vm.runInContext(source.slice(source.indexOf("function pruneReplayCaches("), source.indexOf("async function reviewSession(")), ctx);
function reset() {
  sent = []; errors = []; painted = [];
  ctx.S.replay = { job: "task", eid: "episode_1", cameraIds: [0], duration: 10, t: 0,
    playing: true, speed: 1, caches: [[],[],[],[]], cells: [{cv: {width:480,height:300},
      ctx: {drawImage: (...args) => painted.push(args)}, key:""}],
    lastSeek: 0, lastPaint: now, pending: null, pendingAck: false, pendingAt:0,
    pendingCameras: new Set(), pendingTarget:0, availableThrough:0, inflight:0,
    generation:0, forceSeek:false };
  return ctx.S.replay;
}
async function run() {
  let rp = reset();
  ctx.seekNow(false);
  for (let i=0; i<50; i++) { now += 20; ctx.replayLoop(now); }
  assert.equal(sent.length, 1, "No new seeks while one response is pending");
  assert.equal(rp.t, 0, "Progress must not advance without decoded pictures");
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
  console.log("Replay transport, buffering, seek, first-frame and stale-decode checks passed");
}
run().catch((error) => { console.error(error); process.exitCode = 1; });
