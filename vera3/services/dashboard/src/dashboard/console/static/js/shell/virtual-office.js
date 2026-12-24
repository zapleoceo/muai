/** Рабочий стол: кто чем занят в Офисе — отделы, участники и подтверждённые передачи. Только чтение. */
import { api } from "../api.js";
import { AREAS, loadArea, saveArea } from "../area.js";
import { fill, h } from "../dom.js";
import { svg } from "../kit.js";
import { patchChildren } from "../patch.js";
import { avatar, claimPortraits } from "../portraits.js";
import { hubData, overviewData, store } from "../store.js";
import { cardKey, utcMs } from "../views/agents-now-model.js";
import { identity } from "../views/agents-participants.js";
import { agentCards, cardLoad, dataState, keysOf, mapData, permitsOfficeSource, routeTracker } from "./virtual-office-model.js";
import { cardsPanel } from "./virtual-office-cards.js";
import { actorLabel, chart, loadDots, personFacts, personRow, toolOf, ZONE_FACE, zoneFacts, zoneName }
  from "./virtual-office-details.js";
import { ago, brief, doubtOf, handoffs, mainCard, officePeople, pulse as activityOf, roleCalls, stateOf } from "./virtual-office-people.js";
import { closedCards, FLOW, flowCards, inboxEntries, inboxList } from "./virtual-office-flow.js";

// Источник старше двух минут считается неизвестным, поэтому перечитывается раньше.
const WAIT = 12_000, INTERVAL = 30_000, BACKOFF = 5_500, REREAD = 60_000;
const fmt = new Intl.DateTimeFormat("ru-RU",{dateStyle:"short",timeStyle:"medium"});
const short = new Intl.DateTimeFormat("ru-RU",{day:"2-digit",month:"2-digit",hour:"2-digit",minute:"2-digit"});
const when = value => Number.isFinite(value) ? fmt.format(value) : "время неизвестно";
const STATUS = {fresh:"обновлено", stale:"данные устарели", unknown:"нет данных"};
// Порядок потока: от входящего до закрытия. Каждое число открывает свой список.
const METRICS = Object.entries(FLOW).map(([key,{label}])=>[key,label]);
const QUIET_AT_ZERO = new Set(["inbox","new","wait","problems"]);
// Агенты стоят по кругу: линии передач — прямые хорды и не проходят через других агентов.
const ZONES = {
  owner:{open:["office","tasks",{group:"me"}],x:50,y:10},
  dispatch:{open:["office","inbox"],x:74.7,y:16.9},
  pm:{open:["office","agents-now"],x:89.9,y:31},
  dev:{open:["office","tasks"],x:89.9,y:59},
  otk:{open:["team","agents-live",{agent:"otk",routeKey:"agents-live"}],x:74.7,y:79},
  finance:{open:["finance","finance"],x:50,y:82},
  vera:{open:["vera","sources"],x:25.3,y:79},
  watch:{open:["office","agents-now"],x:10.1,y:59},
  duet:{open:["team","agents-live"],x:10.1,y:31},
  dot:{open:["team","agents-live"],x:25.3,y:16.9},
};
const DEPARTMENTS = ["dispatch","pm","finance","otk","dev","vera"];
const count = value => Number.isInteger(value) && value >= 0 ? value : null;
const PRINCIPAL = {dot:["dot"],duet:["claude-duet","duet"]};
// Адрес роли на странице «Карта связей»: паспорт и настройки живут только там.
const PASSPORT = {dispatch:"dispatcher", pm:"pm", dev:"developer", otk:"otk", finance:"finance", vera:"coordinator"};
const PERSON = "person:";
const SOURCE = {board:"Задачи", inbox:"Входящие", agents:"Пульс", finance:"Очередь личного финансиста", hub:"Сводка Хаба"};
const UNKNOWN = "неизвестно";
const number = n => n == null ? "—" : String(n);
const segment = (a,b) => `M${ZONES[a].x} ${ZONES[a].y} L${ZONES[b].x} ${ZONES[b].y}`;
const NO_BOARD = "Неизвестно: доска задач сейчас недоступна.";
const control = (label,key,fn) => h("button",{type:"button",class:"plain vo-control","data-vo-control":key,onclick:fn},label);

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

