import assert from "node:assert/strict";
import test from "node:test";

// A DOM tree records semantics and handlers; layout belongs to Chromium acceptance.
class Element {
  constructor(tag) { this.tag=tag; this.children=[]; this.attributes={}; }
  append(...children) { this.children.push(...children); }
  setAttribute(name,value) { this.attributes[name]=value; }
  getAttribute(name) { return this.attributes[name]; }
  querySelectorAll(selector) { return walk(this).filter(n=>"."+(n.className??n.attributes.class)===selector); }
  querySelector(selector) { return this.querySelectorAll(selector)[0]; }
  get textContent() { return this.children.map(c=>c instanceof Element?c.textContent:String(c)).join(""); }
}
// visible.js watches the screen as soon as it loads; nothing here is on a screen.
globalThis.IntersectionObserver=globalThis.MutationObserver=class { observe() {} unobserve() {} };
globalThis.document={documentElement:{dataset:{controls:"installed"}},addEventListener() {},
  createElement:tag=>new Element(tag),createElementNS:(_,tag)=>new Element(tag)};
const root="../../services/dashboard/src/dashboard/console/static/js/shell/";
const {cardNumbers,desk,personPortrait}=await import(root+"virtual-office-details.js");
const {sceneView}=await import(root+"virtual-office-scene.js");
const {flights}=await import(root+"virtual-office-flight.js");
const {moveTracker,talkTracker}=await import(root+"virtual-office-model.js");
const walk=node=>node instanceof Element?[node,...node.children.flatMap(walk)]:[];
const card=(room,id)=>({room,id,title:"Подтверждённое дело",word:"В работе",stage:"work"});
const person=(n,cards=[])=>({id:"worker-"+n,actor:{agent:"codex",session:"session-"+n},name:"Разработчик "+n,
  cards,state:"unknown",word:"неизвестно",known:{board:true,agents:false,overview:false},problems:[]});

test("card numbers require the exact permitted room and preserve the click target",()=>{
  const opened=[],cards=[card("main","42"),card("private","42"),card("main","<script>")];
  const node=cardNumbers(cards,(...target)=>opened.push(target),[{room:"main",task_id:"42"}]);
  const buttons=walk(node).filter(n=>n.tag==="button");
  assert.equal(buttons.length,1); assert.equal(buttons[0].textContent,"42Старт —Прогноз —");
  buttons[0].onclick(); assert.deepEqual(opened,[["main","42"]]);
  assert.equal(cardNumbers(cards,()=>{}).textContent,"");
});

test("card numbers and times follow the board without changing the authorized action",async()=>{
  const {cardView}=await import(root+"virtual-office-model.js");
  const opened=[], item={room:"main",task_id:"synthetic-task",task_number:73,title:"Синтетическое поручение",
    board_stage:"work",state:"in_progress",held_since:"2026-12-31T12:00:00",forecast_at:"2027-01-01T01:00:00Z"};
  const routes=[{room:item.room,task_id:item.task_id}];
  const draw=row=>walk(cardNumbers([cardView(row)],(...target)=>opened.push(target),routes)).find(n=>n.tag==="button");
  const first=draw(item), times=walk(first).filter(n=>n.tag==="time");
  assert.equal(first.children[0].textContent,"№73");
  assert.deepEqual(times.map(n=>n.dateTime),["2026-12-31T12:00:00.000Z","2027-01-01T01:00:00.000Z"]);
  assert.doesNotMatch(first.textContent,/Синтетическое поручение|В работе/);
  assert.match(first.title,/^main №73 ·/);
  assert.match(first.title,/Синтетическое поручение/);
  assert.match(first.attributes["aria-label"],/Синтетическое поручение/);
  assert.match(first.attributes["aria-label"],/Старт/);
  first.onclick(); assert.deepEqual(opened,[[item.room,item.task_id]]);
  const updated=draw({...item,forecast_at:"2027-01-01T02:00:00Z"});
  assert.equal(updated.attributes["data-key"],first.attributes["data-key"]);
  assert.equal(walk(updated).filter(n=>n.tag==="time")[1].dateTime,"2027-01-01T02:00:00.000Z");
  const missing=draw({...item,task_number:-1,held_since:"bad",forecast_at:null,
    created_at:item.held_since,waiting_until:item.forecast_at,remaining_hours:1});
  assert.equal(missing.children[0].textContent,item.task_id);
  assert.equal(walk(missing).filter(n=>n.tag==="time").length,0);
  assert.match(missing.textContent,/Старт —Прогноз —/);
  assert.equal(cardNumbers([cardView(item)],()=>{},[{room:"private",task_id:item.task_id}]).textContent,"");
});

