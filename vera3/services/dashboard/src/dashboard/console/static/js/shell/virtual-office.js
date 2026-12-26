/** Рабочий стол: как работа идёт через Офис, от входа до выпуска, и кто её сейчас делает. Только чтение. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { utcMs } from "../format.js";
import { patchChildren } from "../patch.js";
import { avatar, learnModels } from "../portraits.js";
import { hubData, overviewData, store } from "../store.js";
import { identity } from "../views/agents-participants.js";
import { cardKey, cardsAt, dataState, mapData, moveTracker, placesOf, seatOf, stationOf, talkTracker } from "./virtual-office-model.js";
import { cardsPanel } from "./virtual-office-cards.js";
import { actorLabel, chart, LOAD, loadMark, personFacts, stationFacts, STATIONS, stationName, wordOf } from "./virtual-office-details.js";
import { ago, brief, linkOf, officePeople, pulse as activityOf, roleCalls, stateOf } from "./virtual-office-people.js";
import { sayEvent } from "./virtual-office-words.js";
import { closedCards, FLOW, flowCards, inboxEntries, inboxList } from "./virtual-office-flow.js";
import { flights } from "./virtual-office-flight.js";
import { workLinks } from "./virtual-office-links.js";
import { sceneView } from "./virtual-office-scene.js";

// Источник старше двух минут считается неизвестным, поэтому перечитывается раньше.
const WAIT = 12_000, INBOX_WAIT = 15_000, INTERVAL = 30_000, BACKOFF = 5_500, REREAD = 60_000;
// Чуть меньше двух шагов таймера: иначе полное чтение доски приходилось бы на третий.
const BOARD_REREAD = 55_000;
const fmt = new Intl.DateTimeFormat("ru-RU",{dateStyle:"short",timeStyle:"medium"});
const short = new Intl.DateTimeFormat("ru-RU",{day:"2-digit",month:"2-digit",hour:"2-digit",minute:"2-digit"});
const when = value => Number.isFinite(value) ? fmt.format(value) : "время неизвестно";
const STATUS = {fresh:"обновлено", stale:"данные устарели", unknown:"нет данных", loading:"загружается"};
const METRICS = ["total","wait","problems"], QUIET_AT_ZERO = new Set(["wait","problems"]);
const SOURCE = {board:"Задачи", inbox:"Входящие", agents:"Пульс", finance:"Очередь личного финансиста", hub:"Сводка Хаба"};
// Куда ведёт «Открыть окно» и кого показывает страница «Карта связей», где живут паспорт и настройки.
const WINDOW = {in:["office","inbox"], dispatch:["office","inbox"], pm:["office","tasks"], queue:["office","tasks",{group:"new"}],
  check:["office","tasks",{group:"work"}], release:["office","tasks",{group:"done"}], finance:["finance","finance"], vera:["vera","sources"],
  watch:["office","tasks",{group:"stuck"}]};
const PASSPORT = {dispatch:"dispatcher", pm:"pm", check:"otk", finance:"finance", vera:"coordinator"};
const PERSON = "person:", UNKNOWN = "неизвестно", IDLE = "пока без работы", NO_BOARD = "Неизвестно: доска задач сейчас недоступна.";
const NEWS = 8;
const count = value => Number.isInteger(value) && value >= 0 ? value : null;
const control = (label,key,fn) => h("button",{type:"button",class:"plain vo-control","data-vo-control":key,onclick:fn},label);

function withDeadline(promise,wait=WAIT) {
  let timer;
  return Promise.race([promise,new Promise((_,reject)=> {
    timer=setTimeout(()=>reject(new Error("Нет ответа")),wait);
  })]).finally(()=>clearTimeout(timer));
}

export function virtualOffice(ctx,visible) {
  const root=h("section",{class:"vo-office","aria-label":"Виртуальный офис"});
  const content=h("div",{id:"vo-content",class:"vo-content"});
  const metrics=h("p",{class:"vo-metrics","aria-label":"Сводка"});
  const status=h("p",{class:"vo-times"});
  const feed=h("ol",{class:"vo-feed","aria-label":"Недавние передачи между агентами"});
  const feedInfo=h("p",{class:"vo-feed-info"});
  const news=h("p",{class:"vo-news","aria-live":"polite"});
  const legend=h("p",{class:"vo-legend"},...LOAD.flatMap(([key,sign,word,why])=>[h("span",{title:why},loadMark(key,sign),word)," "]));
  const panel=cardsPanel({close:()=>select(null),openTask:(room,id)=>ctx.task(room,id),changed:()=>renderPanel(Date.now())});
  const media=matchMedia("(prefers-reduced-motion: reduce)");
  const floor=h("div",{class:"vo-scene",role:"group","aria-label":"Путь работы через Офис"});
  const air=flights(floor,()=>media.matches), moved=moveTracker(), talked=talkTracker(), links=workLinks(floor);
  const closed=closedCards(()=>renderPanel(Date.now()));
  const cells={};
  let selected=null, returnTo=null, people=[], stations={}, calls={}, events=[], handed=[], transfers=[], lastSeen=null;
  // Источник, который хотя бы раз ответил или сорвался. До этого на его месте заготовка, а не «неизвестно».
  const settled=new Set();
  let data={}, state, requestRun=0, busy=false, last=-Infinity, activeRequest=null, inboxRequest=null, unsub=null, retry=null;
  // Когда доска прочитана целиком. Правки соседних карточек это время не сдвигают.
  let boardRead=-Infinity;

  const collapse=control("Свернуть","collapse",()=>{
    content.hidden=!content.hidden;
    collapse.setAttribute("aria-expanded",String(!content.hidden));
    collapse.textContent=content.hidden?"Развернуть":"Свернуть";
    if (content.hidden) {settle();select(null);}
    else refresh(true);
  });
  collapse.setAttribute("aria-controls",content.id);
  collapse.setAttribute("aria-expanded","true");
  const reread=control("Обновить","refresh",()=>refresh(true));
  for (const key of METRICS) {
    const strong=h("strong",{},"—"), el=h("button",{type:"button","data-vo-metric":key,"data-state":"unknown",
      "aria-controls":panel.root.id,"aria-expanded":"false",onclick:()=>select(key,el)},strong," ",FLOW[key].label);
    cells[key]={strong,el}; metrics.append(el);
  }
  content.append(metrics,h("div",{class:"vo-stage"},floor,links.layer,air.layer),news,legend,panel.root,
    h("div",{class:"vo-side"},h("h3",{},"Передачи"),feedInfo,feed),status);
  root.append(h("header",{class:"vo-head"},h("h2",{},"Виртуальный офис"),h("div",{class:"vo-controls"},reread,collapse)),content);
  const motionChanged=()=>{if(media.matches)air.stop();};
  media.addEventListener("change",motionChanged);

  const pending=(...keys)=>keys.some(key=>!settled.has(key)&&!data[key]);
  const sourceState=(key,now=Date.now())=>pending(key)?"loading":dataState(key,data[key],now);
  /** Устаревший, неполный или сорванный ответ не показывается как действующий. */
  const safeData=key=>sourceState(key)==="fresh"?data[key].data:undefined;
  const shown=()=>root.isConnected&&!content.hidden&&visible();
  /** Сцену не видно: накопленное за это время потом не проигрывается. */
  function settle() {moved.reset();talked.reset();air.stop();}

  const personOf=actor=>people.find(p=>identity(p.actor)===identity(actor));
  const nameOf=actor=>stationOf(actor)?actorLabel(actor):personOf(actor)?.name??actorLabel(actor);
  const seatName=(place,key)=>STATIONS[place]?stationName(place):(holderOf(place,key)?.name??"исполнитель");
  const holderOf=(place,key)=>people.find(p=>PERSON+identity(p.actor)===place)
    ??people.find(p=>p.cards.some(c=>cardKey(c.room,c.id)===key));
  /** Место на сцене. Участника, которого на ней нет, движение не выдумывает. */
  function nodeAt(place,key) {
    if (!place) return null;
    const seat=STATIONS[place]?place:PERSON+identity(holderOf(place,key)?.actor??{});
    return floor.querySelector(`[data-seat="${CSS.escape(seat)}"]`);
  }

  /** Новая доска показывает переходы карточек, журнал — обращения агентов друг к другу. */
  function animate(now) {
    const moves=sourceState("board",now)==="fresh"?moved.next(placesOf(safeData("board"))):[];
    const talks=safeData("activity")?talked.next(safeData("activity").items,now):[];
    const steps=[...moves.map(m=>({from:nodeAt(m.from),to:nodeAt(m.to,m.key),text:brief(m.title,4),
      line:`«${brief(m.title,8)}»: ${m.from?seatName(m.from)+" → ":"новая, "}${seatName(m.to,m.key)}`})),
    ...talks.map(e=>e.kind==="done"
      ? {from:nodeAt(seatOf(e.source)),to:nodeAt("release"),text:brief(e.title,4),line:`${sayEvent(e,nameOf)}: «${brief(e.title,8)}»`}
      : {from:nodeAt(seatOf(e.source)),to:nodeAt(seatOf(e.target)),talk:true,text:e.label,
        line:`${sayEvent(e,nameOf)}: «${brief(e.title,8)}»`})];
    if (!steps.length) return;
    news.textContent=short.format(now)+" · "+steps.slice(0,2).map(s=>s.line).join("; ")+(steps.length>2?`; ещё ${steps.length-2}`:"");
    air.play(steps);
  }

  function dispatcherView() {
    const d=safeData("agents")?.dispatcher;
    if (!d?.available) return {count:null,state:"unknown",word:UNKNOWN};
    return {count:count(d.queue),state:d.alive===true?"free":d.alive===false?"stuck":"unknown",
      word:d.alive===true?(d.queue?"разбирает":"на связи"):d.alive===false?"нет пульса":UNKNOWN};
  }

  /** Участки по данным своих источников. Неизвестное остаётся неизвестным, общей сводкой не подменяется. */
  function stationsAt(now) {
    const board=safeData("board"), held=id=>cardsAt(board,id), inbox=safeData("inbox");
    const finance=safeData("finance"), hub=safeData("hub");
    const signals=safeData("activity")?.stations, lead=signals?.pm, watch=signals?.watch, checked=signals?.check;
    // «Без работы» говорит только ответивший источник: молчание источника работу не исключает.
    const idle=key=>safeData(key)?IDLE:"";
    const own=(id,extra={})=>{
      const cards=held(id), call=calls[id==="check"?"otk":id];
      return {id,cards,count:board?cards.length:null,state:!board?"unknown":cards.length?"work":"free",
        model:call?.model,word:cards.length?"":call?ago(call.at,now):idle(id==="check"?"overview":"activity"),...extra};
    };
    const at={
      in:{id:"in",count:state.inbox,state:state.inbox===null?"unknown":state.inbox?"work":"free",
        word:state.inbox?"ждут решения":state.inbox===0?"всё разобрано":UNKNOWN,counts:inbox?.counts},
      dispatch:{id:"dispatch",...dispatcherView()}, pm:own("pm",leadView(lead,now)), queue:own("queue",{word:""}), check:own("check",checked?{word:checked.what+" "+ago(utcMs(checked.at),now)}:{}),
      release:own("release",{word:"",note:state.closed===null?null:"за сутки закрыто "+state.closed}),
      finance:own("finance",financeView(finance,now)),
      vera:own("vera",count(hub?.connected)===null||count(hub?.ok)===null?{}:{word:`подключений ${hub.ok} из ${hub.connected}`}),
      // Проблемные карточки чужие: сторож за ними следит, сам он не заблокирован.
      watch:own("watch",{state:board?"free":"unknown",word:watch?watch.what+" "+ago(utcMs(watch.at),now):idle("activity")}),
    };
    if (at.watch.count!==null) at.watch.note=at.watch.count?"под присмотром проблемных: "+at.watch.count:"проблемных карточек нет";
    const from={in:["inbox"],dispatch:["agents"],finance:["board","finance"],vera:["board","hub"],pm:["board","activity","overview"],
      watch:["board","activity"],check:["board","overview","activity"]};
    for (const id of Object.keys(at)) if (pending(...(from[id]??["board"]))) at[id]={id,cards:[],count:null,state:"loading",word:""};
    return at;
  }
  /** Координацию ведёт сессия, которая раздаёт поручения: её имя, модель и время последнего. */
  function leadView(lead,now) {
    if (!lead) return {};
    const session=(safeData("agents")?.accounts??[]).flatMap(a=>a.sessions??[]).find(s=>s.session_name===lead.session);
    return {word:lead.what+" "+ago(utcMs(lead.at),now),note:nameOf(lead),...session?.model&&{model:session.model}};
  }
  /** Финансист работает по расписанию: его след — последний проход, а не карточка. */
  function financeView(finance,now) {
    if (finance?.available!==true) return {};
    const queue=count(finance.queue), at=Math.max(...[finance.daily,finance.nightly].map(v=>utcMs(v)??0));
    return {count:queue,state:finance.alive===false?"stuck":queue?"work":"free",...finance.model&&{model:finance.model},
      word:finance.alive===false?"давно не проверял":at?"проверил деньги "+ago(at,now):IDLE};
  }

  function draw() {
    const now=Date.now(), overview=safeData("overview"), sources=peopleSources(now);
    state=mapData(safeData("board"),safeData("inbox"));
    events=safeData("activity")?.items??null; handed=safeData("activity")?.handoffs??null; transfers=safeData("activity")?.transfers??[];
    calls=roleCalls(overview);
    learnModels((overview?.registrations??[]).map(r=>({actor:{agent:r.principal,session:r.session_name},model:r.configured_model})));
    learnModels(people.map(p=>({actor:p.actor,model:p.model})));
    people=officePeople({board:safeData("board"),agents:safeData("agents"),overview},{now,sources,events:events??[]})
      .filter(p=>!stationOf(p.actor));
    // Ответ реестра меняет строку держателя на строку сессии: участник тот же, панель остаётся на нём.
    if (selected?.startsWith(PERSON) && lastSeen && !people.some(p=>PERSON+p.id===selected)) {
      const same=personOf(lastSeen.actor);
      if (same) selected=PERSON+same.id;
    }
    for (const [id,{el,strong}] of Object.entries(cells)) {
      const known=state[id]!==null, source=sourceState("board",now);
      el.dataset.state=!known&&source==="fresh"?"unknown":source;
      el.toggleAttribute("data-quiet",QUIET_AT_ZERO.has(id)&&state[id]===0);
      el.title=STATUS[el.dataset.state]; strong.textContent=known?String(state[id]):source==="loading"?"—":UNKNOWN;
    }
    stations=stationsAt(now);
    patchChildren(floor,sceneView({stations,people,
      known:sources==="fresh",loading:sources==="loading",empty:sources==="loading"?null:sources!=="fresh"?"Сессии: "+STATUS[sources]+".":people.length?null:"Сейчас никого нет на связи."},
    {open:select,openPerson:(id,node)=>select(PERSON+id,node),selected,now,nameOf}),true);
    showLinks();
    const recent=transfers.slice(0,NEWS);
    feedInfo.textContent=pending("activity")?"":!events?"Передачи: "+UNKNOWN+".":recent.length?"":"За неделю передач не было.";
    air.keep();
    patchChildren(feed,recent.map(e=>h("li",{"data-key":e.id},h("button",{type:"button",onclick:()=>ctx.task(e.room,e.task_id)},
      h("span",{},sayEvent(e,nameOf)),
      h("small",{},brief(e.title,8)),
      h("time",{dateTime:new Date(utcMs(e.at)).toISOString()},short.format(utcMs(e.at)))))),true);
    const doubtful=["board","inbox","agents"].filter(k=>!["fresh","loading"].includes(sourceState(k,now))).map(k=>`${SOURCE[k]}: ${STATUS[sourceState(k,now)]}`);
    const boardAt=data.board?.at??data.board?.readAt;
    reread.title=Number.isFinite(boardAt)?"Задачи на "+when(boardAt):"Задачи ещё не получены";
    status.textContent=doubtful.join(" · ");
    status.hidden=!doubtful.length;
    renderPanel(now);
    animate(now);
  }

  function showLinks() {
    links.show(people.flatMap(person=>{
      const link=linkOf(person,transfers), mine=PERSON+identity(person.actor), other=link&&seatOf(link.other);
      const from=nodeAt(mine), to=nodeAt(other);
      return from&&to&&from!==to?[{key:[mine,other].sort().join(" "),from,to}]:[];
    }));
  }

  /** Общая свежесть сведений о сессиях: самый слабый из трёх источников. */
  function peopleSources(now) {
    const states=["board","agents","overview"].map(k=>sourceState(k,now));
    return ["loading","unknown","stale"].find(s=>states.includes(s))??"fresh";
  }

  function mark(id) {
    for (const [key,{el}] of Object.entries(cells)) el.setAttribute("aria-expanded",String(key===id));
    for (const el of floor.querySelectorAll("[data-vo-station]")) el.setAttribute("aria-expanded",String(el.dataset.voStation===id));
    for (const el of floor.querySelectorAll(".vo-person")) el.setAttribute("aria-expanded",String(PERSON+el.dataset.voPerson===id));
  }
  function select(id,trigger=null) {
    if (selected===id && trigger) id=null;
    selected=id;
    if(trigger)returnTo=trigger;
    mark(id);
    closed.reset(); panel.hide(); lastSeen=null;
    if(!id){returnTo?.focus();return;}
    if(id==="release")closed.load();
    renderPanel(Date.now());
    panel.focus();
    panel.root.scrollIntoView({block:innerWidth<=1080?"start":"nearest",behavior:media.matches?"instant":"smooth"});
  }

  const sourceLine=(from,now)=>SOURCE[from]+" · "+(data[from]?when(data[from].at??data[from].readAt):"время неизвестно")+" · "+STATUS[sourceState(from,now)];
  function renderPanel(now) {
    if(!selected)return;
    if(FLOW[selected])renderFlow(selected,now);
    else if(selected.startsWith(PERSON))renderPerson(now);
    else renderStation(selected,now);
  }

  function renderStation(id,now) {
    const at=stations[id], face=STATIONS[id].face, call=calls[id==="check"?"otk":id], from=id==="in"?"inbox":id==="dispatch"?"agents":"board";
    const list=id==="in"?inboxList(safeData("inbox")):id==="release"?released(at):{cards:at.cards??[],
      empty:id==="dispatch"?"Сообщения, которые ждут решения, лежат на участке «Вход».":!safeData("board")?NO_BOARD
        :id==="watch"?"Проблемных карточек нет.":"Карточек здесь сейчас нет."};
    panel.show(id,{...list, title:stationName(id), portrait:face?avatar(face,at.model):null,
      word:[at.word,at.note].filter(Boolean).join(" · "), chart:chart(activityOf(call?.points,now)),
      facts:stationFacts(id,{now,call,model:at.model,dispatcher:id==="dispatch"&&safeData("agents")?.dispatcher,
        note:id==="finance"&&at.count!==null?"В очереди личного финансиста: "+at.count:null}),
      search:(list.cards?.length??0)>8, source:sourceLine(from,now), passport:PASSPORT[id]?()=>openPassport({agent:PASSPORT[id]}):null,
      jump:()=>ctx.open(...WINDOW[id])});
  }
  /** На выпуске сначала принятое, но не закрытое, за ним закрытое за сутки. */
  function released(at) {
    const day=closed.view();
    return {...day,cards:[...(at.cards??[]),...day.cards]};
  }
  const openPassport=target=>ctx.open("team","agents-live",{...target,routeKey:"agents-live"});

  /** Ушедший со сцены: его присутствие по-прежнему называет реестр. */
  const presenceOf=person=>safeData("overview")?.registrations.find(r=>r.reference===person.link?.reference)?.presence;
  function renderPerson(now) {
    const sources=peopleSources(now);
    const person=lastSeen=people.find(p=>PERSON+p.id===selected)??(lastSeen&&{...lastSeen,cards:[],gone:true,
      ...stateOf({cards:[],presence:presenceOf(lastSeen),sources})});
    if(!person){select(null);return;}
    const lost=person.gone&&sources!=="fresh";
    panel.show(selected,{
      title:person.name, portrait:avatar(person.face,person.model), word:wordOf(person,now,nameOf), chart:person.gone?null:chart(person.activity),
      facts:person.gone?[]:personFacts(person,{now,events:handed,link:linkOf(person,transfers),nameOf}), cards:person.cards,
      empty:lost?"Неизвестно: сведения об участнике сейчас недоступны.":person.gone?"Карточек участник больше не держит.":!safeData("board")?NO_BOARD:"Карточек сейчас нет.",
      source:"Задачи: "+STATUS[sourceState("board",now)]+" · сессии: "+STATUS[sources],
      passport:person.link?()=>openPassport(person.link):null,
    });
  }

  function renderFlow(id,now) {
    const {title,group}=FLOW[id], board=safeData("board");
    panel.show(id,{source:sourceLine("board",now),cards:flowCards(board,id),empty:board?"Таких карточек сейчас нет.":NO_BOARD,
      title,search:true,jump:()=>ctx.open("office","tasks",group&&{group})});
  }

  function board(current) {
    if (current.denied) {
      delete data.board;
      settle();
    } else if (current.lost) {
      if(data.board)data.board.failed=true;
    // Сорвались только изменения: прочитанная доска верна на своё время, возраст покажет её отметка.
    } else if (current.ready) {
      data.board={data:{generated_at:current.meta?.generatedAt,done_day:current.meta?.doneDay,items:[...current.items.values()]},
        at:utcMs(current.meta?.generatedAt),readAt:current.at};
    }
    if (shown())draw();
  }

  function later() {
    if (retry!==null) return;
    retry=setTimeout(()=>{retry=null;refresh();},BACKOFF);
  }
  /** Сводка входящих читается отдельно: медленный ответ не держит ни сцену, ни следующее обновление. */
  async function readInbox(force) {
    if (inboxRequest&&!force) return;
    inboxRequest?.abort();
    const own=inboxRequest=new AbortController();
    try {
      const d=await withDeadline(api.inbox({decision:"undecided",cards:"0"},{signal:AbortSignal.any([own.signal,AbortSignal.timeout(INBOX_WAIT)])}),INBOX_WAIT);
      if(inboxRequest!==own)return;
      data.inbox={data:{undecided:d.counts?.undecided,counts:d.counts,entries:inboxEntries(d.items)},readAt:Date.now()};
    }catch(error){
      if(inboxRequest!==own)return;
      if(error?.session){/* сессия закончилась: сцена прежняя, говорит плашка */}
      else if([401,403].includes(error?.status))delete data.inbox;
      else if(data.inbox)data.inbox.failed=true;
    }
    inboxRequest=null; settled.add("inbox");
    if(shown())draw();
  }
  async function refresh(force=false) {
    if (!shown()) return;
    if(!unsub)unsub=store.subscribe("tasks",board);
    if(!force && (busy || performance.now()-last<BACKOFF)){later();return;}
    const id=++requestRun, current=()=>id===requestRun;
    last=performance.now();busy=true; draw();
    readInbox(force);
    activeRequest?.abort();
    const controller=new AbortController();
    activeRequest=controller;
    const signal=AbortSignal.any([controller.signal, AbortSignal.timeout(WAIT)]);
    const reads=[
      ["agents",()=>api.agents(signal)],
      ["overview",overviewData],["activity",()=>api.agentActivity(signal)],
      ["finance",()=>api.financier(signal).then(r=>({available:r?.available,queue:r?.queue,alive:r?.alive,model:r?.model,daily:r?.last_daily_at,nightly:r?.last_nightly_at}))],
      ["hub",()=>hubData().then(r=>({connected:r?.connected,ok:r?.ok}))],
    ].filter(([key])=>!["finance","hub"].includes(key) || force || Date.now()-(data[key]?.readAt??0)>REREAD);
    const publish=()=>{if(current()&&shown())draw();};
    try {
      const cachedBoard=store.get("tasks");
      // Поток не сообщает о продлении аренды и не доказывает, что доска цела: раз в минуту она читается целиком,
      // сколько бы правок соседних карточек ни пришло за это время. Кнопка «Обновить» читает её сразу.
      const whole=cachedBoard.ready && (force || data.board?.failed || Date.now()-boardRead>=BOARD_REREAD);
      const started=Date.now();
      const readBoard=withDeadline(whole ? store.refresh("tasks") : store.current("tasks")).then(done=>{
        if (whole ? done===true : boardRead<0 && done.ready) boardRead=started;
      }).catch(()=>{
        if (current() && data.board) data.board.failed=true;
      }).then(()=>{if(current())settled.add("board");publish();});
      await Promise.all([readBoard,...reads.map(async ([key,read])=>{
        try {
          const value=await withDeadline(read());
          if(!current())return;
          data[key]={data:value,at:utcMs(value?.generated_at),readAt:Date.now()};
        }catch(error){
          if(!current())return;
          if(error?.session){/* сессия закончилась: сцена прежняя, говорит плашка */}
          else if([401,403].includes(error?.status))delete data[key];
          else if(data[key])data[key].failed=true;
          if(key==="activity")talked.reset();
        }finally{
          if(current())settled.add(key);
        }
        publish();
      })]);
    }finally{
      if(current()){busy=false;activeRequest=null;}
    }
  }

  const timer=setInterval(()=>{
    if(!root.isConnected){
      clearInterval(timer);clearTimeout(retry);activeRequest?.abort();inboxRequest?.abort();air.stop();unsub?.();media.removeEventListener("change",motionChanged);
    }else if(shown())refresh();
    else settle();
  },INTERVAL);
  /** Присутствие меняется чаще карточек: читаются только сессии, общая пауза между обновлениями не мешает. */
  async function presenceChanged() {
    if (!shown()) return;
    const read=async(key,load)=>{
      try {
        const value=await withDeadline(load());
        data[key]={data:value,at:utcMs(value?.generated_at),readAt:Date.now()};
      }catch{/* прежний ответ остаётся, его возраст видно на экране */}
    };
    await Promise.all([read("agents",()=>api.agents(AbortSignal.timeout(WAIT))),read("overview",overviewData)]);
    if (shown())draw();
  }
  return {root,refresh,presenceChanged};
}
