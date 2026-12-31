import assert from "node:assert/strict";
import test from "node:test";

// Browser geometry and paint remain Chromium acceptance; this drives the real scheduler.
const rect=(left=0,top=0,width=1000,height=1000)=>({left,top,width,height,right:left+width,bottom:top+height});
class Element {
  constructor(tag) { this.tag=tag;this.children=[];this.dataset={};this.style={};this.isConnected=true;this.offsetWidth=40; }
  append(...children) { for(const child of children){this.children.push(child);if(typeof child==="object")child.parent=this;} }
  setAttribute(name,value) { if(name.startsWith("data-"))this.dataset[name.slice(5)]=String(value); }
  removeAttribute(name) { delete this.dataset[name.slice(5)]; }
  remove() { this.isConnected=false;if(this.parent)this.parent.children=this.parent.children.filter(c=>c!==this); }
  getBoundingClientRect() { return this.box??rect(); }
  getTotalLength() { return 100; }
  querySelector() { return this.children.find(c=>c instanceof Element)??null; }
  animate() { return this.run={playState:"running",cancel(){this.playState="idle";}}; }
  get textContent() { return this.children.map(c=>c instanceof Element?c.textContent:String(c)).join(""); }
}
const frames=new Map();let sequence=0;
globalThis.requestAnimationFrame=fn=>{frames.set(++sequence,fn);return sequence;};
globalThis.cancelAnimationFrame=id=>frames.delete(id);
globalThis.document={hidden:false,documentElement:{dataset:{controls:"installed"}},
  createElement:tag=>new Element(tag),createElementNS:(_,tag)=>new Element(tag),
  addEventListener(){},removeEventListener(){}};
globalThis.CSS={escape:v=>v,supports:()=>true};
let reduced=false;
globalThis.matchMedia=()=>({get matches(){return reduced;},addEventListener(){},removeEventListener(){}});
const {officeCourier}=await import("../../services/dashboard/src/dashboard/console/static/js/shell/virtual-office-courier.js");
const tick=()=>{const pending=[...frames.values()];frames.clear();for(const fn of pending)fn();};

function setup(scale=1) {
  const seats=new Map(),trays=new Map(),now=Date.now(),poses=[];
  for(const [index,id] of [..."abcdefghij"].entries()) {
    const seat=new Element("article");seat.box=rect(50+(index%2)*450,30+Math.floor(index/2)*180,200,100);
    seat.contains=node=>node.seat===seat;seats.set(id,seat);
    for(const [i,kind] of ["in","work","out"].entries()) {
      const tray=new Element("aside");tray.box=rect(seat.box.left+20+i*55,seat.box.top+40,30,20);
      tray.closest=selector=>selector==="[data-seat]"?seat:null;tray.seat=seat;
      const folder=new Element("span");folder.dataset.folder="47";tray.append(folder);trays.set(id+":"+kind,tray);
    }
  }
  const scene={querySelectorAll:()=>[...seats.values()],querySelector:selector=>{
    const [,seat,kind]=selector.match(/data-seat="([^"]+)".*data-tray="([^"]+)"/);return trays.get(seat+":"+kind);
  }};
  const mail=officeCourier(scene,{onPose:(...args)=>poses.push(args)});
  mail.layer.offsetWidth=1000;
  mail.layer.box=rect(0,0,1000*scale,1000*scale);
  for(const node of [...seats.values(),...trays.values()]) {
    const r=node.box;node.box=rect(r.left*scale,r.top*scale,r.width*scale,r.height*scale);
  }
  const offer=(n,from,to,extra={})=>({id:"event-"+n,offer_id:"offer-"+n,task_id:"D-"+n,
    room:"demo",task_number:47,kind:"offered",active:true,at:new Date(now).toISOString(),from,to,...extra});
  const pairs=[offer(1,"a","b"),offer(2,"d","c"),offer(3,"e","f"),offer(4,"h","g"),offer(5,"i","j")];
  return {mail,poses,pairs,offer,send:events=>mail.update(events,now),packets:()=>mail.layer.children};
}

