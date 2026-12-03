const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync("web/app.js", "utf8");
const css = fs.readFileSync("web/style.css", "utf8");
assert.match(source, /value="all" selected>四路视频/);
assert.match(css, /\.replay-grid\.single-camera\{grid-template-columns:minmax\(0,1fr\)/);
assert.match(css, /\.modal\.wide\.replay-focused\{max-width:1440px/);
const cells = Array.from({length:4}, (_, i) => ({dataset:{replayCamera:String(i)}, hidden:false}));
function classes() {
  const values = new Set();
  return {values, toggle:(name, on) => on ? values.add(name) : values.delete(name)};
}
const grid = {classList:classes()}, modal = {classList:classes()}, select = {value:"all"};
const caches = [[{bitmap:"0"}], [{bitmap:"1"}], [{bitmap:"2"}], [{bitmap:"3"}]];
const rp = {cameraIds:[0,1,2,3], viewCamera:null, caches, playing:true, t:1.25,
  offsetMs:15, generation:7, pending:"request"};
const ctx = {S:{replay:rp},
  $: selector => selector.includes("replay-grid") ? grid : selector.includes(".modal") ? modal : select,
  $$: () => cells,
};
vm.createContext(ctx);
vm.runInContext(source.slice(source.indexOf("function setReplayView("), source.indexOf("function stopReplay(")), ctx);
ctx.setReplayView("2");
assert.equal(rp.viewCamera, 2);
assert.deepEqual(cells.map(cell=>cell.hidden), [true,true,false,true]);
assert.equal(grid.classList.values.has("single-camera"), true);
assert.equal(modal.classList.values.has("replay-focused"), true);
ctx.setReplayView("1");
assert.deepEqual(cells.map(cell=>cell.hidden), [true,false,true,true]);
ctx.setReplayView("all");
assert.deepEqual(cells.map(cell=>cell.hidden), [false,false,false,false]);
assert.equal(grid.classList.values.has("single-camera"), false);
assert.equal(modal.classList.values.has("replay-focused"), false);
assert.equal(select.value, "all");
assert.equal(rp.caches, caches);
assert.equal(rp.t, 1.25);
assert.equal(rp.playing, true);
assert.equal(rp.offsetMs, 15);
assert.equal(rp.generation, 7);
assert.equal(rp.pending, "request");
rp.cameraIds = [0,1];
ctx.setReplayView("2");
assert.equal(rp.viewCamera, null);
ctx.setReplayView("invalid");
assert.equal(rp.viewCamera, null);
console.log("Instant four/single camera switching, cache retention and layout checks passed");
