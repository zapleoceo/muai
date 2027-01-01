/** Рабочий стол: как работа идёт через Офис, от входа до выпуска, и кто её сейчас делает. Только чтение. */
import { h } from "../dom.js";
import { utcMs } from "../format.js";
import { patchChildren } from "../patch.js";
import { learnModels } from "../portraits.js";
import { mapData, moveTracker, stationOf, talkTracker } from "./virtual-office-model.js";
import { cardsPanel } from "./virtual-office-cards.js";
import { LOAD, loadMark } from "./virtual-office-details.js";
import { officePeople, roleCalls } from "./virtual-office-people.js";
import { closedCards, FLOW } from "./virtual-office-flow.js";
import { flights } from "./virtual-office-flight.js";
import { workLinks } from "./virtual-office-links.js";
import { eventScope } from "./virtual-office-scope.js";
import { officeLanes } from "./virtual-office-lanes.js";
import { officeDemo } from "./virtual-office-demo.js";
import { sceneView } from "./virtual-office-scene.js";
import { officeViewport } from "./virtual-office-viewport.js";
import { officeMotion } from "./virtual-office-motion.js";
import { officePanel } from "./virtual-office-panel.js";
import { officeReads } from "./virtual-office-reads.js";
import { officeState, PERSON, SOURCE, STATUS, UNKNOWN, when } from "./virtual-office-state.js";
import { officeStations } from "./virtual-office-stations.js";
import { arrangeStudio, workshop } from "./virtual-office-workshop.js";

const METRICS = ["total","wait","problems"], QUIET_AT_ZERO = new Set(["wait","problems"]);
const control = (label,key,fn) => h("button",{type:"button",class:"plain vo-control","data-vo-control":key,onclick:fn},label);