test("number stacks stay bounded and expose authorized incoming event actions",()=>{
  const cards=Array.from({length:9},(_,i)=>card("main",String(i)));
  const routes=cards.map(c=>({room:c.room,task_id:c.id}));
  const node=cardNumbers(cards,()=>{},routes);
  assert.equal(walk(node).filter(n=>n.tag==="button").length,4);
  assert.match(node.textContent,/ещё 5/);
  let opened=0;
  const inbox=cardNumbers([{id:731,room:"inbox",open:()=>opened++}],()=>assert.fail());
  walk(inbox).find(n=>n.tag==="button").onclick(); assert.equal(opened,1);
});

test("unknown states stay factual above the avatar and card buttons are siblings",()=>{
  const node=desk(person(1,[card("main","42")]),{now:Date.now(),nameOf:()=>"",open:()=>{},
    openTask:()=>{},routes:[{room:"main",task_id:"42"}],selected:false});
  const state=walk(node).find(n=>n.className==="vo-current-state");
  assert.equal(state.textContent,"неизвестно"); assert.doesNotMatch(node.textContent,/думает/);
  assert.equal(node.children[0].className,"vo-current");
  assert.equal(node.children[0].children[0],state);
  assert.equal(walk(node).filter(n=>n.tag==="button").length,2);
  for(const button of walk(node).filter(n=>n.tag==="button"))
    assert.equal(walk(button).filter(n=>n.tag==="button").length,1);
});

test("the development room follows the complete live composition without a seat cap",()=>{
  const stations=Object.fromEntries(["in","dispatch","pm","queue","check","release","finance","vera","watch"]
    .map(id=>[id,{id,count:0,state:"free",word:"на связи"}]));
  for(const count of [0,1,4,12,2]) {
    const nodes=sceneView({stations,people:Array.from({length:count},(_,i)=>person(i)),known:true,loading:false,
      empty:null,inbox:{sla:{in_time_share:.9,total:10,target_ms:1000}}},
    {now:Date.now(),nameOf:()=>"",open:()=>{},openPerson:()=>{},openTask:()=>{}});
    const hall=nodes.flatMap(walk).find(n=>n.className==="vo-hall");
    assert.equal(hall.attributes["data-people"],String(count));
    assert.equal(walk(hall).filter(n=>n.className==="vo-person").length,count);
    assert.match(nodes.map(n=>n.textContent).join(""),/SLA · 24 часа · 90/);
  }
});

test("first snapshots and resets do not replay history; only real new transitions move",()=>{
  const tracker=moveTracker(),at=place=>new Map([["main:42",{place,room:"main",id:"42"}]]);
  assert.deepEqual(tracker.next(at("queue")),[]);
  assert.deepEqual(tracker.next(at("queue")),[]);
  assert.equal(tracker.next(at("check"))[0].from,"queue");
  tracker.reset(); assert.deepEqual(tracker.next(at("release")),[]);
  const talk=talkTracker(),now=Date.now();
  const event={id:"one",at:new Date(now).toISOString(),kind:"handoff_offer",source:{agent:"pm"},target:{agent:"codex"}};
  assert.deepEqual(talk.next([event],now),[]);
  assert.deepEqual(talk.next([event],now),[]);
  assert.equal(talk.next([{...event,id:"two"},event],now).length,1);
  talk.reset(); assert.deepEqual(talk.next([{...event,id:"two"}],now),[]);
});


test("reduced motion marks the real destination without creating a flight",()=>{
  const from={dataset:{}},to={dataset:{}};
  const air=flights({},()=>true);
  air.play([{from,to,text:"42"}]);
  assert.equal(air.layer.children.length,0);
  assert.equal(to.dataset.arrived,"");
});


