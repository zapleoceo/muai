/** Рабочий стол: минимальная схема Офиса — агенты, их задачи и подтверждённые передачи. Только чтение. */
import { api } from "../api.js";
import { AREAS, loadArea, saveArea } from "../area.js";
import { h } from "../dom.js";
import { icon, svg } from "../kit.js";
import { patchChildren } from "../patch.js";
import { hubData, overviewData, store } from "../store.js";
import { cardKey, utcMs } from "../views/agents-now-model.js";
import { agentCards, cardLoad, dataState, keysOf, linkedCards, mapData, permitsOfficeSource, routeTracker,
  zoneOf } from "./virtual-office-model.js";
import { cardsPanel } from "./virtual-office-cards.js";
import { closedCards, FLOW, flowCards, inboxEntries, inboxList } from "./virtual-office-flow.js";

const WAIT = 12_000, INTERVAL = 30_000, BACKOFF = 5_500, LINK_WINDOW = 60 * 60_000;
const fmt = new Intl.DateTimeFormat("ru-RU",{dateStyle:"short",timeStyle:"medium"});
const short = new Intl.DateTimeFormat("ru-RU",{day:"2-digit",month:"2-digit",hour:"2-digit",minute:"2-digit"});
const when = value => Number.isFinite(value) ? fmt.format(value) : "время неизвестно";
const LOAD = [["work","в работе"],["waiting","ждут"],["stuck","проблемы"]];
const STATUS = {fresh:"обновлено", stale:"данные устарели", unknown:"нет данных"};
// Порядок потока: от входящего до закрытия. Каждое число открывает свой список.
const METRICS = Object.entries(FLOW).map(([key,{label}])=>[key,label]);
const QUIET_AT_ZERO = new Set(["inbox","new","wait","problems"]);
// Агенты стоят по кругу: линии передач — прямые хорды и не проходят через других агентов.
const ZONES = {
  owner:{name:"Владелец",icon:"help",open:["office","tasks",{group:"me"}],x:50,y:10},
  dispatch:{name:"Диспетчер",icon:"jobs",open:["office","inbox"],x:74.7,y:16.9},
  pm:{name:"Координация",icon:"team",open:["office","agents-now"],x:89.9,y:31},
  dev:{name:"Разработчики",icon:"exec",open:["office","tasks"],x:89.9,y:59},
  otk:{name:"ОТК",icon:"check",open:["team","agents-live",{agent:"otk",routeKey:"agents-live"}],x:74.7,y:79},
  finance:{name:"Финансист",icon:"wallet",open:["finance","finance"],x:50,y:82},
  vera:{name:"Вера",icon:"vera",open:["vera","sources"],x:25.3,y:79},
  watch:{name:"Сторож",icon:"clock",open:["office","agents-now"],x:10.1,y:59},
  duet:{name:"Duet",icon:"links",open:["team","agents-live"],x:10.1,y:31},
  dot:{name:"DOT",icon:"zones",open:["team","agents-live"],x:25.3,y:16.9},
};
const DEPARTMENTS = ["dispatch","pm","finance","otk","dev","vera"];
const count = value => Number.isInteger(value) && value >= 0 ? value : null;
const PRINCIPAL = {dot:["dot"],duet:["claude-duet","duet"]};
const SOURCE = {board:"Задачи", inbox:"Входящие", agents:"Пульс", finance:"Очередь личного финансиста", hub:"Сводка Хаба"};
const CANONICAL_ACTOR_TEXT = id => ZONES[id]?.name;
const number = n => n == null ? "—" : String(n);
const segment = (a,b) => `M${ZONES[a].x} ${ZONES[a].y} L${ZONES[b].x} ${ZONES[b].y}`;
const control = (label,key,fn) => h("button",{type:"button",class:"vo-control","data-vo-control":key,onclick:fn},label);

function withDeadline(promise) {
  let timer;
  return Promise.race([promise,new Promise((_,reject)=> {
    timer=setTimeout(()=>reject(new Error("Нет ответа")),WAIT);
  })]).finally(()=>clearTimeout(timer));
}

