/** Состояние карточки и её ход: сделанное, следующий шаг, кто и когда, шаги, комментарии, ссылки, связанные карточки.
 * Всё остальное лежит в «Подробностях» (task-details.js). */
import { notStarted } from "../batch-stage.js";
import { h } from "../dom.js";
import { cardExecutor, executorPill } from "../executor.js";
import { duration, parseUtc, when } from "../format.js";
import { avatar } from "../portraits.js";
import { plain, since } from "../ui.js";
import { revisionLinks } from "./revision.js";
import { nextStep } from "./task-brief.js";
import { comments } from "./task-comments.js";
import { plan } from "./task-estimate.js";
import { linkedList } from "./task-linked.js";
import { finished, headline } from "./task-state.js";
import { stepList } from "./task-steps.js";
import { lastDone, repeats } from "./task-words.js";

const LONG = 120;

export const label = (text) => h("span", {class: "task-label"}, text);

/** Короткий текст на виду, полный открывается по нажатию. Длинный без короткого варианта виден двумя строками. */
export function fold(key, name, head, short, full = short, foot = null) {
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

/** «24.12 10:12 – 11:40», «23.12 – 24.12» или «с 24.12 10:12», пока карточка на руках. */
export function worked(span, holding) {
  if (!span) return null;
  const from = when(span.since).replace(",", ""), to = when(span.until).replace(",", "");
  if (holding) return "с " + from;
  if (from === to) return from;
  return parseUtc(span.since).toDateString() === parseUtc(span.until).toDateString() ? `${from} – ${to.slice(6)}` : `${from.slice(0, 5)} – ${to.slice(0, 5)}`;
}

/** Лицо своё у DOT и Duet, у остальных по модели; без записанной модели силуэт. */
export const portrait = (face, model) => h("span", {"data-local": [face, model].join(":")}, avatar(face, model));

const step = (key, name, text) => text ? h("div", {class: "task-step", "data-key": key}, label(name), h("p", {class: "task-text"}, text)) : null;

/** Последний отчёт словами. Понятной записи нет, значит и строки нет. */
function doneStep(card) {
  const done = lastDone(card.events);
  return done && step("step-done", `Сделано · ${duration(since(done.at))} назад`, done.short);
}

/** Кто за карточкой, с какого времени и сколько осталось. */
function people(card, item) {
  const now = cardExecutor(item), span = now && card.performed?.find(({name}) => name === now.id);
  const actor = now?.kind === "vacant" ? (now.owner ? "Отвечает " + now.owner : "Ответственный не указан")
    : now ? executorPill(now, now.kind === "release" ? null : portrait(now.face, now.model)) : "Не назначен";
  const facts = [
    !finished(item) && [now?.role ?? "Исполнитель", actor],
    !finished(item) && now?.kind === "release" && item.progress_text && ["Операция", item.progress_text],
    now?.kind === "vacant" && item.board_action?.condition && ["Причина", item.board_action.condition],
    now?.agent && !notStarted(item) && span && ["Взята", worked(span, true)],
    plan(card),
  ].filter(Boolean);
  return facts.length ? h("dl", {class: "task-people", "data-key": "people"},
    ...facts.map(([name, value]) => h("div", {"data-key": name}, h("dt", {}, name), h("dd", {}, value)))) : null;
}

export function taskSummary(card, item, reload) {
  const next = nextStep(card, item), links = revisionLinks(item), {text} = headline(card, item);
  return h("section", {class: "task-summary", "aria-label": "Главное о задаче"},
    doneStep(card),
    step("step-next", "Дальше", next && !repeats(next, text) ? next : null),
    people(card, item),
    stepList(item),
    comments(card),
    links.length ? h("div", {class: "task-links", "data-key": "links"}, label("Ссылки"), h("ul", {class: "bare"}, ...links)) : null,
    linkedList(card.near, item, reload));
}