test("owner waiting counts and shared projections keep the same stages with distinct disclosure",async()=>{
  const {flowCards}=await import(root+"virtual-office-flow.js");
  const {routeGroups}=await import(root+"office-route-data.js");
  const visible=Array.from({length:5},(_,i)=>({room:"main",task_id:"WAIT-"+i,title:"WAIT-"+i,
    board_stage:i===0?"me":"waiting",state:"waiting",public_route:{room:"main",task_id:"WAIT-"+i}}));
  const hidden={...visible[1],task_id:"PRIVATE",title:"PRIVATE",public_route:null};
  const other=["paused","check","release","stuck"].map(stage=>({...visible[1],task_id:stage,board_stage:stage}));
  const board={items:[...visible,hidden,...other]},owner=flowCards(board,"wait"),shared=routeGroups(board).waiting;
  assert.equal(owner.length,6); assert.equal(shared.length,6);
  assert.deepEqual(owner.map(c=>c.id),[...visible.map(c=>c.task_id),"PRIVATE"]);
  assert.deepEqual(shared.filter(c=>c.public_route).map(c=>c.task_id),visible.map(c=>c.task_id));
  const numbers=cardNumbers(owner,()=>{},visible.map(c=>c.public_route));
  assert.doesNotMatch(numbers.textContent,/PRIVATE/);
});


test("board flights follow corridors in both directions and suppress blocked paths",()=>{
  const box={left:0,top:0,width:360,height:200};
  const node=(left,top,width,height)=>{
    const n={dataset:{},contains:()=>false,getBoundingClientRect:()=>({left,top,width,height,right:left+width,bottom:top+height})};
    n.closest=()=>n;
    return n;
  };
  const from=node(20,40,40,60),to=node(280,40,40,60),wall=node(130,0,40,120);
  let frames=[];
  Element.prototype.animate=function(points){
    if(this.className==="vo-sheet"&&points[0].transform)frames.push(points);
    return {};
  };
  try {
    const scene={getBoundingClientRect:()=>box,querySelectorAll:()=>[from,to,wall]};
    const air=flights(scene,()=>false);
    air.play([{from,to,text:"42"},{from:to,to:from,text:"43"}]);
    assert.equal(air.layer.querySelectorAll(".vo-signal").length,2);
    assert.equal(frames.length,2);
    for(const path of frames) {
      assert.equal(path[0].offset,0);
      assert.equal(path.at(-1).offset,1);
      const points=path.map(f=>[...f.transform.matchAll(/translate\((-?[\d.]+)px,(-?[\d.]+)px\)/g)][0].slice(1).map(Number));
      assert.ok(points.some(p=>p[1]===128));
      for(let i=1;i<points.length;i++)
        assert.ok(points[i][0]===points[i-1][0]||points[i][1]===points[i-1][1]);
    }
    frames=[];
    wall.getBoundingClientRect=()=>({left:130,top:-10,right:170,bottom:210,width:40,height:220});
    air.play([{from,to,text:"44"}]);
    assert.equal(frames.length,0);
    assert.equal(to.dataset.arrived,"");
  } finally {delete Element.prototype.animate;}
});


test("development groups require confirmed presence and keep cards and seat actions",()=>{
  const stations=Object.fromEntries(["in","dispatch","pm","queue","check","release","finance","vera","watch"]
    .map(id=>[id,{id,count:0,state:"free",word:"на связи"}]));
  const people=Array.from({length:5},(_,i)=>person(i));
  people[2].cards=[card("main","42")];
  people[3].busy=true;
  const sessions=[
    {id:people[0].id,live:true,state:"free",sleeping:true},
    {id:people[1].id,live:false,state:"unknown",sleeping:false},
    {id:people[2].id,live:true,state:"work",sleeping:true},
    {id:people[3].id,live:true,state:"work",sleeping:true},
    {id:people[4].id,live:true,state:"unknown",sleeping:true},
  ];
  const clicked=[], on={now:Date.now(),nameOf:()=>"",open:()=>{},
    openPerson:(id,node)=>clicked.push([id,node]),openTask:()=>{},routes:[{room:"main",task_id:"42"}]};
  const draw=rows=>sceneView({stations,people,sessions:rows,known:true,loading:false,empty:null},on)
    .flatMap(walk).find(node=>node.className==="vo-hall");
  const before=JSON.stringify({people,sessions});
  const hall=draw(sessions), list=walk(hall).find(node=>node.className==="vo-desks");
  const seats=list.children.filter(node=>node.attributes["data-seat"]);
  assert.equal(seats.length,5);
  assert.deepEqual(seats.map(node=>[node.attributes["data-key"],node.attributes["data-presence"]]),[
    [people[2].id,"awake"],[people[3].id,"awake"],[people[0].id,"sleep"],
    [people[1].id,"unknown"],[people[4].id,"unknown"],
  ]);
  const button=walk(seats[2]).find(node=>node.className==="vo-person");
  button.onclick({currentTarget:button});
  assert.deepEqual(clicked,[[people[0].id,button]]);
  assert.equal(walk(hall).filter(node=>node.attributes["data-vo-card"]==="42").length,1);
  assert.equal(JSON.stringify({people,sessions}),before);
  const lost=walk(draw([])).filter(node=>node.attributes["data-presence"]);
  assert.ok(lost.every(node=>node.attributes["data-presence"]==="unknown"));
  const waking=walk(draw(sessions.map(row=>({...row,sleeping:false,state:"work"}))))
    .find(node=>node.attributes["data-key"]===people[0].id);
  assert.equal(waking.attributes["data-presence"],"awake");
  assert.equal(waking.attributes["data-seat"],seats[2].attributes["data-seat"]);
});