test("four independent forward and return transfers run; the fifth waits for a slot",()=>{
  const s=setup();
  try {
    s.send([]);s.send(s.pairs);
    assert.equal(s.packets().length,4);
    assert.deepEqual(s.poses,[["a","out"],["d","out"],["e","out"],["h","out"]]);
    s.send(s.pairs);assert.equal(s.packets().length,4);
    s.packets()[0].children[1].run.playState="finished";tick();
    assert.equal(s.packets().length,4);
    assert.deepEqual(s.poses.slice(-2),[["b","in"],["i","out"]]);
    for(const packet of s.packets())packet.children[1].run.playState="finished";
    tick();assert.equal(s.packets().length,0);
    s.send(s.pairs);assert.equal(s.packets().length,0);
  } finally {s.mail.destroy();}
});

test("shared ports and the same card serialize while independent transfers use free slots",()=>{
  const s=setup();
  try {
    const events=[s.pairs[0],s.offer(6,"a","c"),s.offer(7,"d","e",{task_id:s.pairs[0].task_id}),s.pairs[3]];
    s.send([]);s.send(events);
    assert.equal(s.packets().length,2);
    assert.deepEqual(s.poses,[["a","out"],["h","out"]]);
    s.packets()[0].children[1].run.playState="finished";tick();
    assert.equal(s.packets().length,3);
    assert.deepEqual(s.poses.slice(-3),[["b","in"],["a","out"],["d","out"]]);
  } finally {s.mail.destroy();}
});

test("acceptance waits for delivery and then moves only from inbox to work tray",async()=>{
  const s=setup();
  try {
    const take={...s.pairs[0],id:"accepted",kind:"accepted",active:false};
    s.send([]);s.send([take,...s.pairs.slice(0,4)]);
    assert.equal(s.packets().length,4);
    s.packets()[0].children[1].run.playState="finished";tick();
    assert.deepEqual(s.poses.at(-1),["b","in"]);
    assert.equal(s.packets().length,4);
    await new Promise(resolve=>setTimeout(resolve,160));tick();
    const accepted=s.packets().at(-1).children[1];
    assert.equal(accepted.style.offsetPath,'path("M535.0 80.0 L590.0 80.0")');
    accepted.run.playState="finished";tick();
    assert.deepEqual(s.poses.at(-1),["b","work"]);
    assert.equal(s.poses.filter(([seat,action])=>seat==="b"&&action==="in").length,1);
  } finally {s.mail.destroy();}
});

test("baseline, revoked numbers, reduced motion and destruction do not replay mail",()=>{
  const s=setup();
  try {
    s.send(s.pairs);assert.equal(s.packets().length,0);
    s.mail.stop();s.send([]);s.send(s.pairs);assert.equal(s.packets().length,4);
    s.send(s.pairs.map(e=>({...e,task_number:null})));assert.equal(s.packets().length,0);
    s.mail.stop();reduced=true;s.send([]);s.send(s.pairs);assert.equal(s.packets().length,0);
    reduced=false;s.mail.destroy();s.send([]);s.send(s.pairs);assert.equal(s.packets().length,0);
  } finally {reduced=false;s.mail.destroy();}
});


test("scaled couriers retain the same four legal tracks and cancel on scale change",()=>{
  let baseline;
  for(const scale of [.25,.5,1,2]) {
    const s=setup(scale);
    try {
      s.send([]);s.send(s.pairs);
      assert.equal(s.packets().length,4);
      const paths=s.packets().map(packet=>packet.children[1].style.offsetPath);
      baseline??=paths;assert.deepEqual(paths,baseline);
      s.mail.layer.box=rect(0,0,1000*scale*1.1,1000*scale*1.1);
      tick();assert.equal(s.packets().length,0);
      s.send(s.pairs);assert.equal(s.packets().length,0);
    } finally {s.mail.destroy();}
  }
});
