/** Верх карточки задачи: только то, из чего можно сделать вывод. Остальное лежит в «Служебном». */
import { batchText } from "../batch-stage.js";
import { h } from "../dom.js";
import { duration, parseUtc, when } from "../format.js";
import { AGENTS, avatar, claimPortraits, sessionKey } from "../portraits.js";
import { agentName, checkpointText, executorName, plain, since } from "../ui.js";
import { estimateFacts, pauseFact, timeBlock } from "./task-estimate.js";
import { DISPATCHER, finished, headline, path } from "./task-state.js";
import { gist, lastDone, lead, repeats } from "./task-words.js";

const LONG = 120, RECENT = 3;
const MARKS = {past: "пройдено", now: "сейчас", next: "впереди", unknown: "нет записи"};

const label = (text) => h("span", {class: "task-label"}, text);

/** Короткий текст на виду, полный открывается по нажатию. Длинный без короткого варианта виден двумя строками. */
function fold(key, name, head, short, full = short, foot = null) {
  const same = plain(full) === plain(short);
  const content = [head, short ? h("span", {class: "task-text"}, short) : null, foot ? h("small", {class: "task-by"}, foot) : null];
  return (same ? short?.length > LONG : full)
    ? h("details", {class: name + " task-fold", "data-key": key}, h("summary", {}, ...content),
      same ? null : h("p", {class: "task-full"}, full))
    : h("div", {class: name, "data-key": key}, ...content);
}

export function stateLine(card, item) {
  const {tone, word, text, full, side, by} = headline(card, item);
  return fold("state", "task-state tone-" + tone, h("span", {class: "task-state-head"},
    h("b", {class: "status"}, word), side ? h("span", {class: "task-side"}, side) : null), text, full ?? text, by);
}

function track(card, item) {
  return h("ol", {class: "task-path tone-" + headline(card, item).tone, "aria-label": "Путь задачи", "data-key": "path"},
    ...path(card, item).map(({id, name, mark}) => h("li", {
      "data-key": id, "data-mark": mark, "aria-current": mark === "now" ? "step" : null, title: MARKS[mark],
    }, name, h("span", {class: "task-sr"}, ", " + MARKS[mark]))));
}

function doneStep(card, item) {
  const done = lastDone(card.events);
  if (done) return fold("step-done", "task-step", label(`Сделано · ${duration(since(done.at))} назад`), done.short, done.full);
  return card.performers?.length || item.progress_text
    ? fold("step-done", "task-step", label("Сделано"), "Понятной записи о сделанном пока нет") : null;
}

function nextStep(card, item) {
  const next = item.next_step, {text: state} = headline(card, item);
  const short = next && (gist(next) ?? lead(next) ?? plain(next));
  return short && !finished(item) && !repeats(short, state) ? fold("step-next", "task-step", label("Дальше"), short, next) : null;
}

/** «24.12 10:12 – 11:40», «23.12 – 24.12» или «с 24.12 10:12», пока карточка на руках. */
function worked(span, holding) {
  if (!span) return null;
  const from = when(span.since).replace(",", ""), to = when(span.until).replace(",", "");
  if (holding) return "с " + from;
  if (from === to) return from;
  return parseUtc(span.since).toDateString() === parseUtc(span.until).toDateString() ? `${from} – ${to.slice(6)}` : `${from.slice(0, 5)} – ${to.slice(0, 5)}`;
}

function person({key, name, face, program, roles, time}) {
  return h("div", {class: "task-person", "data-key": key},
    h("span", {"data-local": face}, avatar(face, name)),
    h("span", {}, roles.length ? h("small", {}, roles.join(" и ")) : null, h("b", {}, name),
      h("small", {}, [program !== name && program, time].filter(Boolean).join(" · "))));
}

/** Один человек стоит в списке один раз. Кто держал карточку раньше, показан без роли. */
function people(card, item) {
  const {holder} = item, spans = new Map((card.performed ?? []).map((span) => [span.name, span]));
  const live = holder && (holder.session || holder.agent), shown = new Map();
  const add = (key, role) => {
    const span = spans.get(key), agent = key === live ? holder.agent : span?.agent;
    const entry = shown.get(key) ?? {key, name: key === live ? executorName(holder) : agentName(key),
      face: key === live ? sessionKey(holder) : key.toLowerCase(), program: agent && agentName(agent), roles: [], time: worked(span, key === live)};
    if (role) entry.roles.push(role);
    shown.set(key, entry);
  };
  if (card.responsible === DISPATCHER) {
    shown.set(DISPATCHER, {key: DISPATCHER, name: AGENTS.dispatcher.name, face: "dispatcher", roles: ["Ответственный"]});
  } else if (card.responsible) add(card.responsible, "Ответственный");
  if (live) add(live, shown.has(live) ? "исполнитель" : "В работе у");
  const main = [...shown.values()];
  const past = [...spans.values()].filter((span) => !shown.has(span.name)).sort((a, b) => parseUtc(b.until) - parseUtc(a.until));
  for (const span of past) add(span.name);
  if (!shown.size) return null;
  claimPortraits([...shown.values()].map(({face}) => face));
  const cards = past.map((span) => person(shown.get(span.name))), rest = cards.splice(RECENT);
  return h("div", {class: "task-people", "data-key": "people"},
    ...main.map(person), past.length ? label("Выполняли") : null, ...cards,
    rest.length ? h("details", {"data-key": "performers"}, h("summary", {}, "ещё " + rest.length), h("div", {class: "task-people"}, ...rest)) : null);
}

/** Факты для «Служебного»: ничего не теряется, но и вывода из них не сделать. */
export function serviceFacts(card, item) {
  const {text, full} = headline(card, item);
  const unseen = (value) => value && !repeats(value, text) && !repeats(value, full) && value;
  return [
    ["Этап", unseen(batchText(item))],
    ["Причина ожидания", item.waiting_until && unseen(card.waiting_reason)],
    ["Причина", unseen(item.attention_reason)],
    ["Последняя запись", unseen(item.progress_text)],
    ["Ответственный", checkpointText(item) && !card.responsible && "Не назначен"],
    ["Следующая проверка", checkpointText(item) && (item.next_checkpoint_at ? when(item.next_checkpoint_at) : "Не назначена")],
    pauseFact(card),
    ...estimateFacts(card),
  ];
}

export function taskSummary(card, item) {
  return h("section", {class: "task-summary", "aria-label": "Главное о задаче"},
    track(card, item), doneStep(card, item), nextStep(card, item), timeBlock(card), people(card, item));
}
