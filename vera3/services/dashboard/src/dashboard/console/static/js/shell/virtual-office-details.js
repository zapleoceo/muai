/** Как участник выглядит в списке и в правой панели. Неизвестное названо словами, а не пустым местом. */
import { h } from "../dom.js";
import { duration, when } from "../format.js";
import { svg } from "../kit.js";
import { AGENTS, avatar } from "../portraits.js";
import { actorName, agentName, plural } from "../ui.js";
import { utcMs } from "../views/agents-now-model.js";
import { cardLoad, zoneOf } from "./virtual-office-model.js";
import { ago, brief, eventText, exchanged, mainCard } from "./virtual-office-people.js";

export const LOAD = [["work","в работе"],["waiting","ждут"],["stuck","проблемы"]];
export const ZONE_FACE = {owner:"owner", dispatch:"dispatcher", pm:"pm", dev:"developer", otk:"otk", finance:"finance",
  vera:"vera", watch:"watch", duet:"duet", dot:"dot"};
export const zoneName = id => AGENTS[ZONE_FACE[id]]?.name;
export const actorLabel = actor => (actor.session && actorName(actor)) || zoneName(zoneOf(actor)) || agentName(actor.agent);

const time = at => at === null || at === undefined ? "нет отметки" : when(new Date(at).toISOString());
const joined = (...parts) => parts.filter(Boolean).join(" · ");
const HIDDEN = "не читается в области «Работа»", UNKNOWN = "неизвестно";

export function chart(bins) {
  if (!bins) return null;
  const top = Math.max(...bins), total = bins.reduce((a, b) => a + b, 0);
  const text = "Отметок в журнале за час: " + total;
  return svg("svg", {class:"vo-chart", viewBox:"0 0 47 12", role:"img", "aria-label":text},
    ...bins.map((n, i) => svg("rect", {x:i * 4, y:n ? 12 - Math.max(2, 12 * n / top) : 11, width:3,
      height:n ? Math.max(2, 12 * n / top) : 1, rx:.8, "data-empty":String(!n)})));
}

export const loadDots = cards => {
  const load = cardLoad(cards);
  return LOAD.filter(([key]) => load[key]).map(([key, word]) =>
    h("span", {title:word + ": " + load[key]}, h("i", {"data-s":key}), h("b", {}, load[key])));
};

export function doingOf(person, area) {
  if (person.cards.length) return brief(mainCard(person.cards).title);
  if (!person.known.board) return "Карточки: " + UNKNOWN;
  if (person.word === "занят") return area === "all" ? "Карточка на доске не найдена" : "Карточка вне текущей области";
  return "Карточек нет";
}

export const toolOf = (person, area) => area === "work" ? "модель " + HIDDEN
  : joined(person.model || (person.known.agents ? "модель не сообщена" : "модель неизвестна"),
    person.runtime || person.machine || (person.known.overview ? "среда не сообщена" : "среда неизвестна"));

const lastOf = (person, now) => person.last
  && joined(eventText({...person.last, title:""}, actorLabel), ago(utcMs(person.last.at), now));

/** Строка списка «Кто чем занят». */
export function personRow(person, {area, now, open, selected}) {
  const last = lastOf(person, now);
  return h("li", {"data-key":person.id}, h("button", {type:"button", class:"vo-person", "data-vo-person":person.id,
    "data-state":person.state, "aria-expanded":String(selected), onclick:open},
  avatar(person.face, person.name),
  h("span", {class:"vo-person-text"},
    h("span", {class:"vo-person-name"}, h("b", {}, person.name), h("em", {class:"vo-state"}, person.word)),
    h("span", {class:"vo-person-doing"}, doingOf(person, area)),
    h("small", {}, toolOf(person, area)),
    h("span", {class:"vo-person-foot"}, h("span", {class:"vo-tasks"}, ...loadDots(person.cards)), chart(person.activity),
      last ? h("small", {}, last) : null),
    person.problems.length ? h("small", {class:"vo-warn"}, person.problems.join(" · ")) : null)));
}

function movesFact(sent, got) {
  const loose = sent.loose + got.loose;
  if (!(sent.done + got.done + sent.offered + got.offered + loose)) return null;
  return ["Передачи за час", joined("отдал " + sent.done, "получил " + got.done, sent.offered && "предложил " + sent.offered,
    got.offered && "предложено ему " + got.offered, loose && "без номера " + loose, "по карточкам доски")];
}

/** Факты участника для правой панели. events — передачи за час, null — журнал неизвестен. */
export function personFacts(person, {area, now, events}) {
  const private_ = area === "work", {sent, got} = exchanged(events ?? [], person.actor, now), main = person.cards.length && mainCard(person.cards);
  return [
    ["Сейчас", main ? main.title || main.id : doingOf(person, area)],
    ["Последнее действие", person.last ? joined(eventText(person.last, actorLabel), time(utcMs(person.last.at)))
      : private_ ? "журнал " + HIDDEN : !events ? UNKNOWN : "в последних записях журнала нет"],
    ["Модель", private_ ? HIDDEN : person.model ? joined(person.model, person.effort,
      person.reportedAt ? "по отчёту сессии от " + time(person.reportedAt) : "указана при входе") : person.known.agents ? "сессия не сообщила" : UNKNOWN],
    ["Среда", private_ ? HIDDEN : joined(person.runtime, person.machine) || (person.known.overview ? "сессия не сообщила" : UNKNOWN)],
    ["Связь", private_ ? HIDDEN : !person.known.overview ? UNKNOWN : person.alive === null ? "сессия не найдена в реестре"
      : joined(person.alive ? "на связи" : "нет сигнала", "отметка " + time(person.seenAt))],
    !events && !private_ ? ["Передачи за час", UNKNOWN] : movesFact(sent, got),
    person.limit ? ["Лимит аккаунта", h("span", {}, h("progress", {max:100, value:Math.round(person.limit.percent_used)}),
      ` ${person.limit.window}: использовано ${Math.round(person.limit.percent_used)}%`)] : null,
    person.done7d != null ? ["Закрыто за 7 дней", String(person.done7d)] : null,
    person.problems.length ? ["Проблемы", person.problems.join(", ")] : null,
  ].filter(Boolean);
}

/** Факты отдела: диспетчер и серверные роли сессий не имеют, их след — пульс и обращения к модели. */
export function zoneFacts(id, {area, now, call, dispatcher, people, note}) {
  const own = area === "work" ? null : dispatcher?.available && dispatcher;
  return [
    ["Роль", AGENTS[ZONE_FACE[id]].role],
    note ? ["Состояние", note] : null,
    own ? ["Модель", own.model_served ? joined(own.model_served, "ответила " + time(utcMs(own.last_result_at)))
      : own.model ? own.model + " · запрошена, ответ провайдером не подтверждён" : "для последнего решения не подтверждена"] : null,
    own ? ["Среда", own.host || "не подтверждена"] : null,
    own?.p50_s != null ? ["Время решения", "обычно " + duration(own.p50_s)] : null,
    call ? ["Обращение к модели", joined(call.title, time(call.at), call.failed ? "ошибка" : "ответ получен")] : null,
    call && !own ? ["Модель", call.model || "провайдер не назвал"] : null,
    people.length ? ["Сессии", `${people.length} ${plural(people.length, "участник", "участника", "участников")}`] : null,
  ].filter(Boolean);
}
