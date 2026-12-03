// Run: node tests/projection.test.js
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const code = fs.readFileSync("web/app.js", "utf8");
const labels = [];
const positions = [];
const radii = [];
let dots = 0;
const context = {
  S: {status:{rigids:[{id:0,name:"head"},{id:7,name:"三角铁"}]}},
  OV: {}, rigidName: (id) => id === "7" ? "三角铁" : "head",
  qrot: (q,p) => p,
};
vm.createContext(context);
vm.runInContext(code.slice(code.indexOf("function displayOnlyRigid("), code.indexOf("function drawLiveOverlay(")), context);
const canvas = new Proxy({
  arc: (x,y,radius) => { dots++; positions.push([x,y]); radii.push(radius); }, fillText: (text) => labels.push(text),
}, {get: (object,key) => object[key] || (() => {})});
const identity = [[1,0,0,0],[0,1,0,0],[0,0,1,0],[0,0,0,1]];
const params = {head_rigid:0,handeye:{T_cam0_head:identity},cameras:{"0":{
  intrinsic:{fx:200,fy:200,cx:240,cy:150},rot:[1,0,0,0,1,0,0,0,1],trans:[0,0,0],
}}};
const head = {p:[0,0,0],q:[0,0,0,1],track:true};
const helper = {p:[0,0,1000],q:[0,0,0,1],track:true,name:"三角铁",display_only:true,
  markers:[[-30,0,1000],[30,0,1000],[0,30,1000]]};
context.drawProjectionOn(canvas,0,{"0":head,"7":helper},[],params);
assert.deepEqual(labels,["三角铁 P1","三角铁 P2","三角铁 P3"]);
assert.equal(dots,3,"Project only the three measured markers, not the rigid origin");
assert.deepEqual(positions,[[234,150],[246,150],[240,156]]);
assert.deepEqual(radii,[2,2,2],"Measured rigid marker sizes must remain unchanged");
radii.length=0;
context.drawProjectionOn(canvas,0,{"0":head},[{name:"left",bones:[
  {id:0,name:"wrist",p:[0,0,1000]},
  {id:1,name:"index1",p:[30,0,1000]},
]}],params);
assert.deepEqual(radii,[4 / 3,5.2 / 3],"Shared preview/replay hand dots must be two thirds of their original size");
labels.length=0; dots=0;
context.drawProjectionOn(canvas,0,{"0":head,"7":{...helper,track:false}},[],params);
assert.equal(labels.length,3,"Measured markers remain visible even when rigid pose solving is lost");
labels.length=0; dots=0;
assert.equal(context.headRigidId({"7":helper},{}),null,"Helper must not substitute for missing head");
context.drawProjectionOn(canvas,0,{"0":head},[],params);
assert.equal(labels.length,0,"Absent helper must not change the projection");
context.drawProjectionOn(canvas,0,{"0":head,"7":{...helper,markers:[]}},[],params);
assert.equal(dots,0,"No measured markers means no invented points");
context.drawProjectionOn(canvas,0,{"0":head,"7":{...helper,markers:[null,[30,0,1000],[NaN,0,1000]]}},[],params);
assert.deepEqual(labels,["三角铁 P2"],"Missing markers must retain the original point slot");
assert.equal(dots,1);
labels.length=0; dots=0;
context.MO_COLORS=["#ffb84a"];
context.qrot=() => { throw new Error("Helper must not draw synthetic orientation axes"); };
vm.runInContext(code.slice(code.indexOf("function drawPoseScene("), code.indexOf("function drawMocap(")), context);
context.drawPoseScene(canvas,480,300,1,{zoom:1,yaw:0,pitch:0},{"7":helper},{},() => "origin",[]);
assert.equal(dots,3,"3D scene must also display the three measured points only");
assert.deepEqual(labels,["三角铁 P1","三角铁 P2","三角铁 P3"]);
labels.length=0; dots=0;
context.drawPoseScene(canvas,480,300,1,{zoom:1,yaw:0,pitch:0},{"7":{...helper,markers:[]}},{},() => "origin",[]);
assert.equal(dots,1,"Missing marker association must not hide a tracked rigid entirely");
assert.deepEqual(labels,["三角铁（刚体位置，非Marker）"]);
console.log("Display-only rigid projection checks passed");
