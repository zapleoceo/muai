/** Сцена Офиса: участки по ходу работы слева направо и столы исполнителей. Только рисунок, данные приходят готовыми. */
import { h } from "../dom.js";
import { icon } from "../kit.js";
import { avatar } from "../portraits.js";
import { ART, plant, stack, windowPane } from "./virtual-office-art.js";
import { desk, loadDots, STATIONS, stationName } from "./virtual-office-details.js";

const CHANNELS = [["gmail","почта"],["telegram","Telegram"],["whatsapp","WhatsApp"],["slack","Slack"],["instagram","Instagram"],
  ["voice","голос"],["voice_command","голосовые команды"],["vera","чат"],["claude","Claude"],["chatgpt","ChatGPT"],["finance","банк"]];

/** Сколько сообщений пришло за сутки по каждому каналу; пустые каналы не показаны. */
function trays(counts) {
  const live = CHANNELS.filter(([key]) => counts?.[key] > 0).sort((a, b) => counts[b[0]] - counts[a[0]]).slice(0, 5);
  return live.length ? h("span", {class:"vo-trays"}, ...live.map(([key, name]) =>
    h("span", {"data-key":key, title:`${name}: за сутки ${counts[key]}`}, h("b", {}, counts[key]), " " + name))) : null;
}

/** Участок целиком — одна кнопка: рисунок, имя, стопка с числом и одна строка пояснения. */
function station({id, count, word, state, cards = [], note, counts, model}, {open, selected}) {
  const face = STATIONS[id].face, known = count !== null && count !== undefined;
  return h("button", {type:"button", class:"vo-station", "data-key":id, "data-vo-station":id, "data-seat":id, "data-state":state,
    "aria-expanded":String(selected === id), "aria-controls":"vo-dept-detail", "aria-label":[stationName(id), known ? count : "неизвестно", word].filter(v => v !== "").join(", "),
    onclick:event => open(id, event.currentTarget)},
  h("span", {class:"vo-furniture"}, ART[id](), face ? avatar(face, model) : null, count > 0 ? stack(count) : null),
  h("span", {class:"vo-plaque"}, h("b", {}, stationName(id)), h("strong", {}, known ? String(count) : "—")),
  h("span", {class:"vo-tasks"}, ...loadDots(cards)),
  word ? h("small", {class:"vo-word"}, word) : null, note ? h("small", {class:"vo-word"}, note) : null, id === "in" ? trays(counts) : null);
}

const way = key => h("span", {class:"vo-way", "data-key":"way-" + key, "data-way":key, "aria-hidden":"true"}, icon("next", 24));

/** @param {{stations:object, people:object[], known:boolean, empty:string|null}} view @param {{open:Function, openPerson:Function, selected:string|null}} on */
export function sceneView({stations, people, known, empty}, on) {
  const at = id => station(stations[id], on);
  return [
    h("div", {class:"vo-wall", "data-key":"wall", "aria-hidden":"true"}, ...Array.from({length:6}, windowPane)),
    ...["in", "dispatch", "pm", "queue", "check", "release"].map(at),
    ...["in", "dispatch", "pm", "queue", "hall", "check"].map(way),
    h("section", {class:"vo-hall", "data-key":"hall", "aria-label":"Исполнители"},
      h("h3", {}, "Исполнители", h("strong", {}, people.length || known ? String(people.length) : "—")),
      people.length ? h("ul", {class:"vo-desks"}, ...people.map(person => desk(person, {
        selected:on.selected === "person:" + person.id, open:event => on.openPerson(person.id, event.currentTarget)}))) : null,
      empty ? h("p", {class:"vo-note"}, empty) : null),
    h("div", {class:"vo-service", "data-key":"service", role:"group", "aria-label":"Службы"},
      ...["finance", "vera", "watch"].map(at), plant()),
  ];
}
