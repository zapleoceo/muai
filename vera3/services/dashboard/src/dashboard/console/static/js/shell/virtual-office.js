/** Рабочий стол: как работа идёт через Офис, от входа до выпуска, и кто её сейчас делает. Только чтение. */
import { h } from "../dom.js";
import { utcMs } from "../format.js";
import { patchChildren } from "../patch.js";
import { learnModels } from "../portraits.js";
import { cardKey, mapData, moveTracker, stationOf, talkTracker } from "./virtual-office-model.js";
import { cardsPanel } from "./virtual-office-cards.js";
import { LOAD, loadMark } from "./virtual-office-details.js";
import { officePeople, roleCalls } from "./virtual-office-people.js";
import { sayEvent } from "./virtual-office-words.js";
import { closedCards, FLOW } from "./virtual-office-flow.js";
import { flights } from "./virtual-office-flight.js";
import { workLinks } from "./virtual-office-links.js";
import { sceneView } from "./virtual-office-scene.js";
import { officeMotion } from "./virtual-office-motion.js";
import { officePanel } from "./virtual-office-panel.js";
import { officeReads } from "./virtual-office-reads.js";
import { officeState, PERSON, short, SOURCE, STATUS, UNKNOWN, when } from "./virtual-office-state.js";
import { officeStations } from "./virtual-office-stations.js";
import { arrangeStudio, workshop } from "./virtual-office-workshop.js";

const INTERVAL = 30_000;
const METRICS = ["total","wait","problems"], QUIET_AT_ZERO = new Set(["wait","problems"]);
const NEWS = 8;
const control = (label,key,fn) => h("button",{type:"button",class:"plain vo-control","data-vo-control":key,onclick:fn},label);

