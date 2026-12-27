/** Общая схема рабочего стола и карты связей. Стрелки маршрута не означают случившуюся передачу. */
import { identity } from "../views/agents-participants.js";
import { h } from "../dom.js";
import { utcMs, when } from "../format.js";
import { icon } from "../kit.js";
import { patchChildren } from "../patch.js";
import { executorName } from "../ui.js";
import { brief } from "./virtual-office-people.js";
import { routeGroups, routeSla, routeState, responsible } from "./office-route-data.js";
import { sayEvent } from "./virtual-office-words.js";
import { stationOf } from "./virtual-office-model.js";

const labels={work:"В работе",wait:"Ждут",problem:"Проблемы"};
const span=(cls,...content)=>h("span",{class:"or-"+cls},...content);
const small=text=>h("small",{},text);
const number=n=>Number.isInteger(n)&&n>=0?String(n):"—";
const face=(id,name)=>h("span",{class:"or-face","data-face":id,"aria-hidden":"true"},name.slice(0,1),
  h("img",{"data-local":id,alt:"",loading:"lazy",onerror:event=>{event.target.hidden=true;},
    src:"library/avatars/office-v10-"+id+".webp"}));
const dot=(id,text)=>h("span",{"data-tone":id},h("i",{}),text);
const title=(label,n)=>span("title",h("b",{},label),h("strong",{},number(n)));
const names={send:"Исходящие",development:"Разработка",finance:"Финансы",check:"ОТК",questions:"Эскалация",queue:"Без исполнителя",waiting:"Ждут"};
const waitingHint="Карточки в колонке «Ждут», включая вопросы владельцу. Паузы отдельно.";

function load(items) {
  if (!items) return small("—");
  const parts=Object.entries(labels).map(([id,label])=>({id,label,n:items.filter(i=>routeState(i)===id).length}));
  return span("load",span("meter",...parts.filter(p=>p.n).map(p=>{
    const segment=h("i",{"data-tone":p.id});
    segment.style.flex=String(p.n);
    segment.renderKey=p.id+":"+p.n;
    return segment;
  })),
    span("counts",...parts.map(p=>h("span",{"data-tone":p.id,title:p.label,"aria-label":p.label+" "+p.n},h("i",{}),String(p.n)))));
}

const actorKey=a=>a.reference||JSON.stringify([a.agent,a.session]);
function team(items) {
  const people=new Map();
  for (const item of items??[]) {
    if (!item.public_route) continue;
    const a=item.holder;
    if (!a) continue;
    const name=responsible(item), key=actorKey(a);
    const id=/astra|астра/i.test(name)?"astra":a.agent==="dot"?"dot":["duet","claude-duet"].includes(a.agent)?"duet":"dev";
    if (!people.has(key)) people.set(key,{id,name,key,actor:identity(a),ref:a.reference});
  }
  return [...people.values()];
}

/** Переход только по подтверждённой передаче. Концы неизвестной связи не достраиваем. */
function travel(root,event) {
  function endpoint(actor) {
    const station=stationOf(actor);
    if (station) return root.querySelector(".or-"+station);
    if (!actor.reference && !actor.session) return;
    const matches=[...root.querySelectorAll(".or-team [data-actor]")].filter(node=>
      actor.reference?node.dataset.ref===actor.reference:node.dataset.actor===identity(actor));
    return matches.length===1?matches[0]:null;
  }
  const from=endpoint(event.source), to=endpoint(event.target);
  if (!from || !to || from===to) return;
  const scene=root.querySelector(".or-grid"), here=scene.getBoundingClientRect();
  const a=from.getBoundingClientRect(), b=to.getBoundingClientRect();
  const x=a.x+a.width/2, y=a.y+a.height/2, dx=b.x+b.width/2-x, dy=b.y+b.height/2-y;
  const mark=span("flight",icon("tasks",16));
  mark.style.left=x-here.x+"px";
  mark.style.top=y-here.y+"px";
  scene.append(mark);
  const flight=mark.animate([{transform:"translate(0,0)"},{transform:"translate("+dx/2+"px,"+(dy/2-32)+"px)"},
    {transform:"translate("+dx+"px,"+dy+"px)"}],{duration:1450,easing:"ease-in-out"});
  flight.onfinish=flight.oncancel=()=>mark.remove();
}

function currentEvent(activity,board) {
  const list=activity?.transfers??[];
  return list.find(e=>e.public_route&&["handoff_accept","offer_accepted"].includes(e.kind)&&e.source&&e.target&&utcMs(e.at)!==null&&
    board?.items?.some(i=>i.public_route?.room===e.public_route.room&&i.public_route.task_id===e.public_route.task_id));
}

