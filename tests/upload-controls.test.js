const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync("web/app.js", "utf8");
const html = fs.readFileSync("web/index.html", "utf8");
assert.match(html, /id="btn-upload-all" class="btn primary">全部上传/);
assert.match(html, /id="btn-start-upload" class="btn">开始上传/);
const button = {disabled: false};
let calls = [], refreshes = 0;
const ctx = {
  $: () => button,
  API: async (path, options) => {
    calls.push({path, options});
    return {triggered: 2, skipped: 1, errors: []};
  },
  toast() {}, loadEpisodes: () => refreshes++,
};
vm.createContext(ctx);
vm.runInContext(source.slice(source.indexOf("async function priorityUploadSession("),
  source.indexOf("async function setUploadPaused(")), ctx);
vm.runInContext(source.slice(source.indexOf("async function setUploadPaused("),
  source.indexOf("async function exportSession(")), ctx);
(async () => {
  await ctx.uploadAll();
  assert.equal(calls[0].path, "/api/episodes/upload-all");
  assert.equal(calls.length, 1);
  assert.equal(button.disabled, false);
  calls = [];
  await ctx.startUploads();
  assert.equal(calls[0].path, "/api/uploads/control");
  assert.deepEqual(JSON.parse(calls[0].options.body), {paused: false});
  calls = [];
  await ctx.pauseUploads();
  assert.deepEqual(JSON.parse(calls[0].options.body), {paused: true});
  assert.equal(refreshes, 3);
  calls = [];
  await ctx.priorityUploadSession("task", "episode", button);
  assert.equal(calls[0].path, "/api/episodes/task/episode/upload-priority");
  assert.equal(calls.length, 1, "Priority must not implicitly start global uploads");
  assert.equal(button.disabled, false);
  assert.equal(refreshes, 4);
  ctx.API = async () => { throw new Error("offline"); };
  await ctx.priorityUploadSession("task", "episode", button);
  assert.equal(button.disabled, false);
  await ctx.uploadAll();
  assert.equal(button.disabled, false);
  console.log("Upload-all, start, pause and button styling checks passed");
})().catch(error => { console.error(error); process.exitCode = 1; });