test("an unknown presence group preserves the last trace instead of replacing participant facts",()=>{
  const now=Date.now();
  const member={...person(0),known:{board:true,agents:true,overview:true},seenAt:now-60000};
  const stations=Object.fromEntries(["in","dispatch","pm","queue","check","release","finance","vera","watch"]
    .map(id=>[id,{id,count:0,state:"free",word:"на связи"}]));
  const on={now,nameOf:()=>"",open:()=>{},openPerson:()=>{},openTask:()=>{}};
  const draw=loading=>sceneView({stations,people:[member],known:true,loading,empty:null},on)
    .flatMap(walk).find(node=>node.className==="vo-hall");
  const hall=draw(false);
  assert.match(walk(hall).find(node=>node.className==="vo-group-title").textContent,/Состояние неизвестно/);
  const seat=walk(hall).find(node=>node.attributes["data-seat"]);
  assert.equal(seat.attributes["data-presence"],"unknown");
  const state=walk(seat).find(node=>node.className==="vo-current-state");
  assert.match(state.textContent,/был на связи/);
  assert.doesNotMatch(state.textContent,/неизвестно/i);
  const button=walk(seat).find(node=>node.className==="vo-person");
  assert.equal(button.attributes["data-state"],"unknown");
  assert.doesNotMatch(button.textContent,/неизвестно/i);
  assert.equal(walk(draw(true)).filter(node=>node.className==="vo-group-title").length,0);
});


test("developer silhouettes use only the reported family and keep model and task actions",()=>{
  for(const [model,maker] of [["gpt-6.3-astra","gpt"],["claude-sonnet-5","claude"],
    ["Astra 6.3","gpt"],["opencode/kimi","opencode"],["claude","claude"],["gemini-3","gemini"],[null,"none"],["unknown","none"],
    ["another-model","other"]]) {
    const member={...person(1),face:"dot",model,state:"work"};
    const node=desk(member,{now:Date.now(),nameOf:()=>"",open:()=>{},openTask:()=>{}});
    const face=walk(node).find(n=>n.className==="portrait vo-developer");
    const panel = personPortrait(member, "panel");
    assert.equal(panel.attributes["data-maker"],maker);
    assert.deepEqual(walk(panel).map(n=>n.tag),walk(face).map(n=>n.tag));
    assert.notEqual(walk(panel).find(n=>n.tag==="clipPath").attributes.id,
      walk(face).find(n=>n.tag==="clipPath").attributes.id);
    assert.equal(face.attributes["data-maker"],maker);
    assert.equal(face.attributes["aria-hidden"],"true");
    assert.equal(walk(face).filter(n=>n.tag==="img").length,0);
    const dots=walk(face).filter(n=>n.attributes.class==="vo-matrix-dot");
    assert.equal(dots.length>0,maker!=="none");
    const plate=walk(node).find(n=>n.className==="vo-plate");
    assert.equal(plate.title,model??plate.textContent);
    assert.equal(node.attributes["data-key"],"worker-1");
    const idle=desk({...person(1),model,state:"free",cards:[],busy:false},{now:Date.now(),nameOf:()=>"",open:()=>{},openTask:()=>{}});
    assert.equal(walk(idle).some(n=>n.attributes.class==="vo-matrix-dot"),maker!=="none");
  }
});
