/** Сцена Офиса: 17 зон на одном полотне, стадии по ходу работы и ветви рядом. Только рисунок, данные приходят готовыми. */
import { h } from "../dom.js";
import { plural } from "../ui.js";
import { symbol, gauge } from "./virtual-office-symbols.js";
import { silhouette } from "../faces.js";
import { ART, stack } from "./virtual-office-art.js";
import { cardNumbers, desk, loadDots, stationAvatar, stationName } from "./virtual-office-details.js";
import { routeSla } from "./office-route-data.js";
import { inboxList } from "./virtual-office-flow.js";
import { OWNERS, PLAIN } from "./virtual-office-zones.js";

const CHANNELS = [["gmail","почта"],["telegram","Telegram"],["whatsapp","WhatsApp"],["slack","Slack"],["instagram","Instagram"],
  ["voice","голос"],["voice_command","голосовые команды"],["vera","чат"],["claude","Claude"],["chatgpt","ChatGPT"],["finance","банк"]];

/** Сколько сообщений пришло за сутки по каждому каналу; пустые каналы не показаны. */
function trays(counts) {
  const live = CHANNELS.filter(([key]) => counts?.[key] > 0).sort((a, b) => counts[b[0]] - counts[a[0]]).slice(0, 5);
  return live.length ? h("span", {class:"vo-trays"}, ...live.map(([key, name]) =>
    h("span", {"data-key":key, title:`${name}: за сутки ${counts[key]}`}, h("b", {}, counts[key]), " " + name))) : null;
}

/** Участок целиком — одна кнопка: рисунок, имя, стопка с числом и одна строка пояснения. */
function station({id, count, word, state, cards = [], note, counts, model}, {open, openTask, selected, inbox, routes}) {
  const known = count !== null && count !== undefined, loading = state === "loading";
  const sla=id === "dispatch" ? routeSla(inbox?.sla) : null;
  return h("div", {class:"vo-place", "data-key":id, "data-place":id, "data-load":count>0?"busy":known?"idle":"unknown", "data-zone":OWNERS[id] ? id : null, "data-plain":PLAIN.has(id) ? "" : null},h("button", {type:"button", class:"vo-station", "data-key":id, "data-vo-station":id, "data-seat":id, "data-state":state,
    "aria-expanded":String(selected === id), "aria-controls":"vo-dept-detail", "aria-label":[stationName(id), known ? count : loading ? "загружается" : "неизвестно", word].filter(v => v !== "").join(", "),
    onclick:event => open(id, event.currentTarget)},
  symbol(id),
  PLAIN.has(id) ? null : h("span", {class:"vo-furniture"}, ART[id](), stationAvatar(id, {model}), count > 0 ? stack(count) : null),
  h("span", {class:"vo-plaque"}, h("b", {}, stationName(id)), gauge(count), h("strong", {}, known ? String(count) : loading ? "" : "—")),
  OWNERS[id] ? h("small", {class:"vo-owner"}, OWNERS[id]) : null,
  // У ветвей карточки держателей: их знаки читались бы как собственное состояние участка.
  h("span", {class:"vo-tasks"}, ...(["watch","hold","ask"].includes(id) ? [] : loadDots(cards))),
  word ? h("small", {class:"vo-word"}, word) : null, note ? h("small", {class:"vo-word"}, note) : null, id === "in" ? trays(counts) : null,
  sla ? h("small",{class:"vo-sla"},"SLA · 24 часа · "+sla.percent+" "+sla.target) : null),
  id === "watch" ? null : cardNumbers(id === "in" ? inboxList(inbox).cards : cards,openTask,routes));
}

/** Заготовка стола до первого ответа: место занято, но ни имени, ни состояния ещё нет. */
const blankDesk = () => h("li", {class:"vo-blank", "aria-hidden":"true"}, h("span", {class:"portrait", "data-maker":"none"}, silhouette()), h("i", {}), h("i", {}));