export function virtualOffice(ctx,visible) {
  const s=officeState();
  const {pending,sourceState,safeData,personOf,nameOf,peopleSources}=s;
  const root=h("section",{class:"vo-office","aria-label":"Виртуальный офис"});
  const content=h("div",{id:"vo-content",class:"vo-content"});
  const metrics=h("p",{class:"vo-metrics","aria-label":"Сводка"});
  const status=h("p",{class:"vo-times"});
  const feed=h("ol",{class:"vo-feed vo-bus-cards","aria-label":"Недавние передачи между агентами"});
  const feedInfo=h("p",{class:"vo-feed-info"});
  const bus=h("section",{class:"vo-bus","data-key":"bus","aria-label":"Шина передач"},h("b",{},"Передачи"),feedInfo,feed);
  const news=h("p",{class:"vo-news","aria-live":"polite"});
  const legend=h("p",{class:"vo-legend"},...LOAD.flatMap(([key,sign,word,why])=>[h("span",{title:why},loadMark(key,sign),word)," "]));
  const panel=cardsPanel({close:()=>select(null),openTask:(room,id)=>ctx.task(room,id),changed:()=>renderPanel(Date.now())});
  const media=matchMedia("(prefers-reduced-motion: reduce)");
  const floor=h("div",{class:"vo-scene",role:"group","aria-label":"Путь работы через Офис"});
  const air=flights(floor,()=>media.matches), moved=moveTracker(), talked=talkTracker(), links=workLinks(floor);
  const closed=closedCards(()=>renderPanel(Date.now()));
  const cells={};
  const shown=()=>root.isConnected&&!content.hidden&&visible();
  const {select,renderPanel,arrivals}=officePanel(s,{ctx,panel,closed,cells,floor,media});
  const studio=workshop(floor,{shown,news,media});
  const {animate,showLinks}=officeMotion(s,{floor,news,air,moved,talked,links});
  const {stationsAt}=officeStations(s);
  const {refresh,presenceChanged}=officeReads(s,{shown,draw,settle,talked});

  const collapse=control("Свернуть","collapse",()=>{
    content.hidden=!content.hidden;
    events.hidden=content.hidden;
    collapse.setAttribute("aria-expanded",String(!content.hidden));
    collapse.textContent=content.hidden?"Развернуть":"Свернуть";
    if (content.hidden) {settle();select(null);}
    else refresh(true);
  });
  collapse.setAttribute("aria-controls",content.id);
  collapse.setAttribute("aria-expanded","true");
  const events=control("События","events",()=>select("events",events));
  events.setAttribute("aria-controls",panel.root.id);
  events.setAttribute("aria-expanded","false");
  const reread=control("Обновить","refresh",()=>{arrivals.refresh(true);refresh(true);});
  for (const key of METRICS) {
    const strong=h("strong",{},"—"), el=h("button",{type:"button","data-vo-metric":key,"data-state":"unknown",
      "aria-controls":panel.root.id,"aria-expanded":"false",onclick:()=>select(key,el)},strong," ",FLOW[key].label);
    cells[key]={strong,el}; metrics.append(el);
  }
  content.append(h("div",{class:"vo-stage"},metrics,h("div",{class:"vo-map"},floor,links.layer,air.layer,studio.layer),news,legend,status),panel.root);
  root.append(h("header",{class:"vo-head"},h("h2",{},"Виртуальный офис"),h("div",{class:"vo-controls"},events,reread,collapse)),content);
  const motionChanged=()=>{if(media.matches||document.hidden)settle();};
  media.addEventListener("change",motionChanged);
  document.addEventListener("visibilitychange",motionChanged);

  /** Сцену не видно: накопленное за это время потом не проигрывается. */
  function settle() {s.hallReady=false;moved.reset();talked.reset();air.stop();studio.stop();floor.getAnimations().forEach(a=>a.cancel());}

  function draw() {
    const priorHall=floor.querySelector(".vo-hall"), priorCount=s.people.length, priorHeight=priorHall?.getBoundingClientRect().height;
    const now=Date.now(), overview=safeData("overview"), sources=peopleSources(now);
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
    s.stations=stationsAt(now);
    floor.style.setProperty("--vo-room-width",(24+180*Math.max(1,Math.min(3,Math.ceil(Math.sqrt(s.people.length)))))+"px");
    const snapshot=studio.snapshot(s,now);
    patchChildren(floor,arrangeStudio(sceneView({stations:s.stations,people:s.people,
      sessions:snapshot.sessions,inbox:safeData("inbox"),known:sources==="fresh",loading:sources==="loading",empty:sources==="loading"?null:sources!=="fresh"?"Сессии: "+STATUS[sources]+".":s.people.length?null:"Сейчас никого нет на связи."},
    {open:select,routes:(safeData("board")?.items??[]).flatMap(i=>i.public_route?[i.public_route]:[]),openTask:(room,id)=>ctx.task(room,id),openPerson:(id,node)=>select(PERSON+id,node),selected:s.selected,now,nameOf}),snapshot).concat(bus),true);
    const hall=floor.querySelector(".vo-hall");
    if(priorHeight && s.hallReady && sources==="fresh" && priorCount!==s.people.length && !media.matches && shown()) {
      const height=hall.getBoundingClientRect().height;
      if(height!==priorHeight)hall.animate([{height:priorHeight+"px"},{height:height+"px"}],{duration:320,easing:"ease-out"});
    }
    s.hallReady=sources==="fresh";
    showLinks();
    const rows=new Map((safeData("board")?.items??[]).map(i=>[cardKey(i.room,i.task_id),i]));
    const recent=s.transfers.filter(e=>{
      const r=e.public_route, row=rows.get(cardKey(e.room,e.task_id));
      return r && r.room===e.room && r.task_id===e.task_id && (!row||row.public_route);
    }).slice(0,NEWS);
    feedInfo.textContent=pending("activity")?"":!s.events?"Передачи: "+UNKNOWN+".":recent.length?"":"За неделю передач не было.";
    air.keep();
    patchChildren(feed,recent.map(e=>h("li",{"data-key":e.id},h("button",{type:"button",onclick:()=>ctx.task(e.room,e.task_id)},
      h("span",{},sayEvent(e,nameOf)),
      h("small",{},e.public_route.title || e.task_id),
      h("time",{dateTime:new Date(utcMs(e.at)).toISOString()},short.format(utcMs(e.at)))))),true);
    const doubtful=["board","inbox","agents"].filter(k=>!["fresh","loading"].includes(sourceState(k,now))).map(k=>`${SOURCE[k]}: ${STATUS[sourceState(k,now)]}`);
    const boardAt=s.data.board?.at??s.data.board?.readAt;
    reread.title=Number.isFinite(boardAt)?"Задачи на "+when(boardAt):"Задачи ещё не получены";
    status.textContent=doubtful.join(" · ");
    status.hidden=!doubtful.length;
    renderPanel(now);
    // При отставании часов браузера события первого ответа ещё в будущем. Ждём пригодного снимка.
    const journalAt=utcMs(safeData("activity")?.generated_at);
    studio.update(s.events && (journalAt===null || journalAt<=now) ? snapshot : {...snapshot,events:null},now);
    animate(now,media.matches ? [] : snapshot.events);
  }

  // Экран закрыт: таймер, отложенный повтор, запросы в пути, полёты, подписка на доску и слушатель движения снимаются.
  const timer=setInterval(()=>{
    if(!root.isConnected){
      arrivals.destroy();studio.destroy();document.removeEventListener("visibilitychange",motionChanged);
      clearInterval(timer);clearTimeout(s.retry);s.activeRequest?.abort();s.inboxRequest?.abort();air.stop();s.unsub?.();media.removeEventListener("change",motionChanged);
    }else if(shown())refresh();
    else settle();
  },INTERVAL);
  /** Пришли имена: подписи меняются сразу, без чтения и без паузы между обновлениями. */
  const renamed=()=>{if(shown())draw();};
  return {root,refresh,presenceChanged,arrivals,first:s.first,renamed};
}
