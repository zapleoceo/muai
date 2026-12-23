/** Рабочий стол: минимальная схема Офиса — агенты, их задачи и подтверждённые передачи. Только чтение. */
import { api } from "../api.js";
import { AREAS, loadArea, saveArea } from "../area.js";
import { h } from "../dom.js";
import { icon, svg } from "../kit.js";
import { patchChildren } from "../patch.js";
import { hubData, overviewData, store } from "../store.js";
import { cardKey, utcMs } from "../views/agents-now-model.js";
import { cardsHeldBy, dataState, departmentLoad, keysOf, linkedCards, mapData, ownerQuestions,
  permitsOfficeSource, routeTracker, zoneOf } from "./virtual-office-model.js";

const WAIT = 12_000, INTERVAL = 30_000, BACKOFF = 5_500, LINK_WINDOW = 60 * 60_000, DOTS = 6;
const fmt = new Intl.DateTimeFormat("ru-RU",{dateStyle:"short",timeStyle:"medium"});
const short = new Intl.DateTimeFormat("ru-RU",{day:"2-digit",month:"2-digit",hour:"2-digit",minute:"2-digit"});
const when = value => Number.isFinite(value) ? fmt.format(value) : "время неизвестно";
const STATUS = {fresh:"обновлено", stale:"данные устарели", unknown:"нет данных"};
const METRICS = [["total","открыто"],["work","в работе"],["wait","ждут"],["problems","проблемы"],["inbox","входящих"]];
const QUIET_AT_ZERO = new Set(["wait","problems","inbox"]);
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
  duet:{name:"Duet",icon:"links",open:["team","people"],x:10.1,y:31},
  dot:{name:"DOT",icon:"zones",open:["team","people"],x:25.3,y:16.9},
};
const DEPARTMENTS = ["dispatch","pm","finance","otk","dev","vera"];
const DEPT_TITLES = {dispatch:"Входящие",pm:"Координация",finance:"Финансы",otk:"ОТК",dev:"Разработка",vera:"Вера"};
const count = value => Number.isInteger(value) && value >= 0 ? value : null;
const PRINCIPAL = {dot:["dot"],duet:["claude-duet","duet"]};
const SOURCE = {board:"Задачи", inbox:"Входящие", agents:"Пульс", finance:"Очередь личного финансиста", hub:"Сводка Хаба"};
const DEPT_STAGE={work:"В работе",waiting:"Ожидает",stuck:"Проблема",me:"Ждёт владельца",new:"Без исполнителя"};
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

/** Точки — реальные карточки агента; цвет — стадия. Больше шести — «+N». Под точками — главная карточка. */
function drawTasks({tasks,doing},list) {
  const shown=list.slice(0,DOTS).map(card=>h("i",{"data-s":card.state||"other",title:card.title||card.id}));
  if (list.length>DOTS) shown.push(h("small",{},"+"+(list.length-DOTS)));
  tasks.replaceChildren(...shown);
  const main=list.find(card=>card.state==="work")??list[0];
  doing.textContent=doing.title=main?.title||"";
}