/** Кольцо вокруг портрета и числа под именем — доли реальных карточек. */
function drawLoad({node,tasks},cards) {
  const load=cardLoad(cards), share=n=>100*n/(cards.length||1)+"%";
  node.toggleAttribute("data-loaded",cards.length>0);
  node.style.setProperty("--work",share(load.work));
  node.style.setProperty("--calm",share(load.work+load.waiting));
  fill(tasks,...loadDots(cards));
}

export function virtualOffice(ctx,visible) {
  const root=h("section",{class:"vo-office","aria-label":"Виртуальный офис"});
  const content=h("div",{id:"vo-content",class:"vo-content"});
  const metrics=h("p",{class:"vo-metrics","aria-label":"Сводка по текущей области"});
  const filtered=h("button",{type:"button",class:"plain vo-control vo-scope",hidden:true,onclick:()=>saveArea("all")});
  const status=h("p",{class:"vo-times"});
  const feed=h("ol",{class:"vo-feed","aria-label":"Недавние передачи между агентами"});
  const feedInfo=h("p",{class:"vo-feed-info"});
  const routeInfo=h("p",{class:"vo-route-info","aria-live":"polite"});
  const legend=h("p",{class:"vo-legend"},h("i",{"data-s":"work"}),"в работе ",h("i",{"data-s":"waiting"}),"ждёт ",
    h("i",{"data-s":"stuck"}),"проблема",h("span",{class:"vo-legend-lines"}," · линии: передачи за час по карточкам доски, пунктир — приёма с номером нет"));
  const panel=cardsPanel({area:()=>area,close:()=>select(null),openTask:(room,id)=>ctx.task(room,id),changed:()=>renderPanel(Date.now())});
  const hops=h("div",{class:"vo-hops"});
  const roster=h("ul",{class:"vo-people","aria-label":"Кто чем занят"}), rosterInfo=h("p",{class:"vo-note"});
  const route=drawing(), tracker=routeTracker(), media=matchMedia("(prefers-reduced-motion: reduce)");
  const cells={}, nodes={};
  const closed=closedCards(()=>renderPanel(Date.now()));
  let selected=null, returnTo=null, known=new Set();
  const facts={}, held={};
  let people=[], calls={}, events=[], moved=[], lastSeen=null;
  let area=loadArea(), data={}, state, requestRun=0, busy=false, last=-Infinity, activeRequest=null,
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
    // Клавиатурой открывает имя, портрет — та же цель для мыши и касания.
    const face=h("button",{type:"button",class:"vo-agent","data-vo-zone":id,tabIndex:-1,"aria-hidden":"true",
      onclick:()=>select(id,name)},avatar(ZONE_FACE[id]));
    const name=h("button",{type:"button",class:"vo-open","data-vo-open":id==="dispatch"?"inbox":id==="dev"?"tasks":id,
      "data-vo-dept-open":id,"aria-controls":panel.root.id,"aria-expanded":"false",onclick:()=>select(id,name)},zoneName(id));
    const value=["dot","duet"].includes(id)?null:h("strong",{},"—");
    const tasks=h("span",{class:"vo-tasks"});
    const doing=h("span",{class:"vo-doing"}), tool=h("small",{class:"vo-tool"}), state=h("small",{class:"vo-state"});
    const node=h("div",{class:"vo-node","data-vo-room":id,"data-vo-department":dept?id:null,"data-state":"unknown"},
      face,h("span",{class:"vo-label"},name,value),h("span",{class:"vo-line"},state,tasks),doing,tool);
    node.style.setProperty("--x",zone.x+"%");
    node.style.setProperty("--y",zone.y+"%");
    nodes[id]={node,name,value,tasks,doing,tool,state};
  }
  const plan=h("div",{class:"vo-plan",role:"group","aria-label":"Агенты Офиса"},route.routes,
    ...Object.values(nodes).map(n=>n.node),hops);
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
  content.append(metrics,h("div",{class:"vo-body"},h("div",{class:"vo-floor"},plan,legend,
    h("h3",{},"Кто чем занят"),rosterInfo,roster),
    h("aside",{class:"vo-side"},panel.root,h("h3",{},"Передачи"),feedInfo,feed,routeInfo)),status);
  root.append(h("header",{class:"vo-head"},h("div",{},h("h2",{},"Виртуальный офис"),filtered),
    h("div",{class:"vo-controls"},reread,collapse)),content);
  const resized=new ResizeObserver(()=>placeHops());
  resized.observe(plan);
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

  const sourceState=(key,now=Date.now())=>permitsOfficeSource(key,area)?dataState(key,data[key],now):"unknown";
  /** Устаревший, неполный или сорванный ответ не показывается как действующий. */
  const safeData=key=>sourceState(key)==="fresh"?data[key].data:undefined;
  const shown=()=>root.isConnected&&!content.hidden&&visible();

  function cardMetric(n,label) { return `${label}: ${n ?? UNKNOWN}`; }
  function note(id) {
    const m=state?.metrics ?? {};
    if (id==="dispatch") {
      if (area==="work")return cardMetric(m.inbox,"Входящих без решения");
      const d=safeData("agents")?.dispatcher;
      return !d?.available ? "Пульс неизвестен" : d.alive === true ? "Связь подтверждена"
        : d.alive === false ? "Нет свежего пульса" : "Нет отметки пульса";
    }
    if (id==="pm")return cardMetric(m.new,"Без исполнителя");
    if (id==="owner")return cardMetric(m.owner,"Карточек с вопросом");
    if (id==="watch")return cardMetric(m.problems,"Проблемных · по области");
    if (["dev","vera"].includes(id))return null;
    if (id==="otk"||id==="finance") {
      if (area==="work")return "Нет статуса по рабочей области";
      const service=safeData("agents")?.managed?.find(s=>s.id===id);
      return service?.enabled===false?"Выключено":null;
    }
    const regs=safeData("overview")?.registrations;
    if (!Array.isArray(regs))return area==="work"?"Реестр недоступен для области":"Реестр: "+UNKNOWN;
    const live=members(id).filter(p=>p.alive).length;
    return live?`На связи: ${live}`:regs.some(r=>PRINCIPAL[id].includes(r.principal))?"Нет свежего сигнала":"Нет регистрации";
  }

  /** Линии только по журналу: известны оба участника, карточка в текущей области, событие не старше часа. */
  function drawLinks(now) {
    const pairs=handoffs(moved??[],now);
    fill(route.links,...pairs.map(({from,to,done})=>
      svg("path",{class:"vo-link",d:segment(from,to),"data-from":from,"data-to":to,"data-done":String(done>0),"stroke-width":String(Math.min(1+done*.5,3))})));
    patchChildren(hops,pairs.map(({from,to,done,offered,loose,last})=>{
      const rest=[offered&&"предложено "+offered,loose&&"без номера "+loose].filter(Boolean);
      const text=`${zoneName(from)} → ${zoneName(to)}: за час по карточкам доски ${["передано "+done,...rest].join(", ")}. Последняя запись: ${last.title}`;
      return h("button",{type:"button",class:"vo-hop","data-key":from+">"+to,"data-from":from,"data-to":to,title:text,"aria-label":text,
        onclick:()=>ctx.task(last.room,last.task_id)},h("i",{},"→"),done?h("b",{},done):null,
        rest.length?h("small",{},rest.join(" · ")):null);
    }),true);
    placeHops();
    const talking=new Set(pairs.flatMap(({from,to})=>[from,to]));
    for (const [id,{node}] of Object.entries(nodes)) node.toggleAttribute("data-talking",talking.has(id));
  }

  /** Метка передачи стоит на своей линии ближе к отправителю, но не поверх подписи или другой метки. */
  function placeHops() {
    const box=plan.getBoundingClientRect();
    if (!hops.childElementCount || !box.width) return;
    const busy=Object.values(nodes).flatMap(({node})=>[...node.children]).map(el=>el.getBoundingClientRect()).filter(r=>r.width);
    for (const hop of hops.children) {
      const a=ZONES[hop.dataset.from], b=ZONES[hop.dataset.to];
      hop.firstChild.style.rotate=Math.atan2((b.y-a.y)*box.height,(b.x-a.x)*box.width)+"rad";
      const {width:w,height:tall}=hop.getBoundingClientRect();
      const at=[.4,.32,.48,.26,.56,.64,.7].map(t=>{
        const x=Math.min(box.left+box.width*(a.x+(b.x-a.x)*t)/100-w/2,box.right-w), y=box.top+box.height*(a.y+(b.y-a.y)*t)/100-tall/2;
        return {left:x,top:y,right:x+w,bottom:y+tall};
      }).find(r=>busy.every(o=>r.right<=o.left||o.right<=r.left||r.bottom<=o.top||o.bottom<=r.top));
      // Свободного места нет: передача остаётся линией и строкой списка.
      hop.style.visibility=at?"":"hidden";
      if (!at) continue;
      hop.style.left=at.left-box.left+"px"; hop.style.top=at.top-box.top+"px";
      busy.push(at);
    }
  }

  function draw() {
    const now=Date.now();
    state=mapData(safeData("board"),safeData("inbox"),area);
    root.dataset.voScope=area;
    for (const [id,{name}] of Object.entries(nodes)) {
      name.setAttribute("aria-expanded",String(selected===id));
    }
    // Закрытая карточка уходит с доски раньше, чем приходит её последнее событие.
    for (const key of keysOf(state.scoped)) known.add(key);
    const scope=known;
    filtered.hidden=area==="all";
    filtered.textContent="Только «"+AREAS.find(([id])=>id===area)[1]+"» · показать всё";
    for (const [id,{el,strong}] of Object.entries(cells)) {
      const from=id==="inbox"?"inbox":"board";
      const known=state.metrics[id]!==null, source=sourceState(from,now);
      el.dataset.state=!known&&source==="fresh"?"unknown":source;
      el.toggleAttribute("data-quiet",QUIET_AT_ZERO.has(id)&&el.dataset.state==="fresh"&&state.metrics[id]===0);
      el.title=STATUS[el.dataset.state]; strong.textContent=known?String(state.metrics[id]):UNKNOWN;
    }
    const readable=safeData("activity")&&state.scoped;
    const journal=list=>readable?safeData("activity")[list].filter(e=>e.id && e.at && utcMs(e.at)!==null &&
      scope.has(cardKey(e.room,e.task_id))):null;
    events=journal("items"); moved=journal("handoffs");
    drawAgents(now);
    drawLinks(now);
    const recent=(events??[]).slice(0,6);
    feedInfo.textContent=area==="work"?"Журнал передач относится к личной области.":!readable?"Передачи: "+UNKNOWN+"."
      : recent.length?"":"Передач в этой области нет.";
    patchChildren(feed,recent.map(e=>{
      return h("li",{"data-key":e.id},h("button",{type:"button",onclick:()=>ctx.task(e.room,e.task_id)},
        h("span",{},e.target?actorLabel(e.source)+" → "+actorLabel(e.target):actorLabel(e.source)+" · "+(e.label||"событие")),
        h("small",{},[brief(e.title,8),doubtOf(e)].filter(Boolean).join(" · ")),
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

  /** Общая свежесть сведений о сессиях: самый слабый из трёх источников. */
  function peopleSources(now) {
    const states=["board","agents","overview"].map(k=>sourceState(k,now));
    return ["unknown","stale"].find(s=>states.includes(s))??"fresh";
  }

  function drawAgents(now) {
    const sources=peopleSources(now), overview=safeData("overview");
    people=officePeople({board:state.scoped,agents:safeData("agents"),overview},{now,sources,events:events??[]});
    claimPortraits(people.map(p=>p.face));
    // Ответ реестра меняет строку держателя на строку сессии: участник тот же, панель остаётся на нём.
    if (selected?.startsWith(PERSON) && lastSeen && !people.some(p=>PERSON+p.id===selected)) {
      const same=people.find(p=>identity(p.actor)===identity(lastSeen.actor));
      if (same) selected=PERSON+same.id;
    }
    calls=roleCalls(overview);
    for (const [id,n] of Object.entries(nodes)) {
      const cards=held[id]=PRINCIPAL[id]&&area==="work"?[]:agentCards(state.scoped,id,now);
      const fact=facts[id]=factOf(id);
      const metric=fact?fact.metric:["owner","watch"].includes(id)?state.scoped&&cards.length:cards.length||null;
      n.node.dataset.state=metric===null?"unknown":sourceState(fact?.from??"board",now);
      if (n.value) n.value.textContent=number(metric);
      drawLoad(n,cards);
      const view=zoneView(id,cards,sources,now);
      n.node.dataset.is=view.state;
      n.state.textContent=view.word;
      n.doing.textContent=view.doing; n.doing.title=cards.length?mainCard(cards).title||"":view.doing;
      n.tool.textContent=n.tool.title=view.tool;
    }
    patchChildren(roster,people.map(row),true);
    const missing=area!=="work"&&sources!=="fresh"?"Сессии: "+STATUS[sources]+". ":"";
    rosterInfo.textContent=missing+(area==="work"?"Показаны держатели рабочих карточек. Реестр сессий относится к личной области."
      :people.length||sources!=="fresh"?"":"Сейчас никого нет на связи.");
    rosterInfo.hidden=!rosterInfo.textContent;
    renderPanel(now);
  }

  const row=person=>personRow(person,{area,now:Date.now(),selected:selected===PERSON+person.id,
    open:event=>select(PERSON+person.id,event.currentTarget)});
  const members=id=>people.filter(p=>p.zone===id);

  /** Отдел одной строкой: своя карточка, иначе участник, иначе последнее обращение роли к модели. */
  function zoneView(id,cards,sources,now) {
    const own=members(id), call=calls[id], main=cards.length?mainCard(cards):null;
    const lead=main?own.find(p=>p.cards.some(c=>c.id===main.id&&c.room===main.room)):own[0];
    const tool=lead?toolOf(lead,area):id==="dispatch"&&area!=="work"?safeData("agents")?.dispatcher?.model_served??""
      :call?.model??"";
    if (main) return {...stateOf({cards}),doing:brief(main.title),tool:["owner","watch"].includes(id)?"":tool};
    if (["owner","watch"].includes(id)) {
      const board=sourceState("board",now);
      return {...(board==="fresh"?{state:"free",word:id==="owner"?"вопросов нет":"проблем нет"}:stateOf({sources:board})),doing:"",tool:""};
    }
    if (lead) return {state:lead.state,word:lead.word,doing:"",tool};
    const d=id==="dispatch"&&area!=="work"&&safeData("agents")?.dispatcher;
    if (d?.available) {
      return {...(d.alive===true?{state:"free",word:"на связи"}
        :d.alive===false?{state:"stuck",word:"нет пульса"}:stateOf({sources:"unknown"})),
      doing:d.queue?"В очереди "+d.queue:"",tool};
    }
    if (call) return {state:call.failed?"stuck":"waiting",word:ago(call.at,now),doing:call.title,tool};
    return {...stateOf({sources:"unknown"}),doing:"",tool:""};
  }

  function select(id,trigger=null) {
    if (selected===id && trigger) id=null;
    selected=id;
    if(trigger)returnTo=trigger;
    for (const [key,{name}] of Object.entries(nodes)) name.setAttribute("aria-expanded",String(key===id));
    for (const [key,{el}] of Object.entries(cells)) el.setAttribute("aria-expanded",String(key===id));
    for (const el of roster.querySelectorAll(".vo-person")) el.setAttribute("aria-expanded",String(PERSON+el.dataset.voPerson===id));
    closed.reset();
    if(!id){panel.hide();returnTo?.focus();return;}
    panel.hide();
    lastSeen=null;
    if(id==="closed")closed.load(area);
    renderPanel(Date.now());
    panel.focus();
    panel.root.scrollIntoView({block:innerWidth<=1080?"start":"nearest",behavior:reduced()?"instant":"smooth"});
  }

  function renderPanel(now) {
    if(!selected)return;
    if(FLOW[selected]){renderFlow(selected,now);return;}
    if(selected.startsWith(PERSON)){renderPerson(now);return;}
    const id=selected, fact=facts[id], from=fact?.from??"board", record=permitsOfficeSource(from,area)?data[from]:null;
    panel.show(id,{
      title:zoneName(id), portrait:avatar(ZONE_FACE[id]), word:nodes[id].state.textContent, chart:chart(activityOf(calls[id]?.points,now)),
      facts:zoneFacts(id,{area,call:calls[id],dispatcher:id==="dispatch"&&safeData("agents")?.dispatcher,people:members(id),note:note(id)}),
      people:members(id).map(row), passport:passportOf(id), fact:fact?.text, cards:held[id]??[],
      empty:!state?.scoped?NO_BOARD:id==="owner"?"Вопросов к владельцу нет.":id==="watch"?"Проблемных карточек нет."
        :"Карточек в работе сейчас нет.",
      source:SOURCE[from]+" · "+(record?when(record.at??record.readAt):"время неизвестно")+" · "+STATUS[sourceState(from,now)],
      window:!!destination(id), jump:()=>jump(id),
    });
  }

  /** Один адрес паспорта: страница «Карта связей». В «Работе» она не ограничена областью и не открывается. */
  function passportOf(id) {
    if (area==="work") return null;
    const own=members(id), target=PASSPORT[id]?{agent:PASSPORT[id]}:own.length===1?own[0].link:null;
    return target&&(()=>openPassport(target));
  }
  const openPassport=target=>ctx.open("team","agents-live",{...target,routeKey:"agents-live"});

  function renderPerson(now) {
    const person=lastSeen=people.find(p=>PERSON+p.id===selected)??(lastSeen&&{...lastSeen,cards:[],gone:true});
    if(!person){select(null);return;}
    const sources=peopleSources(now), lost=person.gone&&sources!=="fresh";
    panel.show(selected,{
      title:person.name, portrait:avatar(person.face,person.name), word:lost?UNKNOWN:person.gone?"не на связи":person.word, chart:person.gone?null:chart(person.activity),
      facts:person.gone?[]:personFacts(person,{area,now,events:moved}), cards:person.cards,
      empty:lost?"Неизвестно: сведения об участнике сейчас недоступны.":person.gone?"Участник больше не на связи и карточек не держит.":!state?.scoped?NO_BOARD:"Карточек в этой области нет.",
      source:"Задачи: "+STATUS[sourceState("board",now)]+(area==="work"?"":" · сессии: "+STATUS[sources]),
      passport:area!=="work"&&person.link?()=>openPassport(person.link):null,
    });
  }

  function renderFlow(id,now) {
    const {title,group}=FLOW[id], from=id==="inbox"?"inbox":"board", record=data[from];
    const list=id==="closed"?closed.view(area):id==="inbox"?inboxList(safeData("inbox")):{cards:flowCards(state?.scoped,id),
      empty:state?.scoped?"Таких карточек сейчас нет.":NO_BOARD};
    const source=SOURCE[from]+" · "+(record?when(record.at??record.readAt):"время неизвестно")+" · "+STATUS[sourceState(from,now)];
    panel.show(id,{source,...list,title,search:true,...(from==="inbox"
      ?{window:!!destination("dispatch"),jump:()=>jump("dispatch")}
      :{window:true,jump:()=>ctx.open("office","tasks",{area,...(group&&{group})})})});
  }

  function board(current) {
    if (current.error) {
      if ([401,403].includes(current.error.status)) {
        delete data.board;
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
      (!["finance","hub"].includes(key) || force || Date.now()-(data[key]?.readAt??0)>REREAD));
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
      const doubt=doubtOf(recent);
      routeInfo.textContent=`${when(recent.ms)} · ${zoneName(recent.from)} `+(recent.to?`→ ${zoneName(recent.to)}`:`· ${recent.label}`)
        +(doubt&&" · "+doubt);
      if(recent.to)animate(segment(recent.from,recent.to),doubt?"unconfirmed":"confirmed");
      else pulse(recent.from);
    }
    try {
      const cachedBoard=store.get("tasks");
      const checkedAt=data.board?.at??data.board?.readAt??0;
      // A quiet event stream is not proof that the task board was refreshed. Reuse the store,
      // with a bounded revalidation when idle; an explicit refresh checks the board as well.
      const verifyBoard=cachedBoard.ready && (force || data.board?.failed || Date.now()-checkedAt>REREAD)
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
      clearInterval(timer);clearTimeout(retry);activeRequest?.abort();clearRoute();unsub?.();resized.disconnect();media.removeEventListener("change",motionChanged);
    }else if(shown())refresh();
    else tracker.reset();
  },INTERVAL);
  /** Присутствие меняется чаще карточек: читаются только сессии, общая пауза между обновлениями не мешает. */
  async function presenceChanged() {
    if (!shown() || area==="work") return;
    const read=async(key,load)=>{
      try {
        const value=await withDeadline(load());
        if(permitsOfficeSource(key,area))data[key]={data:value,at:utcMs(value?.generated_at),readAt:Date.now()};
      }catch{/* прежний ответ остаётся, его возраст видно на экране */}
    };
    await Promise.all([read("agents",()=>api.agents(AbortSignal.timeout(WAIT))),read("overview",overviewData)]);
    if (shown())draw();
  }
  return {root,refresh,presenceChanged,areaChanged:()=>refresh(true)};
}
