/** Рабочий стол: схема сверху и переходы в существующие отделы; никаких записей и новых полномочий. */
import { api } from "../api.js";
import { loadArea } from "../area.js";
import { h } from "../dom.js";
import { icon, svg } from "../kit.js";
import { patchChildren } from "../patch.js";
import { overviewData, store } from "../store.js";
import { cardKey, utcMs } from "../views/agents-now-model.js";
import { dataState, keysOf, linkedCards, mapData, routeTracker, zoneOf } from "./virtual-office-model.js";

const WAIT = 12_000, INTERVAL = 30_000, BACKOFF = 5_500;
const fmt = new Intl.DateTimeFormat("ru-RU",{dateStyle:"short",timeStyle:"medium"});
const when = value => Number.isFinite(value) ? fmt.format(value) : "время неизвестно";
const STATUS = {fresh:"обновлено", stale:"данные устарели", unknown:"нет данных"};
const METRICS = [["inbox","Без решения"],["questions","Вопросы во входящих"],["total","Открытые задачи"],
  ["work","В работе"],["new","Без исполнителя"],["wait","Ждут"],["problems","Проблемы"]];
const ZONES = {
  pm:["Координация","Координация","team",["office","agents-now"],14,24],
  finance:["Финансы","Финансист","wallet",["finance","finance"],36,24],
  otk:["Контроль","ОТК","check",["team","agents-live",{agent:"otk",routeKey:"agents-live"}],65,24],
  dev:["Разработка","Разработчики","exec",["office","tasks"],86,24],
  dot:["Личные помощники","DOT","zones",["team","people"],9,70],
  duet:["Личные помощники","Duet","links",["team","people"],20,70],
  owner:["Решения","Владелец","help",["office","tasks",{group:"me"}],36,70],
  vera:["Серверная","Вера","vera",["vera","sources"],65,70],
  watch:["Мониторинг","Сторож","clock",["office","agents-now"],86,70],
  dispatch:["Входящие","Диспетчер","jobs",["office","inbox"],50,91],
};
const PRINCIPAL = {dot:["dot"],duet:["claude-duet","duet"]};
const SOURCE = {board:"Задачи", inbox:"Входящие, прочитано", agents:"Пульс"};
const CANONICAL_ACTOR_TEXT = id => ZONES[id]?.[1];
const number = n => n == null ? "—" : String(n);
const control = (label,key,fn) => h("button",{type:"button",class:"vo-control","data-vo-control":key,onclick:fn},label);

function withDeadline(promise) {
  let timer;
  return Promise.race([promise,new Promise((_,reject)=> {
    timer=setTimeout(()=>reject(new Error("Нет ответа")),WAIT);
  })]).finally(()=>clearTimeout(timer));
}

function drawing() {
  const path=svg("path",{class:"vo-eventline",d:"M0 0"});
  const motion=svg("animateMotion",{dur:"1.8s",begin:"indefinite",fill:"freeze",path:"M0 0"});
  const point=svg("circle",{class:"vo-dot",r:1.05},motion);
  const routes=svg("svg",{class:"vo-route",viewBox:"0 0 100 100",preserveAspectRatio:"none",
    "data-active":"false","data-mode":"none","aria-hidden":"true"},
  svg("path",{class:"vo-guide",d:"M14 24V47H86V24 M36 24V70 M65 24V70 M86 47V70 M14 47V57H9V70 M14 57H20V70 M50 47V97"}),
  path,point);
  return {routes,path,motion};
}

