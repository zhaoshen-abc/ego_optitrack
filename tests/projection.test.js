// Run: node tests/projection.test.js
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const code = fs.readFileSync("web/app.js", "utf8");
const labels = [];
let dots = 0;
const context = {
  S: {status:{rigids:[{id:0,name:"head"},{id:7,name:"三角铁"}]}},
  OV: {}, rigidName: (id) => id === "7" ? "三角铁" : "head",
  qrot: (q,p) => p,
};
vm.createContext(context);
vm.runInContext(code.slice(code.indexOf("function displayOnlyRigid("), code.indexOf("function drawLiveOverlay(")), context);
const canvas = new Proxy({
  arc: () => dots++, fillText: (text) => labels.push(text),
}, {get: (object,key) => object[key] || (() => {})});
const identity = [[1,0,0,0],[0,1,0,0],[0,0,1,0],[0,0,0,1]];
const params = {head_rigid:0,handeye:{T_cam0_head:identity},cameras:{"0":{
  intrinsic:{fx:200,fy:200,cx:240,cy:150},rot:[1,0,0,0,1,0,0,0,1],trans:[0,0,0],
}}};
const head = {p:[0,0,0],q:[0,0,0,1],track:true};
const helper = {p:[0,0,1000],q:[0,0,0,1],track:true,name:"三角铁",display_only:true,
  markers:[[-30,0,1000],[30,0,1000],[0,30,1000]]};
context.drawProjectionOn(canvas,0,{"0":head,"7":helper},[],params);
assert.equal(labels.length,1);
assert.equal(labels[0],"三角铁 · ID 7");
assert.equal(dots,4,"Project helper origin and its three measured markers");
labels.length=0; dots=0;
context.drawProjectionOn(canvas,0,{"0":head,"7":{...helper,track:false}},[],params);
assert.equal(labels.length,0,"Do not project lost helper poses");
assert.equal(context.headRigidId({"7":helper},{}),null,"Helper must not substitute for missing head");
context.drawProjectionOn(canvas,0,{"0":head},[],params);
assert.equal(labels.length,0,"Absent helper must not change the projection");
console.log("Display-only rigid projection checks passed");