export function officeRoute({jump,task}) {
  let selected=null, person, data, last, limit=8;
  const root=h("div",{class:"or-live","data-key":"office-live","data-draft":"",role:"region","aria-label":"Маршруты Офиса"});
  function toggle(id,worker=null) {
    selected=selected===id && person?.key===worker?.key?null:id;
    person=selected?worker:null;
    limit=8;
    draw();
  }
  function draw() {
    const {board,inbox,activity,finance,nameOf=executorName}=data;
    const groups=routeGroups(board), sla=routeSla(inbox?.sla), people=team(groups?.dev), e=currentEvent(activity,board);
    const act=(k,fn,...parts)=>h("button",{type:"button",class:"or-"+k,"data-key":k,
      "aria-expanded":names[k]?String(selected===k):null,
      title:k==="waiting"?waitingHint:null,"aria-description":k==="waiting"?waitingHint:null,onclick:fn},...parts);
    const place=(id,...content)=>act(id,()=>names[id]?toggle(id):jump(id),...content);
    const member=(p)=>h("span",{title:p.name,"data-actor":p.actor,"data-ref":p.ref},face(p.id,p.name),small(p.name));
    const question=groups?.questions[0];
    const header=span("bar",...Object.entries(labels).map(([id,label])=>id==="wait" && groups
      ? place("waiting",dot(id,names.waiting+" · "+groups.waiting.length)) : dot(id,label)),
      question&&place("questions","Эскалация · ",question.question_with||"Владелец",
        groups.questions.length>1?" +"+(groups.questions.length-1):""));
    const financeInfo=finance?.available===true?"В очереди финансиста · "+number(finance.queue):"";
    const scene=h("div",{class:"or-grid"},
      place("in",span("icon",icon("jobs",28)),h("b",{},"Входящие"),h("strong",{},number(inbox?.pending)+(inbox?.more && Number.isInteger(inbox.pending)?"+": "")),small("к разбору"),
        small("Ждут решения: "+number(inbox?.waiting)+(inbox?.more && Number.isInteger(inbox.waiting)?"+":""))),
      place("dispatch",face("dispatch","Д"),h("b",{},"Диспетчер"),span("sla",small("SLA · 24 часа"),h("strong",{},sla.percent),small(sla.target))),
      h("div",{class:"or-development"},
        act("dev",()=>toggle("development"),title("Разработка",groups?.development.length),load(groups?.development)),
        span("team",act("pm",()=>jump("pm"),member({id:"pm",name:"PM"})),
          ...people.slice(0,3).map((p,i)=>act("worker"+i,()=>toggle("development",p),member(p))),
          !people.length&&small(groups?"Нет назначений":"—"))),
      place("check",title("ОТК",groups?.check.length),face("check","ОТК"),load(groups?.check)),
      place("finance",face("finance","Ф"),span("finance-info",title("Финансы",groups?.finance.length),
        load(groups?.finance),financeInfo&&small(financeInfo))),
      place("send",face("send","С"),h("b",{},"Агент связи"),small(groups?.send.length?"Исходящие · "+groups.send.length:"Исходящие")),
      place("vera",face("vera","В"),h("b",{},"Агент памяти"),span("book",icon("vera",22),"Вера")),
      place("release",span("icon",icon("check",28)),h("b",{},"Готово"),h("strong",{},number(board?.done_day?.all)),small("за сутки")),
      span("branches",span("discard","↳ Мусор"),span("record","↳ Только запись → Вера")));
    const latest=e&&h("button",{type:"button",class:"or-last","data-key":"event-"+e.id,
      onclick:()=>task(e.public_route.room,e.public_route.task_id)},
      small(when(e.at)),h("b",{},sayEvent(e,nameOf)),span("subject",brief(e.public_route.title,8)));
    const rows=groups?.[selected]?.filter(i=>i.public_route);
    const detail=selected&&list(person?rows?.filter(i=>i.holder && actorKey(i.holder)===person.key):rows);
    patchChildren(root,[header,h("div",{class:"or-scroll"},scene),latest,detail].filter(Boolean),true);
    if (e && last!==undefined && last!==e.id && !matchMedia("(prefers-reduced-motion: reduce)").matches) {
      if (Date.now()-utcMs(e.at)<90000 && !document.hidden && root.getClientRects().length) travel(root,e);
      root.querySelector(".or-last")?.animate([{backgroundColor:"#276e79"},{backgroundColor:"transparent"}],1800);
    }
    if (Array.isArray(activity?.transfers)) last=e?.id??null;
  }
  function list(items) {
    const open=()=>jump(selected);
    return h("section",{class:"or-list","data-key":"items-"+selected},
      h("div",{},h("b",{},person?.name||names[selected]),!["questions","send","waiting"].includes(selected)&&h("button",{type:"button",onclick:open},"Открыть раздел ↗"),
        h("button",{type:"button",onclick:()=>toggle(null)},"Закрыть")),
      !items?.length&&small(items?selected==="send"?"На доске нет назначенных исходящих":"Нет открытых карточек для общей карты":"Доска недоступна"),
      ...(items??[]).slice(0,limit).map(i=>h("button",{type:"button","data-key":JSON.stringify([i.public_route.room,i.public_route.task_id]),
        onclick:()=>task(i.public_route.room,i.public_route.task_id)},dot(routeState(i),labels[routeState(i)]),
        h("b",{},responsible(i)),span("subject",i.public_route.title),
        small(i.question_with||i.board_action?.condition||i.state_label))),
      items?.length>limit&&h("button",{type:"button",onclick:()=>{limit+=12;draw();}},"Показать ещё"));
  }
  return {root,update(value){data=value;draw();}};
}