function drawing() {
  const links=svg("g",{class:"vo-links"});
  const path=svg("path",{class:"vo-eventline",d:"M0 0"});
  const motion=svg("animateMotion",{dur:"1.8s",begin:"indefinite",fill:"freeze",path:"M0 0"});
  const point=svg("circle",{class:"vo-dot",r:1.05},motion);
  const routes=svg("svg",{class:"vo-route",viewBox:"0 0 100 100",preserveAspectRatio:"none",
    "data-active":"false","data-mode":"none","aria-hidden":"true"},links,path,point);
  return {routes,links,path,motion};
}

/** Кольцо вокруг иконки и числа под именем — доли реальных карточек; ниже главная карточка. */
function drawLoad({node,tasks,doing},cards) {
  const load=cardLoad(cards), share=n=>100*n/(cards.length||1)+"%";
  node.toggleAttribute("data-loaded",cards.length>0);
  node.style.setProperty("--work",share(load.work));
  node.style.setProperty("--calm",share(load.work+load.waiting));
  tasks.replaceChildren(...LOAD.filter(([key])=>load[key]).map(([key,word])=>
    h("span",{title:word+": "+load[key]},h("i",{"data-s":key}),h("b",{},load[key]))));
  const main=cards.find(card=>card.stage==="work")??cards[0];
  doing.textContent=doing.title=main?.title||"";
}

