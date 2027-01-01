import assert from "node:assert/strict";
import test from "node:test";

const base="../../services/dashboard/src/dashboard/console/static/js/shell/";
globalThis.document={documentElement:{dataset:{controls:"installed"}}};
const {STAGES,BRANCHES,OWNERS,releaseStep,isReturn}=await import(base+"virtual-office-zones.js");
const {cardsAt,placeOf}=await import(base+"virtual-office-model.js");
const pull=(state,extra={})=>({state,ci:"success",sync:"fresh",...extra});

test("eleven stages and six branches all name who answers for them",()=>{
  assert.equal(STAGES.length,11);assert.equal(BRANCHES.length,6);
  assert.deepEqual(Object.keys(OWNERS).sort(),[...STAGES,...BRANCHES].sort());
});

test("GitHub facts refine the board stage and never invent one",()=>{
  const step=(board_stage,...revisions)=>releaseStep({board_stage,revisions});
  assert.equal(step("check"),"check");assert.equal(step("release"),"release");
  assert.equal(step("check",pull("open",{ci:"running"})),"ci");
  assert.equal(step("check",pull("open",{ci:"failed"})),"ci");
  assert.equal(step("check",pull("open")),"check");
  assert.equal(step("release",pull("open")),"release");
  assert.equal(step("release",pull("merged",{release:"running"})),"deploy");
  assert.equal(step("release",pull("merged"),pull("open")),"release");
  assert.equal(step("release",pull("closed"),pull("merged")),"deploy");
  for(const doubt of [{sync:"stale"},{sync:"error"},{changed:true},{ambiguous:true}])
    assert.equal(step("release",pull("merged",doubt)),"release");
});

test("a held card stays with its holder, a free one waits in its own branch",()=>{
  const item=(board_stage,holder=null)=>({room:"main",task_id:board_stage,state:"in_progress",board_stage,holder});
  assert.match(placeOf(item("waiting",{agent:"codex",session:"a"})),/^person:/);
  assert.equal(placeOf(item("waiting")),"hold");assert.equal(placeOf(item("paused")),"hold");
  assert.equal(placeOf(item("me")),"ask");assert.equal(placeOf(item("new")),"queue");
  assert.equal(placeOf(item("work",{agent:"sender",session:"a"})),"out");
  const board={items:[item("waiting",{agent:"codex",session:"a"}),item("new")]};
  assert.deepEqual(cardsAt(board,"hold").map(c=>c.id),["waiting"]);
});

test("only a step back to work or the queue is a return",()=>{
  assert.equal(isReturn("check","person:x"),true);assert.equal(isReturn("ci","queue"),true);
  assert.equal(isReturn("person:x","queue"),true);
  for(const [a,b] of [["queue","person:x"],["person:x","check"],["ci","check"],["queue","hold"],["hold","queue"],[null,"queue"],["finance","queue"]])
    assert.equal(isReturn(a,b),false,a+" "+b);
});
