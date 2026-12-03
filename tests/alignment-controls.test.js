const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync("web/app.js", "utf8");
assert.match(source, /id="rp-offset"[^>]*min="-500" max="500" step="1"/);
assert.match(source, /id="rp-offset-minus"/);
assert.match(source, /id="rp-offset-plus"/);
const elements = {};
const rp = {job:"task", eid:"episode", t:1, duration:2, caches:[[],[],[],[]],
  generation:0, playing:false, offsetMs:0, alignmentRevision:"old", alignmentTotalMs:0,
  pending:null, inflight:0, lastSeek:0, seq:0};
let callback, sent = [], requests = [], refreshes = 0;
const ctx = {
  S:{replay:rp}, RP:{trails:{}}, OV:{repHe:"",params:{}}, performance:{now:()=>1000}, fmtMs:String,
  $:id => elements[id] ||= {}, updateRange(){}, toast(){}, confirm:()=>true,
  setTimeout:fn => {callback=fn; return 1;}, clearTimeout(){},
  sendWS:(command,data)=>{sent.push(data);return "r"+sent.length;},
  loadEpisodes:()=>refreshes++,
  API:async (path, options)=>{requests.push({path, body:JSON.parse(options.body)});
    return {revision:"new",total_ms:15,time_sync:{timestamp_offset_ms:-30}};},
};
vm.createContext(ctx);
vm.runInContext(source.slice(source.indexOf("function setReplayOffset("), source.indexOf("function replayReply(")), ctx);
(async () => {
  ctx.setReplayOffset(600);
  assert.equal(rp.offsetMs, 500);
  ctx.setReplayOffset(-600);
  assert.equal(rp.offsetMs, -500);
  ctx.setReplayOffset(15);
  callback();
  assert.equal(sent[0].offset_ms, 15);
  assert.equal(sent[0].time_s, 1);
  rp.pending = null;
  await ctx.confirmReplayOffset();
  assert.equal(requests[0].path, "/api/episodes/task/episode/alignment");
  assert.deepEqual(requests[0].body, {offset_ms:15,revision:"old"});
  assert.equal(rp.offsetMs, 0);
  assert.equal(rp.alignmentRevision, "new");
  assert.equal(ctx.S.timeSync.timestamp_offset_ms, -30);
  assert.equal(ctx.OV.params.time_sync.timestamp_offset_ms, -30);
  assert.equal(sent[1].offset_ms, 0);
  assert.equal(elements["#rp-offset-confirm"].disabled, false);
  assert.equal(refreshes, 1);
  rp.pending = null;
  ctx.setReplayOffset(-15);
  ctx.API = async()=>{throw new Error("upload busy");};
  await ctx.confirmReplayOffset();
  assert.equal(rp.offsetMs, -15);
  assert.equal(rp.alignmentSaving, false);
  console.log("Manual alignment bounds, seek offsets, save and failure checks passed");
})().catch(error=>{console.error(error);process.exitCode=1;});