/** Только свежий снимок рабочих мест подтверждает сон; отсутствие сигнала его не доказывает. */
function developmentSeats(people, sessions, on) {
  const states=new Map(sessions.map(session=>[session.id,session]));
  const groups={active:[],awake:[],sleep:[],unknown:[]};
  let activeUnknown=0;
  // Длинный список занимает весь ряд, поэтому такие места идут после узких: узкие заполняют ряды парами.
  const wide=person=>person.cards.length>4;
  for(const person of [...people.filter(p=>!wide(p)),...people.filter(wide)]) {
    const session=states.get(person.id);
    const asleep=session?.live && session.state==="free" && session.sleeping && !person.cards.length && !person.busy;
    const group=asleep?"sleep":session?.live && session.state!=="unknown"?"awake":"unknown";
    const node=desk(person,{now:on.now,nameOf:on.nameOf,selected:on.selected==="person:"+person.id,
      openTask:on.openTask,routes:on.routes,open:event=>on.openPerson(person.id,event.currentTarget)});
    node.setAttribute("data-presence",group);
    if(wide(person))node.setAttribute("data-wide","");
    const compact=!person.cards.length && !person.busy && person.state!=="work";
    if(compact)node.setAttribute("data-compact","");
    else if(group==="unknown")activeUnknown++;
    groups[compact?group:"active"].push(node);
  }
  const labels={active:"Рабочие места",awake:"На связи",sleep:"Подтверждённый сон",unknown:"Состояние неизвестно"};
  // Live work and unsignalled holders share the same compact physical rows.
  // The count of unsignalled holders stays explicitly labelled, never called awake.
  const notice=activeUnknown?h("span",{class:"vo-presence-note","data-key":groups.unknown.length?"active-unknown":"presence-unknown"},
    h("h4",{},"Состояние неизвестно у ",h("strong",{},activeUnknown)," "+plural(activeUnknown,"рабочего места","рабочих мест","рабочих мест"))):null;
  return Object.entries(groups).flatMap(([group,nodes])=>nodes.length ? [
    h("li",{class:"vo-group-title","data-key":"presence-"+group},h("h4",{},labels[group],h("strong",{},nodes.length)),
      group==="active"?notice:null),
    ...nodes,
  ] : []);
}

/** @param {{stations:object, people:object[], known:boolean, loading:boolean, empty:string|null}} view @param {{open:Function, openPerson:Function, selected:string|null}} on */
export function sceneView({stations, people, known, loading, empty, inbox, sessions = []}, on) {
  const at = ids => ids.filter(id => stations[id]).map(id => station(stations[id], {...on,inbox}));
  // Порядок внутри каждой колонки следует маршруту и остаётся постоянным.
  const hall=h("section", {class:"vo-hall", "data-key":"hall", "data-zone":"dev", "aria-label":"Исполнители", "aria-busy":loading ? "true" : null, "data-people":people.length},
    h("h3", {}, symbol("dev"), "Разработка", h("strong", {}, loading ? "" : people.length || known ? String(people.length) : "—"), h("small", {class:"vo-owner"}, OWNERS.dev)),
    loading ? h("ul", {class:"vo-desks"}, ...Array.from({length:4}, blankDesk)) : people.length ? h("ul", {class:"vo-desks"}, ...developmentSeats(people,sessions,on)) : null,
    empty ? h("p", {class:"vo-note"}, empty) : null);
  const service=h("div", {class:"vo-service", "data-key":"service", "data-zone":"special", role:"group", "aria-label":"Службы"},
    h("h3", {}, symbol("special"), "Службы и Студия", h("small", {class:"vo-owner"}, OWNERS.special)), ...at(["finance", "vera"]));
  const column=(name,...children)=>h("section",{class:"vo-column vo-"+name,"data-key":"column-"+name},...children);
  // Independent column heights: a tall room no longer stretches the neighbouring release stages.
  return [
    column("top",...at(["in","dispatch","pm"])),
    column("left",...at(["ask","watch"]),hall,...at(["out"])),
    column("mid",...at(["queue","offer","check","ci","release","deploy","done"])),
    column("right",...at(["hold"]),service,...at(["full"])),
  ];
}