export function virtualOffice(ctx) {
  const s=officeState();
  const {sourceState,safeData,personOf,nameOf,peopleSources}=s;
  const root=h("section",{class:"vo-office","aria-label":"Виртуальный офис"});
  const content=h("div",{id:"vo-content",class:"vo-content"});
  const metrics=h("p",{class:"vo-metrics","aria-label":"Сводка"});
  const status=h("p",{class:"vo-times"});
  const news=h("p",{class:"vo-news","aria-live":"polite"});
  const legend=h("p",{class:"vo-legend"},...LOAD.flatMap(([key,sign,word,why])=>[h("span",{title:why},loadMark(key,sign),word)," "]));
  const panel=cardsPanel({close:()=>select(null),openTask:(room,id)=>ctx.task(room,id),changed:()=>renderPanel(Date.now())});
  const media=matchMedia("(prefers-reduced-motion: reduce)");
  const floor=h("div",{class:"vo-scene",role:"group","aria-label":"Путь работы через Офис"});
  const lanes=officeLanes(floor), scope=eventScope(floor,lanes,nameOf);
  const air=flights(floor,()=>media.matches,lanes), moved=moveTracker(), talked=talkTracker(), links=workLinks(floor);
  const closed=closedCards(()=>renderPanel(Date.now()));
  const cells={};
  const shown=()=>reads.shown();
  const {select,renderPanel,follow,arrivals}=officePanel(s,{ctx,panel,closed,cells,floor,media});
  const studio=workshop(floor,{shown,news,media});
  const {animate,showLinks}=officeMotion(s,{floor,news,air,moved,talked,links});
  const {stationsAt}=officeStations(s);

  const collapse=control("Свернуть","collapse",()=>{
    content.hidden=!content.hidden;
    events.hidden=demo.hidden=content.hidden;
    collapse.setAttribute("aria-expanded",String(!content.hidden));
    collapse.textContent=content.hidden?"Развернуть":"Свернуть";
    if (content.hidden) select(null);
  });
  collapse.setAttribute("aria-controls",content.id);
  collapse.setAttribute("aria-expanded","true");
  const events=control("События","events",()=>select("events",events));
  events.setAttribute("aria-controls",panel.root.id);
  events.setAttribute("aria-expanded","false");
  const reread=control("Обновить","refresh",()=>{arrivals.refresh();void reads.refresh();});
  for (const key of METRICS) {
    const strong=h("strong",{},"—"), el=h("button",{type:"button","data-vo-metric":key,"data-state":"unknown",
      "aria-controls":panel.root.id,"aria-expanded":"false",onclick:()=>select(key,el)},strong," ",FLOW[key].label);
    cells[key]={strong,el}; metrics.append(el);
  }
  const viewport=officeViewport(h("div",{class:"vo-map"},floor,lanes.layer,links.layer,scope.layer,scope.plot,air.layer,studio.layer),{changed:settle});
  content.append(h("div",{class:"vo-stage"},h("div",{class:"vo-instruments"},metrics,scope.root,viewport.controls),viewport.root,news,legend,status),panel.root);
  const demo=control("Демо","demo",()=>officeDemo({floor,air,news}));
  root.append(h("header",{class:"vo-head"},h("h2",{},"Виртуальный офис"),h("div",{class:"vo-controls"},events,demo,reread,collapse)),content);
  media.addEventListener("change",()=>{if(media.matches)settle();});

  /** Сцену не видно: накопленное за это время потом не проигрывается. */
  function settle() {scope.clear();s.hallReady=false;moved.reset();talked.reset();air.stop();studio.stop();floor.getAnimations().forEach(a=>a.cancel());}

  function draw() {
    const priorHall=floor.querySelector(".vo-hall"), priorCount=s.people.length, priorHeight=priorHall?.offsetHeight;
    const now=Date.now(), overview=safeData("overview"), sources=peopleSources(now);
    root.dataset.activityState=sourceState("activity",now);
    s.state=mapData(safeData("board"),safeData("inbox"));
    s.events=safeData("activity")?.items??null; s.handed=safeData("activity")?.handoffs??null; s.transfers=safeData("activity")?.transfers??[];
    s.calls=roleCalls(overview);
    learnModels((overview?.registrations??[]).map(r=>({actor:{agent:r.principal,session:r.session_name},model:r.configured_model})));
    learnModels((overview?.models??[]).map(r=>({actor:{agent:r.principal,session:r.session_name},model:r.model})));
    learnModels(s.people.map(p=>({actor:p.actor,model:p.model})));
    s.people=officePeople({board:safeData("board"),agents:safeData("agents"),overview},{now,sources,events:s.events??[]})
      .filter(p=>!stationOf(p.actor));
    // Ответ реестра меняет строку держателя на строку сессии: участник тот же, панель остаётся на нём.
    if (s.selected?.startsWith(PERSON) && s.lastSeen && !s.people.some(p=>PERSON+p.id===s.selected)) {
      const same=personOf(s.lastSeen.actor);
      if (same) s.selected=PERSON+same.id;
    }
    for (const [id,{el,strong}] of Object.entries(cells)) {
      const known=s.state[id]!==null, source=sourceState("board",now);
      el.dataset.state=!known&&source==="fresh"?"unknown":source;
      el.toggleAttribute("data-quiet",QUIET_AT_ZERO.has(id)&&s.state[id]===0);
      el.title=STATUS[el.dataset.state]; strong.textContent=known?String(s.state[id]):source==="loading"?"—":UNKNOWN;
    }
    const snapshot=studio.snapshot(s,now);
    s.offers=snapshot.offers;
    s.stations=stationsAt(now);
    patchChildren(floor,arrangeStudio(sceneView({stations:s.stations,people:s.people,
      sessions:snapshot.sessions,inbox:safeData("inbox"),known:sources==="fresh",loading:sources==="loading",empty:sources==="loading"?null:sources!=="fresh"?"Сессии: "+STATUS[sources]+".":s.people.length?null:"Сейчас никого нет на связи."},
    {open:select,routes:(safeData("board")?.items??[]).flatMap(i=>i.public_route?[i.public_route]:[]),openTask:(room,id)=>ctx.task(room,id),openPerson:(id,node)=>select(PERSON+id,node),selected:s.selected,now,nameOf}),snapshot),true);
    const hall=floor.querySelector(".vo-hall");
    if(priorHeight && s.hallReady && sources==="fresh" && priorCount!==s.people.length && !media.matches && shown()) {
      const height=hall.offsetHeight;
      if(height!==priorHeight)hall.animate([{height:priorHeight+"px"},{height:height+"px"}],{duration:320,easing:"ease-out"});
    }
    s.hallReady=sources==="fresh";
    const states=Object.values(s.stations).map(at=>at.state);
    viewport.hold(states.includes("loading"),sources==="fresh"&&sourceState("board",now)==="fresh");
    lanes.draw();
    scope.update(sourceState("activity",now)==="fresh"?s.events:[],now);
    showLinks();
    air.keep();
    const doubtful=["board","inbox","agents","activity"].filter(k=>!["fresh","loading"].includes(sourceState(k,now))).map(k=>`${k==="activity"?"Передачи":SOURCE[k]}: ${STATUS[sourceState(k,now)]}`);
    const boardAt=s.data.board?.at??s.data.board?.readAt;
    reread.title=Number.isFinite(boardAt)?"Задачи на "+when(boardAt):"Задачи ещё не получены";
    status.textContent=doubtful.join(" · ");
    status.hidden=!doubtful.length;
    renderPanel(now);
    follow();
    // При отставании часов браузера события первого ответа ещё в будущем. Ждём пригодного снимка.
    const journalAt=utcMs(safeData("activity")?.generated_at);
    studio.update(s.events && (journalAt===null || journalAt<=now) ? snapshot : {...snapshot,events:null},now);
    animate(now,media.matches ? [] : snapshot.events);
  }

  const reads=officeReads(s,{content,draw,settle,talked});
  /** Пришли имена: подписи меняются сразу, без чтения и без паузы между обновлениями. */
  const renamed=()=>{if(shown())draw();};
  return {root,first:s.first,renamed};
}
