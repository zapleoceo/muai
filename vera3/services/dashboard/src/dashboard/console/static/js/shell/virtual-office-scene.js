/** Сцена Офиса: участки по ходу работы слева направо и столы исполнителей. Только рисунок, данные приходят готовыми. */
import { h } from "../dom.js";
import { icon } from "../kit.js";
import { silhouette } from "../faces.js";
import { ART, plant, stack } from "./virtual-office-art.js";
import { cardNumbers, desk, loadDots, stationAvatar, stationName } from "./virtual-office-details.js";
import { routeSla } from "./office-route-data.js";
import { inboxList } from "./virtual-office-flow.js";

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
  return h("div", {class:"vo-place", "data-key":id, "data-place":id},h("button", {type:"button", class:"vo-station", "data-key":id, "data-vo-station":id, "data-seat":id, "data-state":state,
    "aria-expanded":String(selected === id), "aria-controls":"vo-dept-detail", "aria-label":[stationName(id), known ? count : loading ? "загружается" : "неизвестно", word].filter(v => v !== "").join(", "),
    onclick:event => open(id, event.currentTarget)},
  h("span", {class:"vo-furniture"}, ART[id](), stationAvatar(id, {model}), count > 0 ? stack(count) : null),
  h("span", {class:"vo-plaque"}, h("b", {}, stationName(id)), h("strong", {}, known ? String(count) : loading ? "" : "—")),
  // У сторожа чужие карточки: их знаки читались бы как его собственное состояние.
  h("span", {class:"vo-tasks"}, ...(id === "watch" ? [] : loadDots(cards))),
  word ? h("small", {class:"vo-word"}, word) : null, note ? h("small", {class:"vo-word"}, note) : null, id === "in" ? trays(counts) : null,
  sla ? h("small",{class:"vo-sla"},"SLA · 24 часа · "+sla.percent+" "+sla.target) : null),
  id === "watch" ? null : cardNumbers(id === "in" ? inboxList(inbox).cards : cards,openTask,routes));
}

const way = key => h("span", {class:"vo-way", "data-key":"way-" + key, "data-way":key, "aria-hidden":"true"}, icon("next", 24));

/** Заготовка стола до первого ответа: место занято, но ни имени, ни состояния ещё нет. */
const blankDesk = () => h("li", {class:"vo-blank", "aria-hidden":"true"}, h("span", {class:"portrait", "data-maker":"none"}, silhouette()), h("i", {}), h("i", {}));

/** Только свежий снимок рабочих мест подтверждает сон; отсутствие сигнала его не доказывает. */
function developmentSeats(people, sessions, on) {
  const states=new Map(sessions.map(session=>[session.id,session]));
  const groups={awake:[],sleep:[],unknown:[]};
  for(const person of people) {
    const session=states.get(person.id);
    const asleep=session?.live && session.state==="free" && session.sleeping && !person.cards.length && !person.busy;
    const group=asleep?"sleep":session?.live && session.state!=="unknown"?"awake":"unknown";
    const node=desk(person,{now:on.now,nameOf:on.nameOf,selected:on.selected==="person:"+person.id,
      openTask:on.openTask,routes:on.routes,open:event=>on.openPerson(person.id,event.currentTarget)});
    node.setAttribute("data-presence",group);
    groups[group].push(node);
  }
  const labels={awake:"На связи",sleep:"Подтверждённый сон",unknown:"Состояние неизвестно"};
  return Object.entries(groups).flatMap(([group,nodes])=>nodes.length ? [
    h("li",{class:"vo-group-title","data-key":"presence-"+group},h("h4",{},labels[group],h("strong",{},nodes.length))),
    ...nodes,
  ] : []);
}

/** @param {{stations:object, people:object[], known:boolean, loading:boolean, empty:string|null}} view @param {{open:Function, openPerson:Function, selected:string|null}} on */
export function sceneView({stations, people, known, loading, empty, inbox, sessions = []}, on) {
  const at = id => station(stations[id], {...on,inbox});
  return [
    ...["in", "dispatch", "pm", "queue", "check", "release"].map(at),
    ...["in", "dispatch", "pm", "queue", "hall", "check"].map(way),
    h("section", {class:"vo-hall", "data-key":"hall", "aria-label":"Исполнители", "aria-busy":loading ? "true" : null, "data-people":people.length},
      h("h3", {}, "Разработка", h("strong", {}, loading ? "" : people.length || known ? String(people.length) : "—")),
      loading ? h("ul", {class:"vo-desks"}, ...Array.from({length:4}, blankDesk)) : people.length ? h("ul", {class:"vo-desks"}, ...developmentSeats(people,sessions,on)) : null,
      empty ? h("p", {class:"vo-note"}, empty) : null),
    h("div", {class:"vo-service", "data-key":"service", role:"group", "aria-label":"Службы"},
      ...["finance", "vera", "watch"].map(at), plant()),
  ];
}
