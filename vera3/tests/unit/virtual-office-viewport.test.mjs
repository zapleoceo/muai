import assert from "node:assert/strict";
import test from "node:test";

class Element {
  constructor(tag) {this.tag=tag;this.children=[];this.style={setProperty(key,value) {this[key]=value;}};this.attributes={};this.clientWidth=0;}
  append(...nodes) {this.children.push(...nodes);}
  setAttribute(key,value) {this.attributes[key]=value;}
  scrollTo(x,y) {this.scroll=[x,y];}
}
globalThis.document={documentElement:{dataset:{controls:"installed"}},createElement:tag=>new Element(tag)};
const observers=[];
globalThis.ResizeObserver=class {
  constructor(fn) {this.fn=fn;this.observed=[];observers.push(this);}
  observe(node) {this.observed.push(node);}
  disconnect() {this.observed=[];}
};
const base="../../services/dashboard/src/dashboard/console/static/js/shell/";
const {officeViewport}=await import(base+"virtual-office-viewport.js");
const {sceneBox,localRect}=await import(base+"virtual-office-geometry.js");
const {sceneCorridor}=await import(base+"virtual-office-routing.js");
const {flightOffsets}=await import(base+"virtual-office-flight.js");

test("fit, zoom, resizing and scene growth retain a single map and bounded controls",()=>{
  const map=new Element("map");map.offsetHeight=600;
  let stopped=0;
  const view=officeViewport(map,{changed:()=>stopped++});
  const [less,value,more,fit]=view.controls.children;
  for(const width of [375,768,1280,1440]) {
    view.root.clientWidth=width;fit.onclick();
    const scale=Number(map.style.transform.match(/[\d.]+/)[0]);
    assert.ok(parseFloat(view.root.children[0].style.width)<=width);
    assert.equal(parseFloat(view.root.children[0].style.height),600*scale);
    assert.equal(view.root.children[0].children[0],map);
    assert.deepEqual(view.root.scroll,[0,0]);
    more.onclick();assert.ok(Number(map.style.transform.match(/[\d.]+/)[0])>scale);
    assert.equal(value.textContent.endsWith("%"),true);
  }
  for(let i=0;i<20;i++)more.onclick();
  assert.equal(map.style.transform,"scale(2)");assert.equal(more.disabled,true);
  for(let i=0;i<30;i++)less.onclick();
  assert.equal(map.style.transform,"scale(0.25)");assert.equal(less.disabled,true);
  map.offsetHeight=900;observers.at(-1).fn();
  assert.equal(view.root.children[0].style.height,"225px");
  const before=stopped;view.update();assert.equal(stopped,before);
  view.destroy();assert.deepEqual(observers.at(-1).observed,[]);
});

test("automatic fit to more cards does not reset an already observed journal",()=>{
  const map=new Element("map");map.offsetHeight=600;
  let stopped=0;
  const view=officeViewport(map,{changed:()=>stopped++});
  view.root.clientWidth=1363;view.root.offsetWidth=1363;
  view.hold(false,true);
  const before=stopped, oldScale=map.style.transform;
  map.offsetHeight=1250;observers.at(-1).fn();
  assert.notEqual(map.style.transform,oldScale);
  assert.equal(stopped,before);
  view.root.clientWidth=1348;view.update();
  assert.equal(stopped,before,"Scrollbar does not resize natural layout or reset the event log");
  view.controls.children[2].onclick();
  assert.ok(stopped>before,"Explicit zoom may stop stale visual motion");
  view.destroy();
});

test("scaled, scrolled DOM keeps forward and reverse corridors in scene coordinates",()=>{
  for(const scale of [.25,.5,1,2]) {
    const left=-100,top=-40;
    const rect=(x,y,w,h)=>({left:left+x*scale,top:top+y*scale,
      right:left+(x+w)*scale,bottom:top+(y+h)*scale,width:w*scale,height:h*scale});
    const node=(x,y,w,h)=>({getBoundingClientRect:()=>rect(x,y,w,h),contains:()=>false,
      closest(){return this;}});
    const from=node(20,40,40,60),to=node(280,40,40,60),wall=node(130,0,40,120);
    const scene={offsetWidth:360,getBoundingClientRect:()=>rect(0,0,360,200),querySelectorAll:()=>[from,to,wall]};
    const box=sceneBox(scene);
    assert.equal(box.scale,scale);assert.equal(box.width,360);assert.equal(box.height,200);
    assert.equal(localRect(from,box).left,20);
    for(const [a,b,s,t] of [[[40,70],[300,70],from,to],[[300,70],[40,70],to,from]]) {
      const route=sceneCorridor(scene,box,a,b,s,t);
      assert.equal(route.distance,376);
      assert.deepEqual(route.points[0],a);assert.deepEqual(route.points.at(-1),b);
      assert.ok(route.points.some(p=>p[1]===128));
    }
  }
});

test("fractional scaled paths always give monotonic valid Web Animation offsets",()=>{
  for(const points of [
    [[31.99,43.2],[31.99,100.10000000000002],[420.1333333333333,100.10000000000002],[420.1333333333333,40.10000000000001]],
    [[1.0000000000000002,2],[1.0000000000000002,2],[900.0000000000001,2],[900.0000000000001,999.3333333333334]],
  ]) {
    const offsets=flightOffsets(points).map(p=>p.offset);
    assert.equal(offsets[0],0);assert.equal(offsets.at(-1),1);
    assert.ok(offsets.every((n,i)=>n>=0&&n<=1&&(!i||n>=offsets[i-1])));
  }
});