export function virtualOffice(ctx,visible) {
  const root=h("section",{class:"vo-office","aria-label":"Виртуальный офис"});
  const content=h("div",{id:"vo-content",class:"vo-content"});
  const metrics=h("p",{class:"vo-metrics","aria-label":"Сводка по текущей области"});
  const scopeLabel=h("span",{class:"vo-scope"});
  const areaSelect=h("select",{class:"vo-control","aria-label":"Область карты",onchange:()=>saveArea(areaSelect.value)},
    ...AREAS.map(([id,label])=>h("option",{value:id},label)));
  const status=h("p",{class:"vo-times"});
  const feed=h("ol",{class:"vo-feed","aria-label":"Недавние передачи между агентами"});
  const feedInfo=h("p",{class:"vo-feed-info"});
  const routeInfo=h("p",{class:"vo-route-info","aria-live":"polite"});
  const legend=h("p",{class:"vo-legend"},h("i",{"data-s":"work"}),"в работе ",h("i",{"data-s":"waiting"}),"ждёт ",
    h("i",{"data-s":"stuck"}),"проблема",h("span",{class:"vo-legend-lines"}," · линии: передачи за час"));
  const deptTitle=h("h4",{tabIndex:-1,id:"vo-dept-title"});
  const deptBody=h("div",{class:"vo-dept-body"});
  const departmentDetail=h("section",{class:"vo-dept-detail",id:"vo-dept-detail","data-vo-department-detail":"",
    "aria-labelledby":deptTitle.id,hidden:true},
  h("header",{},deptTitle,control("Закрыть","department-close",()=>selectDepartment(null))),deptBody);
  const dialog=h("dialog",{class:"vo-passport","aria-label":"Паспорт роли"});
  const route=drawing(), tracker=routeTracker(), media=matchMedia("(prefers-reduced-motion: reduce)");
  const cells={}, nodes={};
  let deptSelected=null, deptReturn=null, deptValues=new Map();
  let focussed, area=loadArea(), data={}, state, requestRun=0, busy=false, last=-Infinity, activeRequest=null,
    unsub=null, retry=null, routeTimer;

  function destination(key) {
    // Only the task board currently supports a bounded drill-down both on mount and aim.
    // Inbox auxiliary screens and the global operations map cannot be constrained the same way.
    const [app,section,options]=ZONES[key].open;
    if (key==="dev" || key==="pm") {
      if (!deptValues.get(key)?.group?.cards.some(card=>card.until>Date.now()) || sourceState("board")!=="fresh") return null;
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
      "data-vo-dept-open":dept?id:null,"aria-controls":dept?departmentDetail.id:null,"aria-expanded":dept?"false":null,
      onclick:()=>dept?selectDepartment(id,name):jump(id)},zone.name);
    const value=["dot","duet"].includes(id)?null:h("strong",{},"—");
    const tasks=h("span",{class:"vo-tasks","aria-hidden":"true"});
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
    if (content.hidden) {tracker.reset();clearRoute(true);selectDepartment(null);}
    else refresh(true);
  });
  collapse.setAttribute("aria-controls",content.id);
  collapse.setAttribute("aria-expanded","true");
  const reread=control("Обновить","refresh",()=>refresh(true));
  for (const [key,label] of METRICS) {
    const strong=h("strong",{},"—"), el=h("span",{"data-vo-metric":key,"data-state":"unknown"},strong," ",label);
    cells[key]={strong,el}; metrics.append(el);
  }
  content.append(metrics,h("div",{class:"vo-body"},h("div",{class:"vo-floor"},plan,legend),
    h("aside",{class:"vo-side"},h("h3",{},"Передачи"),feedInfo,feed,routeInfo)),departmentDetail,status);
  root.append(h("header",{class:"vo-head"},h("div",{},h("h2",{},"Виртуальный офис"),scopeLabel),
    h("div",{class:"vo-controls"},areaSelect,reread,collapse)),content,dialog);
  dialog.addEventListener("close",()=>focussed?.focus());
  const reduced=()=>media.matches;
  const motionChanged=()=>{if(reduced())clearRoute();};
  media.addEventListener("change",motionChanged);

  function clearRoute(reset=false) {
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
    if(areaSelect.value!==area)areaSelect.value=area;
    for (const [id,{name}] of Object.entries(nodes)) {
      name.disabled=!DEPARTMENTS.includes(id)&&!destination(id);
      if (DEPARTMENTS.includes(id)) name.setAttribute("aria-expanded",String(deptSelected===id));
    }
    for (const id of Object.keys(PRINCIPAL)) nodes[id].avatar.disabled=area==="work";
    const scope=keysOf(state.scoped);
    scopeLabel.textContent="Область: "+({all:"Все",work:"Работа",personal:"Личное"}[area]||"Все");
    for (const [id,{el,strong}] of Object.entries(cells)) {
      const from=id==="inbox"?"inbox":"board";
      el.dataset.state=state.metrics[id]===null?"unknown":sourceState(from,now);
      el.toggleAttribute("data-quiet",QUIET_AT_ZERO.has(id)&&el.dataset.state==="fresh"&&state.metrics[id]===0);
      el.title=STATUS[el.dataset.state]; strong.textContent=number(state.metrics[id]);
    }
    drawDepartments(now);
    drawPeople(now);
    for (const [id,{avatar}] of Object.entries(nodes)) {
      const from=PRINCIPAL[id]?"overview":["dispatch","finance","otk"].includes(id)?"agents":["vera","dev"].includes(id)?null:"board";
      avatar.title=note(id,now)+(from&&sourceState(from,now)==="stale"?" · устарело":"");
    }
    const known=area!=="work" && sourceState("activity",now)!=="unknown" && sourceState("board",now)!=="unknown";
    const stale=["activity","board"].some(k=>sourceState(k,now)==="stale");
    const inScope=known?(safeData("activity")?.items??[]).filter(e=>e.id && e.at && utcMs(e.at)!==null &&
      scope.has(cardKey(e.room,e.task_id))):[];
    drawLinks(inScope,stale,now);
    const recent=inScope.slice(0,4);
    feedInfo.textContent=area==="work"?"Журнал передач относится к личной области.":!known?"Журнал недоступен для области."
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

  /** Не отделы: у Владельца точки — карточки с вопросом к нему, у DOT и Duet — их аренды, у Сторожа только число проблем. */
  function drawPeople(now) {
    const m=state.metrics, board=sourceState("board",now);
    for (const [id,metric,list] of [["owner",m.owner,ownerQuestions(state.scoped)],["watch",m.problems,[]]]) {
      const n=nodes[id];
      n.node.dataset.state=metric===null?"unknown":board;
      n.value.textContent=number(metric);
      n.value.title=id==="owner"?"Карточек с вопросом к владельцу":"Проблемных карточек в области";
      drawTasks(n,metric===null?[]:list);
    }
    for (const id of Object.keys(PRINCIPAL)) drawTasks(nodes[id],area==="work"?[]:cardsHeldBy(state.scoped,id,now));
  }

  function selectDepartment(id,trigger=null) {
    if (deptSelected===id && trigger) id=null;
    deptSelected=id;
    if(trigger)deptReturn=trigger;
    for (const key of DEPARTMENTS) nodes[key].name.setAttribute("aria-expanded",String(key===id));
    departmentDetail.hidden=!id;
    departmentDetail.dataset.voDepartmentDetail=id||"";
    if(!id){deptBody.replaceChildren();deptTitle.textContent="";if(trigger||deptReturn)deptReturn?.focus();return;}
    renderDepartment(Date.now());
    deptTitle.focus({preventScroll:true});
    departmentDetail.scrollIntoView({block:"nearest",behavior:reduced()?"instant":"smooth"});
  }

  function renderDepartment(now) {
    if(!deptSelected)return;
    const id=deptSelected;
    const v=deptValues.get(id)??{metric:null,copy:"Данные ещё не получены",fresh:"unknown",from:"board",group:null};
    const sourceData=safeData(v.from), record=sourceData?data[v.from]:null;
    deptTitle.textContent=DEPT_TITLES[id]+" · текущая область";
    const first=h("strong",{},number(v.metric));
    const figures=h("div",{class:"vo-dept-figures","data-state":v.fresh},first,h("span",{},v.copy));
    const leaseList=(v.group?.cards??[]).slice(0,4);
    const canOpenCards=sourceState("board",now)==="fresh";
    const cards=leaseList.length?h("ul",{class:"vo-dept-leases","aria-label":"Подтверждённые аренды"},
      ...leaseList.map((card,i)=>h("li",{},h("span",{},DEPT_STAGE[card.state]||"Статус не уточнён",
        " · аренда до ",when(card.until)),
        canOpenCards?h("button",{type:"button",class:"vo-open",onclick:()=>{
          const current=deptValues.get(id)?.group?.cards.find(row=>row.room===card.room&&row.id===card.id);
          if(deptSelected===id && sourceState("board")==="fresh" && current?.until>Date.now())ctx.task(card.room,card.id);
        }},"Карточка "+(i+1)+" ↗"):null))):null;
    const dest=destination(id);
    const native=h("button",{type:"button",class:"vo-open","data-vo-dept-window":id,disabled:!dest,onclick:()=>jump(id)},
      id==="dev"||id==="pm"?"Задачи отдела ↗":"Штатное окно ↗");
    const history=h("button",{type:"button",class:"vo-open","data-vo-dept-history":"",
      disabled:area!=="all",onclick:()=>document.getElementById("vo-unified-dashboard")?.scrollIntoView({block:"start"})},
    "Общая сводка ↗");
    // Replace only this view's read-only content; no own history sampler and no fabricated history.
    patchChildren(deptBody,[figures,
      h("p",{class:"vo-dept-source"},SOURCE[v.from]||"Источник не подтверждён"," · ",
        record?when(record.at??record.readAt):"время неизвестно"," · ",STATUS[v.fresh]),
      h("p",{},v.group?.held?("Подтверждённых аренд: "+v.group.held+" · в работе: "+v.group.work+" · проблем: "+v.group.problems)
        :"Подтверждённые аренды по отделу недоступны."),
      cards,
      v.group?.held>4?h("p",{},"Показаны четыре аренды; точное число указано выше."):null,
      !dest?h("p",{},id==="dev"||id==="pm"?"Подтверждённых карточек для перехода нет.":"Нет штатного окна с ограничением текущей области."):null,
      h("div",{class:"vo-dept-actions"},native,history),
      h("p",{class:"vo-dept-source"},"Исторический ряд по отделу не предоставлен общим источником.",
        area!=="all"?" Общая сводка доступна только в области «Все».":"")].filter(Boolean),true);
  }

  function drawDepartments(now) {
    const observed=departmentLoad(state.scoped,now);
    const finance=safeData("finance"), hub=safeData("hub");
    for (const id of DEPARTMENTS) {
      const {node,value}=nodes[id];
      const group=observed.groups.get(id);
      let metric=null, from="board";
      let copy=({
        pm:"Нет подтверждённых аренд координаторов",
        finance:"Очередь финансиста недоступна",
        otk:"Счётчик проверок не отдан по отделу",
        dev:"Нет подтверждённых аренд разработки",
        vera:"Нет разреза хаба по области",
      })[id] ?? "Нет подтверждённого разреза по отделу";
      if (group) {
        metric=group.work;
        copy="В работе из "+group.held+" подтверждённых аренд"+(group.problems?" · проблем: "+group.problems:"");
      }
      if (id==="dispatch") {
        metric=state.metrics.inbox;from="inbox";
        copy=metric===null?"Счётчик входящих недоступен":
          "Без решения"+(state.metrics.questions===null?"":" · вопросов: "+state.metrics.questions);
      } else if (id==="finance" && finance?.available===true && count(finance.queue)!==null) {
        metric=finance.queue;from="finance";copy="В очереди личного финансиста";
      } else if (id==="vera" && count(hub?.connected)!==null && count(hub?.ok)!==null) {
        metric=hub.ok;from="hub";copy="Работают из "+hub.connected+" подключённых · весь хаб";
      }
      if (area==="work" && !destination(id) && metric===null) copy=({
        finance:"Нет рабочей очереди финансиста",
        otk:"Нет рабочей очереди ОТК",
        vera:"Нет рабочего разреза хаба",
      })[id] ?? "Нет разреза по рабочей области";
      const fresh=metric===null?"unknown":sourceState(from,now);
      deptValues.set(id,{metric,copy,from,fresh,group});
      node.dataset.state=fresh;
      value.textContent=number(metric);
      value.title=copy+(fresh==="stale"?" · устарело":"");
      drawTasks(nodes[id],group?.cards??[]);
    }
    renderDepartment(now);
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
      data.board={data:{generated_at:current.meta?.generatedAt,items:[...current.items.values()]},
        at:utcMs(current.meta?.generatedAt),readAt:Date.now()};
    }
    if (shown())draw();
  }

  function later() {
    if (retry!==null) return;
    retry=setTimeout(()=>{retry=null;refresh();},BACKOFF);
  }
  async function refresh(force=false) {
    const selected=loadArea();
    if (selected!==area) {
      area=selected; requestRun++; busy=false; activeRequest?.abort(); data={}; deptValues.clear(); tracker.reset(); clearRoute(true); selectDepartment(null);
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
        .then(d=>({undecided:d.counts?.undecided,questions:Array.isArray(d.clarifications)?d.clarifications.length:null}))],
      ["agents",()=>api.agents(signal)],
      ["overview",overviewData],["activity",()=>api.agentActivity(signal)],
      ["finance",()=>api.financier(signal).then(r=>({available:r?.available,queue:r?.queue}))],
      ["hub",()=>hubData().then(r=>({connected:r?.connected,ok:r?.ok}))],
    ].filter(([key])=>permitsOfficeSource(key,selected) &&
      (!["finance","hub"].includes(key) || force || Date.now()-(data[key]?.readAt??0)>90_000));
    let journalRead=false;
    const current=()=>id===requestRun && selected===loadArea();
    // A current zero is not contingent on the other departments answering.
    // Routes only depend on the fresh board and the authorized event journal.
    function publish() {
      if(!current()||!shown())return;
      const scope=draw(), now=Date.now();
      if(!journalRead || !["activity","board"].every(k=>sourceState(k,now)==="fresh"))return;
      journalRead=false;
      const recent=tracker.next(safeData("activity")?.items,scope,now);
      if(!recent)return;
      routeInfo.textContent=`${when(recent.ms)} · ${ZONES[recent.from].name} → ${ZONES[recent.to].name}`;
      animate(segment(recent.from,recent.to),"confirmed");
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
