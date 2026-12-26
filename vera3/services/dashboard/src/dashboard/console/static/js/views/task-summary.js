/** Верх карточки задачи: только то, из чего можно сделать вывод. Остальное лежит в «Служебном». */
import { batchText, notStarted } from "../batch-stage.js";
import { h } from "../dom.js";
import { executorOf, executorPill, otherResponsible } from "../executor.js";
import { duration, hoursLabel, parseUtc, when } from "../format.js";
import { avatar, modelOf, ownFace } from "../portraits.js";
import { actorName, agentName, checkpointText, plain, since } from "../ui.js";
import { estimateFacts, pauseFact, timeBlock } from "./task-estimate.js";
import { revisions } from "./revision.js";
import { finished, headline, path } from "./task-state.js";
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

/** Лицо своё у DOT и Duet, у остальных по модели; без записанной модели силуэт. */
const portrait = (face, model) => h("span", {"data-local": [face, model].join(":")}, avatar(face, model));

/** Кто за карточкой сейчас: роль, плашка и с какого времени карточка на руках. */
function current(who, time) {
  return h("div", {class: "task-now", "data-key": who.id}, label(who.role), executorPill(who, portrait(who.face, who.model)),
    time ? h("small", {}, time) : null);
}

/** Кто держал карточку раньше. Модель тех дней не записана, поэтому словами её нет, а лицо берётся по нынешней модели сессии. */
function former(span) {
  const name = actorName({agent: span.agent, session: span.name});
  return h("div", {class: "task-person", "data-key": span.name}, portrait(ownFace(span.agent), modelOf({agent: span.agent, session: span.name})),
    h("span", {}, h("b", {}, name), h("small", {}, worked(span))));
}

function people(card, item) {
  const now = executorOf({...item, responsible: card.responsible}), spans = new Map((card.performed ?? []).map((span) => [span.name, span]));
  const past = [...spans.values()].filter(({name}) => now?.id !== name).sort((a, b) => parseUtc(b.until) - parseUtc(a.until));
  if (!now && !past.length) return null;
  const cards = past.map(former), rest = cards.splice(RECENT);
  return h("div", {class: "task-people", "data-key": "people"},
    now && current(now, notStarted(item) ? null : worked(spans.get(now.id), Boolean(now.agent))),
    past.length ? label(now ? "Выполняли раньше" : "Выполняли") : null, ...cards,
    rest.length ? h("details", {"data-key": "performers"}, h("summary", {}, "ещё " + rest.length), h("div", {class: "task-people"}, ...rest)) : null);
}

/** Факты для «Служебного»: ничего не теряется, но и вывода из них не сделать. */
export function serviceFacts(card, item) {
  const {text, full} = headline(card, item), other = otherResponsible({...item, responsible: card.responsible});
  const unseen = (value) => value && !repeats(value, text) && !repeats(value, full) && value;
  return [
    ["Этап", unseen(batchText(item))],
    ["Причина ожидания", item.waiting_until && unseen(card.waiting_reason)],
    ["Причина", unseen(item.attention_reason)],
    ["Мешает сейчас", unseen(item.wait_obstacle)],
    ["Последняя запись", unseen(item.progress_text)],
    ["Отвечает", other && [other.name, other.model].filter(Boolean).join(" · ")],
    ["Ответственный", card.responsible || (checkpointText(item) && "Не назначен")],
    ["Следующая проверка", checkpointText(item) && (item.next_checkpoint_at ? when(item.next_checkpoint_at) : "Не назначена")],
    pauseFact(card),
    ...estimateFacts(card),
  ];
}

export function taskSummary(card, item) {
  const action = item.board_action;
  return h("section", {class: "task-summary", "aria-label": "Главное о задаче"},
    track(card, item),
    otherResponsible({...item, responsible: card.responsible}) ?
      h("span", {}, "Отвечает " + otherResponsible({...item, responsible: card.responsible}).name) :
      !finished(item) && !item.holder && !card.responsible ? h("span", {}, "Ответственный не назначен") : null,
    revisions(item, true),
    action && ["check", "release"].includes(item.board_stage)
      ? fold("board-action", "task-step", label(action.actor ? agentName(action.actor) : action.role), action.condition) : null,
    item.assignment_reason ? fold("assignment", "task-step", label("Решение PM"), item.assignment_reason) : null,
    item.pm_work_estimate ? fold("pm-estimate", "task-step", label("Предварительная оценка PM"),
      hoursLabel(item.pm_work_estimate.hours), item.pm_work_estimate.reason) : null,
    doneStep(card, item), nextStep(card, item), timeBlock(card), people(card, item));
}
