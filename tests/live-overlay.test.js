// Run: node tests/live-overlay.test.js
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const code = fs.readFileSync("web/app.js", "utf8");
const elements = {};
const live = {handeye:{id:"live",offset_ms:45},cameras:{0:{}},time_sync:{timestamp_offset_ms:-45}};
let response = live, calls = 0, draws = 0, clears = 0, now = 1000, fail = false;
const context = {
  OV:{capOn:true,repOn:true,params:null,buf:[{t:1,rigids:{},hands:[]}],liveRetryAt:0,liveRefreshing:false},
  S:{cams:[{octx:{clearRect(){clears++;}},ov:{style:{}}}]},
  $:id => elements[id] ||= {}, fmtMs:String, performance:{now:()=>now},
  API:async()=>{calls++;if(fail) throw Error("offline");return response;},
  nearestPose:buf=>buf[0], drawProjectionOn:()=>draws++,
};
vm.createContext(context);
vm.runInContext(code.slice(code.indexOf("async function refreshOverlay("), code.indexOf("/* 头环刚体")),context);
vm.runInContext(code.slice(code.indexOf("function drawLiveOverlay("), code.indexOf("async function toggleCapOverlay(")),context);
(async()=>{
  await context.refreshOverlay();
  assert.equal(context.OV.params,live);
  const captureInfo = elements["#cap-overlay-info"].textContent;
  response = {source:"delivery_hdf5",handeye:{id:"delivery"},cameras:{}};
  await context.refreshOverlay(null,"",{job:"task",eid:"episode"});
  assert.equal(context.OV.params,live,"Replay must not overwrite live calibration");
  assert.equal(context.OV.repParams,response);
  assert.equal(elements["#cap-overlay-info"].textContent,captureInfo);
  context.drawLiveOverlay(0,1,1);
  assert.equal(draws,1,"Live projection remains available after HDF5 replay");
  fail = true;
  assert.equal(await context.refreshOverlay(),null);
  assert.equal(context.OV.params,live,"Network failures must preserve live calibration");
  fail = false; response = live;
  context.OV.params = {handeye:live.handeye,cameras:{}};
  const before = calls;
  context.drawLiveOverlay(0,1,1);
  context.drawLiveOverlay(0,1,1);
  assert.equal(calls,before+1,"Concurrent missing-parameter frames trigger only one refresh");
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(context.OV.params,live,"Late camera calibration automatically recovers");
  context.drawLiveOverlay(0,1,1);
  assert.equal(draws,2);
  context.OV.params = null;
  context.drawLiveOverlay(0,1,1);
  assert.equal(calls,before+1,"Retries are rate limited");
  now += 2000;
  context.drawLiveOverlay(0,1,1);
  assert.equal(calls,before+2);
  assert.ok(clears>0,"Missing calibration clears stale projections");
  await new Promise(resolve=>setImmediate(resolve));
  console.log("Live/replay calibration isolation, transient failures and late calibration recovery passed");
})().catch(error=>{console.error(error);process.exitCode=1;});