export function virtualOffice(ctx,visible) {
  const root=h("section",{class:"vo-office","aria-label":"Виртуальный офис"});
  const content=h("div",{id:"vo-content",class:"vo-content"});
  const metrics=h("p",{class:"vo-metrics","aria-label":"Сводка по текущей области"});
  const filtered=h("button",{type:"button",class:"vo-control vo-scope",hidden:true,onclick:()=>saveArea("all")});
  const status=h("p",{class:"vo-times"});
  const feed=h("ol",{class:"vo-feed","aria-label":"Недавние передачи между агентами"});
  const feedInfo=h("p",{class:"vo-feed-info"});
  const routeInfo=h("p",{class:"vo-route-info","aria-live":"polite"});
  const legend=h("p",{class:"vo-legend"},h("i",{"data-s":"work"}),"в работе ",h("i",{"data-s":"waiting"}),"ждёт ",
    h("i",{"data-s":"stuck"}),"проблема",h("span",{class:"vo-legend-lines"}," · линии: передачи за час"));
  const panel=cardsPanel({area:()=>area,close:()=>select(null),openTask:(room,id)=>ctx.task(room,id),changed:()=>renderPanel(Date.now())});
  const dialog=h("dialog",{class:"vo-passport","aria-label":"Паспорт роли"});
  const route=drawing(), tracker=routeTracker(), media=matchMedia("(prefers-reduced-motion: reduce)");
  const cells={}, nodes={};
  const closed=closedCards(()=>renderPanel(Date.now()));
  let selected=null, returnTo=null, known=new Set();
  const facts={}, held={};
  let focussed, area=loadArea(), data={}, state, requestRun=0, busy=false, last=-Infinity, activeRequest=null,
    unsub=null, retry=null, routeTimer;

  function destination(key) {
    // Only the task board currently supports a bounded drill-down both on mount and aim.
    // Inbox auxiliary screens and the global operations map cannot be constrained the same way.
    const [app,section,options]=ZONES[key].open;
    if (key==="dev" || key==="pm") {
      if (!agentCards(state?.scoped,key,Date.now()).length || sourceState("board")!=="fresh") return null;
      return ["office","tasks",{group:"work",area,department:key}];
    }
    if (section==="tasks") return [app,section,{...options,area}];
    if (area==="all") return ZONES[key].open;
    if (key==="watch") return ["office","tasks",{group:"stuck",area}];
    if (key==="finance" && area==="personal") return ZONES[key].open;
    return null;
  }
  function jump(key) {
    const dest=destination(key);
    if (dest) ctx.open(...dest);
  }

  for (const [id,zone] of Object.entries(ZONES)) {
    const dept=DEPARTMENTS.includes(id);
    const avatar=h("button",{type:"button",class:"vo-agent","data-vo-zone":id,"aria-label":`Паспорт: ${zone.name}`,
      onclick:()=>passport(id,avatar)},icon(zone.icon,16));
    const name=h("button",{type:"button",class:"vo-open","data-vo-open":id==="dispatch"?"inbox":id==="dev"?"tasks":id,
      "data-vo-dept-open":id,"aria-controls":panel.root.id,"aria-expanded":"false",onclick:()=>select(id,name)},zone.name);
    const value=["dot","duet"].includes(id)?null:h("strong",{},"—");
    const tasks=h("span",{class:"vo-tasks"});
    const doing=h("span",{class:"vo-doing"});
    const node=h("div",{class:"vo-node","data-vo-room":id,"data-vo-department":dept?id:null,"data-state":"unknown"},
      avatar,h("span",{class:"vo-label"},name,value),tasks,doing);
    node.style.setProperty("--x",zone.x+"%");
    node.style.setProperty("--y",zone.y+"%");
    nodes[id]={node,avatar,name,value,tasks,doing};
  }
  const plan=h("div",{class:"vo-plan",role:"group","aria-label":"Агенты Офиса"},route.routes,
    ...Object.values(nodes).map(n=>n.node));
  const collapse=control("Свернуть","collapse",()=>{
    content.hidden=!content.hidden;
    collapse.setAttribute("aria-expanded",String(!content.hidden));
    collapse.textContent=content.hidden?"Развернуть":"Свернуть";
    if (content.hidden) {tracker.reset();clearRoute(true);select(null);}
    else refresh(true);
  });
  collapse.setAttribute("aria-controls",content.id);
  collapse.setAttribute("aria-expanded","true");
  const reread=control("Обновить","refresh",()=>refresh(true));
  for (const [key,label] of METRICS) {
    const strong=h("strong",{},"—"), el=h("button",{type:"button","data-vo-metric":key,"data-state":"unknown",
      "aria-controls":panel.root.id,"aria-expanded":"false",onclick:()=>select(key,el)},strong," ",label);
    cells[key]={strong,el}; metrics.append(el);
  }
  content.append(metrics,h("div",{class:"vo-body"},h("div",{class:"vo-floor"},plan,legend),
    h("aside",{class:"vo-side"},h("h3",{},"Передачи"),feedInfo,feed,routeInfo)),panel.root,status);
  root.append(h("header",{class:"vo-head"},h("div",{},h("h2",{},"Виртуальный офис"),filtered),
    h("div",{class:"vo-controls"},reread,collapse)),content,dialog);
  dialog.addEventListener("close",()=>focussed?.focus());
  const reduced=()=>media.matches;
  const motionChanged=()=>{if(reduced())clearRoute();};
  media.addEventListener("change",motionChanged);

  function clearRoute(reset=false) {
    for (const {node} of Object.values(nodes)) delete node.dataset.pulse;
    delete root.dataset.voEvent;
    if(reset)routeInfo.textContent="";
    clearTimeout(routeTimer);
    route.routes.dataset.active="false";
    route.routes.dataset.mode="none";
    route.motion.endElement?.();
  }
  function animate(path,mode) {
    clearRoute();
    route.routes.dataset.active="true"; route.routes.dataset.mode=mode; root.dataset.voEvent=mode;
    route.path.setAttribute("d",path); route.motion.setAttribute("path",path);
    if (!reduced())route.motion.beginElement?.();
    routeTimer=setTimeout(clearRoute,2100);
  }

  /** Этап без передачи (взял, заблокировал, закончил) подсвечивает только самого агента. */
  function pulse(id) {
    clearRoute();
    nodes[id].node.dataset.pulse="";
    routeTimer=setTimeout(clearRoute,2100);
  }

  const safeData=key=>permitsOfficeSource(key,area)?data[key]?.data:undefined;
  const sourceState=(key,now=Date.now())=>permitsOfficeSource(key,area)?dataState(data[key],now):"unknown";
  const shown=()=>root.isConnected&&!content.hidden&&visible();

  function cardMetric(n,label) { return n == null ? "Нет данных о задачах" : `${label}: ${n}`; }
  function note(id,now) {
    const m=state?.metrics ?? {};
    if (id==="dispatch") {
      if (area==="work")return cardMetric(m.inbox,"Входящих без решения");
      const d=safeData("agents")?.dispatcher;
      return !d?.available ? "Пульс неизвестен" : d.alive === true ? "Связь подтверждена"
        : d.alive === false ? "Нет свежего пульса" : "Нет отметки пульса";
    }
    if (id==="pm")return cardMetric(m.new,"Без исполнителя");
    if (id==="dev")return "Карточки и выпуск";
    if (id==="owner")return cardMetric(m.owner,"Карточек с вопросом");
    if (id==="watch")return cardMetric(m.problems,"Проблемных · по области");
    if (id==="vera")return "Источники и контекст";
    if (id==="otk"||id==="finance") {
      if (area==="work")return "Нет статуса по рабочей области";
      const service=safeData("agents")?.managed?.find(s=>s.id===id);
      return service?.enabled===false?"Выключено":service?.queue_name?"Разрез в штатном окне":"Статус не подтверждён";
    }
    const regs=safeData("overview")?.registrations;
    if (!Array.isArray(regs))return "Реестр недоступен для области";
    const own=regs.filter(r=>PRINCIPAL[id].includes(r.principal));
    const live=own.filter(r=>r.alive===true && (utcMs(r.presence_until)??0)>now).length;
    return own.length ? live?`На связи: ${live}`:"Нет свежего сигнала" : "Нет регистрации";
  }

  function clearPassport() {
    if(dialog.open)dialog.close();
    dialog.replaceChildren();
  }

  function passport(id,button) {
    if (area==="work" && PRINCIPAL[id]) return;
    const now=Date.now(), label=ZONES[id].name;
    const regs=PRINCIPAL[id] && safeData("overview")?.registrations?.filter(r=>PRINCIPAL[id].includes(r.principal)) || [];
    const facts=id==="dispatch" && safeData("agents")?.dispatcher;
    const links=sourceState("board")==="fresh" && sourceState("overview")==="fresh" && sourceState("agents")==="fresh" ?
      linkedCards(state?.scoped,safeData("agents"),safeData("overview"),now) : new Map();
    focussed=button;
    dialog.replaceChildren(h("header",{},h("h3",{},label),
      h("button",{type:"button",class:"vo-control",autofocus:true,onclick:()=>dialog.close()},"Закрыть")),
    h("p",{},note(id,now)),
    facts ? h("div",{},
      h("p",{},"Источник: ",STATUS[sourceState("agents")]),
      h("p",{},"Где запущен: ",facts.host||"не подтверждено"),
      h("p",{},"Последняя отметка: ",when(utcMs(facts.pulse_at))),
      h("p",{},"Модель ответа: ",facts.model_served||"не подтверждена")) : null,
    regs.length ? h("p",{},"Реестр: ",STATUS[sourceState("overview")]) : null,
    ...regs.slice(0,8).map(r=>h("section",{class:"vo-person-passport"},
      h("b",{},r.label),h("p",{},"Где запущен: ",[r.machine,r.runtime].filter(Boolean).join(" · ")||"не подтверждено"),
      h("p",{},"Последняя отметка: ",when(utcMs(r.last_seen_at))),
      h("p",{},"Настроенная модель: ",r.configured_model||"не сообщена"),
      h("p",{},"Доступ к проектам: ",r.verified_projects?.join(", ")||"не подтверждён"),
      ...(links.get(r.reference)||[]).map(i=>h("button",{type:"button",class:"vo-open",
        onclick:()=>{dialog.close();ctx.task(i.room,i.task_id);}},i.title||i.task_id," ↗")))),
    destination(id) ? h("button",{type:"button",class:"vo-open",onclick:()=>{dialog.close();jump(id);}},"Открыть штатное окно ↗")
      : h("p",{},"Для этой области отдельное штатное окно не подтверждено."));
    dialog.showModal();
  }

  /** Линии только по журналу: известны оба участника, карточка в текущей области, событие не старше часа. */
  function drawLinks(items,stale,now) {
    const pairs=new Map();
    for (const e of items) {
      const from=zoneOf(e.source), to=zoneOf(e.target), at=utcMs(e.at);
      if (!from || !to || from===to || at===null || now-at>LINK_WINDOW || at>now) continue;
      const key=from+">"+to;
      pairs.set(key,(pairs.get(key)??0)+1);
    }
    route.links.dataset.state=stale?"stale":"fresh";
    route.links.replaceChildren(...[...pairs].map(([key,n])=>{
      const [from,to]=key.split(">");
      return svg("path",{class:"vo-link",d:segment(from,to),"data-from":from,"data-to":to,
        "stroke-width":String(Math.min(1+n*.5,3))});
    }));
    const talking=new Set([...pairs.keys()].flatMap(k=>k.split(">")));
    for (const [id,{node}] of Object.entries(nodes)) node.toggleAttribute("data-talking",talking.has(id));
  }

  function draw() {
    const now=Date.now();
    state=mapData(safeData("board"),safeData("inbox"),area);
    root.dataset.voScope=area;
    for (const [id,{name}] of Object.entries(nodes)) {
      name.setAttribute("aria-expanded",String(selected===id));
    }
    for (const id of Object.keys(PRINCIPAL)) nodes[id].avatar.disabled=area==="work";
    // Закрытая карточка уходит с доски раньше, чем приходит её последнее событие.
    for (const key of keysOf(state.scoped)) known.add(key);
    const scope=known;
    filtered.hidden=area==="all";
    filtered.textContent="Только «"+AREAS.find(([id])=>id===area)[1]+"» · показать всё";
    for (const [id,{el,strong}] of Object.entries(cells)) {
      const from=id==="inbox"?"inbox":"board";
      el.dataset.state=state.metrics[id]===null?"unknown":sourceState(from,now);
      el.toggleAttribute("data-quiet",QUIET_AT_ZERO.has(id)&&el.dataset.state==="fresh"&&state.metrics[id]===0);
      el.title=STATUS[el.dataset.state]; strong.textContent=number(state.metrics[id]);
    }
    drawAgents(now);
    for (const [id,{avatar}] of Object.entries(nodes)) {
      const from=PRINCIPAL[id]?"overview":["dispatch","finance","otk"].includes(id)?"agents":["vera","dev"].includes(id)?null:"board";
      avatar.title=note(id,now)+(from&&sourceState(from,now)==="stale"?" · устарело":"");
    }
    const readable=area!=="work" && sourceState("activity",now)!=="unknown" && sourceState("board",now)!=="unknown";
    const stale=["activity","board"].some(k=>sourceState(k,now)==="stale");
    const inScope=readable?(safeData("activity")?.items??[]).filter(e=>e.id && e.at && utcMs(e.at)!==null &&
      scope.has(cardKey(e.room,e.task_id))):[];
    drawLinks(inScope,stale,now);
    const recent=inScope.slice(0,4);
    feedInfo.textContent=area==="work"?"Журнал передач относится к личной области.":!readable?"Журнал недоступен для области."
      : stale?"Последние известные передачи (устарели)." : recent.length?"":"Передач в этой области нет.";
    patchChildren(feed,recent.map(e=>{
      const from=CANONICAL_ACTOR_TEXT(zoneOf(e.source)),to=CANONICAL_ACTOR_TEXT(zoneOf(e.target));
      return h("li",{"data-key":e.id},h("button",{type:"button",onclick:()=>ctx.task(e.room,e.task_id)},
        h("span",{},from&&to?from+" → "+to:e.label||"Событие"),
        h("time",{dateTime:new Date(utcMs(e.at)).toISOString()},short.format(utcMs(e.at)))));
    }));
    const doubtful=["board","inbox","agents"].filter(k=>permitsOfficeSource(k,area) && sourceState(k,now)!=="fresh")
      .map(k=>`${SOURCE[k]}: ${STATUS[sourceState(k,now)]}`);
    const boardAt=data.board?.at??data.board?.readAt;
    reread.title=Number.isFinite(boardAt)?"Задачи на "+when(boardAt):"Задачи ещё не получены";
    status.textContent=doubtful.join(" · ");
    status.hidden=!doubtful.length;
    return scope;
  }

  /** Факт о роли помимо карточек. Неизвестное остаётся неизвестным, общей сводкой не подменяется. */
  function factOf(id) {
    const m=state.metrics, finance=safeData("finance"), hub=safeData("hub");
    if (id==="dispatch" && m.inbox!==null) return {metric:m.inbox,from:"inbox",
      text:"Входящих ждут решения: "+m.inbox+(m.questions===null?"":" · вопросов: "+m.questions)};
    if (id==="finance" && finance?.available===true && count(finance.queue)!==null)
      return {metric:finance.queue,from:"finance",text:"В очереди личного финансиста: "+finance.queue};
    if (id==="vera" && count(hub?.connected)!==null && count(hub?.ok)!==null)
      return {metric:hub.ok,from:"hub",text:"Подключений работает: "+hub.ok+" из "+hub.connected};
    return null;
  }

  function drawAgents(now) {
    for (const [id,n] of Object.entries(nodes)) {
      const cards=held[id]=PRINCIPAL[id]&&area==="work"?[]:agentCards(state.scoped,id,now);
      const fact=facts[id]=factOf(id);
      const metric=fact?fact.metric:["owner","watch"].includes(id)?state.scoped&&cards.length:cards.length||null;
      n.node.dataset.state=metric===null?"unknown":sourceState(fact?.from??"board",now);
      if (n.value) n.value.textContent=number(metric);
      drawLoad(n,cards);
    }
    renderPanel(now);
  }

  function select(id,trigger=null) {
    if (selected===id && trigger) id=null;
    selected=id;
    if(trigger)returnTo=trigger;
    for (const [key,{name}] of Object.entries(nodes)) name.setAttribute("aria-expanded",String(key===id));
    for (const [key,{el}] of Object.entries(cells)) el.setAttribute("aria-expanded",String(key===id));
    closed.reset();
    if(!id){panel.hide();returnTo?.focus();return;}
    panel.hide();
    if(id==="closed")closed.load(area);
    renderPanel(Date.now());
    panel.focus();
    panel.root.scrollIntoView({block:"nearest",behavior:reduced()?"instant":"smooth"});
  }

  function renderPanel(now) {
    if(!selected)return;
    if(FLOW[selected]){renderFlow(selected,now);return;}
    const id=selected, fact=facts[id], from=fact?.from??"board", record=safeData(from)?data[from]:null;
    panel.show(id,{
      title:ZONES[id].name, fact:fact?.text, cards:held[id]??[],
      empty:!state?.scoped?"Доска задач сейчас недоступна.":id==="owner"?"Вопросов к владельцу нет.":id==="watch"?"Проблемных карточек нет."
        :"Карточек в работе сейчас нет.",
      source:SOURCE[from]+" · "+(record?when(record.at??record.readAt):"время неизвестно")+" · "+STATUS[sourceState(from,now)],
      window:!!destination(id), jump:()=>jump(id),
    });
  }

  function renderFlow(id,now) {
    const {title,group}=FLOW[id], from=id==="inbox"?"inbox":"board", record=data[from];
    const list=id==="closed"?closed.view(area):id==="inbox"?inboxList(safeData("inbox")):{cards:flowCards(state?.scoped,id),
      empty:state?.scoped?"Таких карточек сейчас нет.":"Доска задач сейчас недоступна."};
    const source=SOURCE[from]+" · "+(record?when(record.at??record.readAt):"время неизвестно")+" · "+STATUS[sourceState(from,now)];
    panel.show(id,{source,...list,title,search:true,...(from==="inbox"
      ?{window:!!destination("dispatch"),jump:()=>jump("dispatch")}
      :{window:true,jump:()=>ctx.open("office","tasks",{area,...(group&&{group})})})});
  }

  function board(current) {
    if (current.error) {
      if ([401,403].includes(current.error.status)) {
        delete data.board;
        clearPassport();
        tracker.reset();
        clearRoute(true);
      }
      else if(data.board)data.board.failed=true;
    } else if (current.ready) {
      data.board={data:{generated_at:current.meta?.generatedAt,done_day:current.meta?.doneDay,items:[...current.items.values()]},
        at:utcMs(current.meta?.generatedAt),readAt:Date.now()};
    }
    if (shown())draw();
  }

  function later() {
    if (retry!==null) return;
    retry=setTimeout(()=>{retry=null;refresh();},BACKOFF);
  }
  async function refresh(force=false) {
    const wanted=loadArea();
    if (wanted!==area) {
      area=wanted; requestRun++; busy=false; activeRequest?.abort(); data={}; known=new Set(); tracker.reset(); clearRoute(true); select(null);
      clearPassport();
      board(store.get("tasks")); draw(); force=true;
    }
    if (!shown()) return;
    if(!unsub)unsub=store.subscribe("tasks",board);
    if(!force && (busy || performance.now()-last<BACKOFF)){later();return;}
    const id=++requestRun;
    last=performance.now();busy=true; draw();
    activeRequest?.abort();
    const controller=new AbortController();
    activeRequest=controller;
    const signal=AbortSignal.any([controller.signal, AbortSignal.timeout(WAIT)]);
    const reads=[
      ["inbox",()=>api.inbox({decision:"undecided",cards:"0",...(area!=="all"&&{area})},{signal})
        .then(d=>({undecided:d.counts?.undecided,entries:inboxEntries(d.items),
          questions:Array.isArray(d.clarifications)?d.clarifications.length:null}))],
      ["agents",()=>api.agents(signal)],
      ["overview",overviewData],["activity",()=>api.agentActivity(signal)],
      ["finance",()=>api.financier(signal).then(r=>({available:r?.available,queue:r?.queue}))],
      ["hub",()=>hubData().then(r=>({connected:r?.connected,ok:r?.ok}))],
    ].filter(([key])=>permitsOfficeSource(key,wanted) &&
      (!["finance","hub"].includes(key) || force || Date.now()-(data[key]?.readAt??0)>90_000));
    let journalRead=false;
    const current=()=>id===requestRun && wanted===loadArea();
    // A current zero is not contingent on the other departments answering.
    // Routes only depend on the fresh board and the authorized event journal.
    function publish() {
      if(!current()||!shown())return;
      const scope=draw(), now=Date.now();
      if(!journalRead || !["activity","board"].every(k=>sourceState(k,now)==="fresh"))return;
      journalRead=false;
      const recent=tracker.next(safeData("activity")?.items,scope,now);
      if(!recent)return;
      routeInfo.textContent=`${when(recent.ms)} · ${ZONES[recent.from].name} `+(recent.to?`→ ${ZONES[recent.to].name}`:`· ${recent.label}`);
      if(recent.to)animate(segment(recent.from,recent.to),"confirmed");
      else pulse(recent.from);
    }
    try {
      const cachedBoard=store.get("tasks");
      const checkedAt=data.board?.at??data.board?.readAt??0;
      // A quiet event stream is not proof that the task board was refreshed. Reuse the store,
      // with a bounded revalidation when idle; an explicit refresh checks the board as well.
      const verifyBoard=cachedBoard.ready && (force || Date.now()-checkedAt>90_000)
        ? store.refresh("tasks") : store.current("tasks");
      const boardRead=withDeadline(verifyBoard).catch(()=>{
        if (current() && data.board) data.board.failed=true;
      }).then(publish);
      await Promise.all([boardRead,...reads.map(async ([key,read])=>{
        try {
          const value=await withDeadline(read());
          if(!current()||!permitsOfficeSource(key,area))return;
          data[key]={data:value,at:utcMs(value?.generated_at),readAt:Date.now()};
          if(key==="activity")journalRead=true;
        }catch(error){
          if(!current())return;
          if([401,403].includes(error?.status)){
            delete data[key];
            clearPassport();
            if(key==="activity")clearRoute(true);
          }
          else if(data[key])data[key].failed=true;
          if(key==="activity")tracker.reset();
        }
        publish();
      })]);
      if(current()&&journalRead)tracker.reset();
    }finally{
      if(current()){busy=false;activeRequest=null;}
    }
  }

  const timer=setInterval(()=>{
    if(!root.isConnected){
      clearInterval(timer);clearTimeout(retry);activeRequest?.abort();clearRoute();unsub?.();media.removeEventListener("change",motionChanged);
    }else if(shown())refresh();
    else tracker.reset();
  },INTERVAL);
  return {root,refresh,areaChanged:()=>refresh(true)};
}