export function virtualOffice(ctx,visible) {
  const root=h("section",{class:"vo-office","aria-label":"Виртуальный офис"});
  const content=h("div",{id:"vo-content",class:"vo-content"});
  const metrics=h("div",{class:"vo-metrics","aria-label":"Сводка по текущей области"});
  const scopeLabel=h("span",{class:"vo-scope"});
  const status=h("p",{class:"vo-times"});
  const feed=h("ol",{class:"vo-feed","aria-label":"Недавние события личного Офиса"});
  const feedInfo=h("p",{class:"vo-feed-info"});
  const routeNote="На карте появляются подтверждённые передачи. Линия между участниками условная.";
  const routeInfo=h("p",{class:"vo-route-info","aria-live":"polite"},routeNote);
  const progress=h("div",{class:"vo-route-progress","aria-hidden":"true"},h("i"));
  const dialog=h("dialog",{class:"vo-passport","aria-label":"Паспорт роли"});
  const route=drawing(), tracker=routeTracker(), media=matchMedia("(prefers-reduced-motion: reduce)");
  const details={}, cells={};
  let focussed, area=loadArea(), data={}, state, muted=false, requestRun=0, busy=false, last=0,
    unsub=null, retry=null, routeTimer;

  function jump(key) { ctx.open(...ZONES[key][3]); }
  const panels=[["pm"],["finance"],["otk"],["dev"],["dot","duet"],["owner"],["vera"],["watch"],["dispatch"]].map(keys=>{
    const key=keys[0];
    return h("section",{class:"vo-room","data-vo-room":key},
      h("button",{type:"button",class:"vo-open","data-vo-open":key==="dispatch"?"inbox":key==="dev"?"tasks":key,
        onclick:()=>jump(key)},ZONES[key][0]," ↗"),
      h("div",{class:"vo-furniture","aria-hidden":"true"},h("i"),h("i")),
      h("div",{class:"vo-seats"},...keys.map(id=>{
        const title=ZONES[id][1];
        details[id]=h("small",{},"—");
        const button=h("button",{type:"button",class:"vo-agent","data-vo-zone":id,
          "aria-label":`Паспорт: ${title}`,onclick:()=>passport(id,button)},
        h("span",{class:"vo-avatar","aria-hidden":"true"},icon(ZONES[id][2],20)),h("b",{},title));
        return h("div",{class:"vo-seat"},button,details[id]);
      })));
  });
  const queue=h("strong",{},"—");
  const queueTile=h("button",{type:"button",class:"vo-queue",onclick:()=>jump("dispatch")},
    h("span",{},"Очередь"),queue,h("small",{},"без решения"));
  const plan=h("div",{class:"vo-plan",role:"group","aria-label":"План Офиса сверху"},route.routes,...panels,queueTile);
  const collapse=control("Свернуть","collapse",()=>{
    content.hidden=!content.hidden;
    collapse.setAttribute("aria-expanded",String(!content.hidden));
    collapse.textContent=content.hidden?"Развернуть":"Свернуть";
    if (content.hidden) {tracker.reset();clearRoute(true);}
    else refresh(true);
  });
  collapse.setAttribute("aria-controls",content.id);
  collapse.setAttribute("aria-expanded","true");
  const motion=control("","motion",()=>{muted=!muted;motionLabel();if(muted)clearRoute();});
  const reread=control("Обновить","refresh",()=>refresh(true));
  const demo=control("Показать пример","demo",()=>{
    routeInfo.textContent="Пример: вход → диспетчер → очередь → работа. Это не фактическое событие.";
    animate("M50 98 V91 V68 V47 H86 V24","demo");
  });
  const toggle=control("Маршруты вкл.","routes",()=>{
    const off=route.routes.hasAttribute("hidden");
    route.routes.toggleAttribute("hidden",!off);
    toggle.setAttribute("aria-pressed",String(off));
    toggle.textContent=off?"Маршруты вкл.":"Маршруты выкл.";
    if (!off) clearRoute();
  });
  toggle.setAttribute("aria-pressed","true");
  for (const [key,label] of METRICS) {
    const strong=h("strong",{},"—"), el=h("div",{"data-vo-metric":key,"data-state":"unknown"},strong,h("small",{},label));
    cells[key]={strong,el}; metrics.append(el);
  }
  content.append(metrics,h("div",{class:"vo-body"},h("div",{class:"vo-floor"},plan),
    h("aside",{class:"vo-side"},h("h3",{},"Недавнее"),feedInfo,feed,demo,routeInfo,progress)),status);
  root.append(h("header",{class:"vo-head"},h("div",{},h("h2",{},"Виртуальный офис"),scopeLabel),
    h("div",{class:"vo-controls"},reread,toggle,motion,collapse)),content,dialog);
  dialog.addEventListener("close",()=>focussed?.focus());
  const reduced=()=>muted||media.matches;
  function motionLabel() {
    motion.disabled=media.matches;
    motion.setAttribute("aria-pressed",String(!reduced()));
    motion.textContent=media.matches?"Без движения (система)":muted?"Движение выкл.":"Движение вкл.";
  }
  const motionChanged=()=>{motionLabel();if(reduced())clearRoute();};
  media.addEventListener("change",motionChanged);
  motionLabel();

  function clearRoute(reset=false) {
    delete root.dataset.voEvent;
    if(reset)routeInfo.textContent=area==="work"?"Журнал передач доступен в личной области.":routeNote;
    clearTimeout(routeTimer);
    route.routes.dataset.active="false";
    route.routes.dataset.mode="none";
    route.motion.endElement?.();
  }
  function animate(path,mode) {
    clearRoute();
    if (route.routes.hasAttribute("hidden")) return;
    route.routes.dataset.active="true"; route.routes.dataset.mode=mode; root.dataset.voEvent=mode;
    route.path.setAttribute("d",path); route.motion.setAttribute("path",path);
    if (!reduced())route.motion.beginElement?.();
    routeTimer=setTimeout(clearRoute,2100);
  }

  const sourceState=(key,now=Date.now())=>dataState(data[key],now);
  const shown=()=>root.isConnected&&!content.hidden&&visible();

  function cardMetric(n,label) { return n == null ? "Нет данных о задачах" : `${label}: ${n}`; }
  function note(id,now) {
    const m=state?.metrics ?? {};
    if (id==="dispatch") {
      const d=data.agents?.data?.dispatcher;
      return !d?.available ? "Пульс неизвестен" : d.alive === true ? "Связь подтверждена"
        : d.alive === false ? "Нет свежего пульса" : "Нет отметки пульса";
    }
    if (id==="pm")return cardMetric(m.new,"Без исполнителя");
    if (id==="dev")return "Карточки и выпуск";
    if (id==="owner")return cardMetric(m.owner,"Карточек с вопросом");
    if (id==="watch")return cardMetric(m.problems,"Проблемных · по области");
    if (id==="vera")return "Источники и контекст";
    if (id==="otk"||id==="finance") {
      const service=data.agents?.data?.managed?.find(s=>s.id===id);
      return service?.enabled===false?"Выключено":service?.queue_name?"Разрез в штатном окне":"Статус не подтверждён";
    }
    const regs=data.overview?.data?.registrations;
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
    const now=Date.now(), [,label,,target]=ZONES[id];
    const regs=PRINCIPAL[id] && data.overview?.data?.registrations?.filter(r=>PRINCIPAL[id].includes(r.principal)) || [];
    const facts=id==="dispatch" && data.agents?.data?.dispatcher;
    const links=sourceState("board")==="fresh" && sourceState("overview")==="fresh" && sourceState("agents")==="fresh" ?
      linkedCards(state?.scoped,data.agents.data,data.overview.data,now) : new Map();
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
    h("button",{type:"button",class:"vo-open",onclick:()=>{dialog.close();ctx.open(...target);}},"Открыть штатное окно ↗"));
    dialog.showModal();
  }

  function draw() {
    const now=Date.now();
    state=mapData(data.board?.data,data.inbox?.data,area);
    const scope=keysOf(state.scoped);
    scopeLabel.textContent="Область: "+({all:"Все",work:"Работа",personal:"Личное"}[area]||"Все");
    for (const [id,{el,strong}] of Object.entries(cells)) {
      const from=id==="inbox"||id==="questions"?"inbox":"board";
      el.dataset.state=state.metrics[id]===null?"unknown":sourceState(from,now);
      el.title=STATUS[el.dataset.state]; strong.textContent=number(state.metrics[id]);
    }
    queue.textContent=number(state.metrics.inbox);
    queueTile.dataset.state=cells.inbox.el.dataset.state;
    queueTile.title=cells.inbox.el.title;
    for (const [id, el] of Object.entries(details)) {
      const from=PRINCIPAL[id]?"overview":["dispatch","finance","otk"].includes(id)?"agents":["vera","dev"].includes(id)?null:"board";
      el.textContent=note(id,now)+(from&&sourceState(from,now)==="stale"?" · устарело":"");
    }
    const known=area!=="work" && sourceState("activity",now)!=="unknown" && sourceState("board",now)!=="unknown";
    const recent=known?(data.activity.data.items??[]).filter(e=>e.id && e.at && utcMs(e.at)!==null &&
      scope.has(cardKey(e.room,e.task_id))).slice(0,4):[];
    feedInfo.textContent=area==="work"?"Журнал передач относится к личной области.":!known?"Журнал недоступен для области."
      : ["activity","board"].some(k=>sourceState(k,now)==="stale")?"Последние известные события (устарели)."
        : recent.length?"":"Событий для этой области нет.";
    patchChildren(feed,recent.map(e=>{
      const from=CANONICAL_ACTOR_TEXT(zoneOf(e.source)),to=CANONICAL_ACTOR_TEXT(zoneOf(e.target));
      return h("li",{"data-key":e.id},h("button",{type:"button",onclick:()=>ctx.task(e.room,e.task_id)},
        h("time",{dateTime:new Date(utcMs(e.at)).toISOString()},when(utcMs(e.at))),
        h("span",{},e.label||"Событие",from&&to?" · "+from+" → "+to:"")));
    }));
    status.textContent=Object.entries(SOURCE).map(([key,label])=>`${label}: ${data[key]?
      when(data[key].at??data[key].readAt):"—"} · ${STATUS[sourceState(key,now)]}`).join(" / ");
    return scope;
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
      area=selected; requestRun++; data={}; tracker.reset(); clearRoute(true);
      clearPassport();
      board(store.get("tasks")); draw(); force=true;
    }
    if (!shown()) return;
    if(!unsub)unsub=store.subscribe("tasks",board);
    if(busy || (!force&&performance.now()-last<BACKOFF)){later();return;}
    const id=++requestRun;
    last=performance.now();busy=true; draw();
    const signal=AbortSignal.timeout(WAIT);
    const reads=[
      ["inbox",()=>api.inbox({decision:"undecided",cards:"0",...(area!=="all"&&{area})},{signal})
        .then(d=>({undecided:d.counts?.undecided,questions:Array.isArray(d.clarifications)?d.clarifications.length:null}))],
      ["agents",()=>api.agents()],
      ...(area!=="work"?[["overview",overviewData],["activity",()=>api.agentActivity(signal)]]:[]),
    ];
    let journalRead=false;
    try {
      const cachedBoard=store.get("tasks");
      const checkedAt=data.board?.at??data.board?.readAt??0;
      // A quiet event stream is not proof that the task board was refreshed. Reuse the store,
      // with a bounded revalidation when idle; an explicit refresh checks the board as well.
      const verifyBoard=cachedBoard.ready && (force || Date.now()-checkedAt>90_000)
        ? store.refresh("tasks") : store.current("tasks");
      const boardRead=withDeadline(verifyBoard).catch(()=>{
        if (id===requestRun && data.board) data.board.failed=true;
      });
      await Promise.all([boardRead,...reads.map(async ([key,read])=>{
        try {
          const value=await withDeadline(read());
          if(id!==requestRun||selected!==loadArea())return;
          data[key]={data:value,at:utcMs(value?.generated_at),readAt:Date.now()};
          if(key==="activity")journalRead=true;
        }catch(error){
          if(id!==requestRun)return;
          if([401,403].includes(error?.status)){
            delete data[key];
            clearPassport();
            if(key==="activity")clearRoute(true);
          }
          else if(data[key])data[key].failed=true;
          if(key==="activity")tracker.reset();
        }
      })]);
      if(!shown()||id!==requestRun||selected!==loadArea())return;
      const scope=draw(), now=Date.now();
      if(journalRead && ["activity","board"].every(k=>sourceState(k,now)==="fresh")){
        const recent=tracker.next(data.activity.data.items,scope,now);
        if(recent){
          const [,,,,x,y]=ZONES[recent.from], [,,,,toX,toY]=ZONES[recent.to];
          routeInfo.textContent=`${when(recent.ms)} · ${ZONES[recent.from][1]} → ${ZONES[recent.to][1]}. Путь условный.`;
          animate(`M${x} ${y} V47 H${toX} V${toY}`,"confirmed");
        }
      } else if (journalRead) tracker.reset();
    }finally{
      busy=false;
      if(id!==requestRun||selected!==loadArea())later();
    }
  }

  const timer=setInterval(()=>{
    if(!root.isConnected){
      clearInterval(timer);clearTimeout(retry);clearRoute();unsub?.();media.removeEventListener("change",motionChanged);
    }else if(shown())refresh();
    else tracker.reset();
  },INTERVAL);
  return {root,refresh,areaChanged:()=>refresh(true)};
}
