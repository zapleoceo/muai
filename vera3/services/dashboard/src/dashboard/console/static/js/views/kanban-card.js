/** Лицо карточки на доске: что это, кто делает, старт и оценка, последний апдейт (docs/console-board-cards.md).
 * Всё остальное живёт в открытой карточке. */
import { batchText } from "../batch-stage.js";
import { copyNumber } from "../copy-number.js";
import { h } from "../dom.js";
import { cardExecutor } from "../executor.js";
import { hoursLabel } from "../format.js";
import { avatar } from "../portraits.js";
import { taskKey } from "../store.js";
import { firstSentence, statusText, statusTitle } from "../ui.js";
import { NEEDED, NEEDS } from "./kanban-links.js";
import { finished, moment } from "./task-state.js";
import { stepsCount } from "./task-steps.js";
import { gist, lead } from "./task-words.js";
import { waitFacts } from "./wait-facts.js";

const LIMIT = 160;
const short = (text) => text && (gist(text) ?? lead(text) ?? firstSentence(text, LIMIT));

/** Имя как в «Агенты → Команда». Пока исполнителя нет, видно, за кем ход. */
export function doer(item) {
  return cardExecutor(item) ?? {name:"Не назначен", nobody:true};
}

/** «С 14:21 · осталось ≈ 2 ч»: когда взята и сколько осталось либо к какому сроку. */
export function timing(item) {
  if (finished(item)) {
    const word = item.state === "cancelled" ? "Отменена" : "Закрыта";
    return item.state_since ? `${word} ${moment(item.state_since)}` : word;
  }
  const start = item.held_since ? "С " + moment(item.held_since) : item.created_at ? "Создана " + moment(item.created_at) : null;
  const plan = item.pm_work_estimate?.hours;
  const until = item.snoozed_until || (!item.wait_elapsed && item.waiting_until);
  const left = until ? "до " + moment(until)
    : item.wait_elapsed && item.waiting_until ? "срок вышел " + moment(item.waiting_until)
    : item.forecast_at ? "готово к " + moment(item.forecast_at)
    : item.remaining_hours != null ? "осталось ≈ " + hoursLabel(item.remaining_hours)
    : plan != null ? "оценка ≈ " + hoursLabel(plan) : "без оценки";
  return [start, left].filter(Boolean).join(" · ");
}

/** Одна строка о том, что с карточкой сейчас, и её время. У ждущей это причина ожидания, у остановленной помеха. */
export function update(item) {
  const actor = cardExecutor(item);
  if (actor?.kind === "release") {
    return {text:short(item.progress_text || item.board_action?.condition) || "Подготовка выпуска", at:item.progress_at, kind:"report"};
  }
  const wait = finished(item) ? null : waitFacts(item), stage = batchText(item);
  if (actor?.kind === "vacant" && item.board_action?.condition && !item.progress_text &&
      (!wait || (!wait.now && !item.attention_reason && !item.waits_for?.task_id))) {
    const reason = short(item.board_action.condition);
    return {text:stage ? stage + " · " + reason : reason, at:item.state_since, kind:"stopped"};
  }
  const facts = wait?.kind === "missing" && stage ? null : wait;  // этап пачки уже говорит, чего ждёт карточка
  if (facts) {
    const text = facts.now ? "Мешает: " + facts.now : /^(?:жд|ожида)/i.test(facts.waits) ? facts.waits : "Ждёт: " + facts.waits;
    return { text, at: item.waits_for?.since ?? item.progress_at, kind: facts.kind };
  }
  const reporting = ["in_progress", "answered"].includes(item.state) || (item.state === "stale_progress" && item.progress_text);
  const stopped = !reporting && !finished(item) && short(item.attention_reason);
  if (stopped) return { text: stopped, at: item.state_since ?? item.progress_at, kind: "stopped" };
  if (item.progress_text) return { text: short(item.progress_text), at: item.progress_at, kind: "report" };
  return { text: stage ?? (item.state === "in_progress" ? "Отчётов ещё нет" : statusText(item)), at: null, kind: "none" };
}

/** Подпись для сверки: в ней ровно то, что нарисовано. */
export const cardSig = (item, { mark, near }) => JSON.stringify([item.task_number, item.title, doer(item), timing(item), stepsCount(item), update(item), statusTitle(item),
  item.area, Boolean(item.revisions?.length), mark, reasonsOf(near)]);

const reasonsOf = (near) => near && [...new Set([...near.values()].flat()
  .map((why) => [NEEDS, NEEDED].includes(why) ? "зависимость" : why))].join(", ");

function badge(item, mark, near, pick) {
  if (!mark) return null;
  const reasons = reasonsOf(near);
  return h("button", { type: "button", class: "klink", "data-tone": mark.tone, "aria-pressed": "false",
    title: `Связка ${mark.name}: ${reasons}`, "aria-label": `Связка ${mark.name}, карточек ${mark.size}. Показать связанные`,
    onclick: () => pick(taskKey(item)) }, `${mark.name} · ${mark.size}`);
}

/** Метка связки и номер обрабатывают собственные щелчки и клавиши. */
const inside = (event) => Boolean(event.target.closest?.(".klink, .knumber"));

export function boardCard(item, { open, mark, near, pick }) {
  const go = () => open("task", { room: item.room, taskId: item.task_id });
  const person = doer(item), { text, at, kind } = update(item), count = stepsCount(item);
  const meta = person.kind === "release" ? "Системная служба"
    : person.nobody ? (person.owner ? "Без исполнителя" : null)
    : person.model === "модель неизвестна" ? null : person.model;
  return h("li", {}, h("div", {
    class: "kcard", role: "button", tabIndex: 0, title: statusTitle(item), "data-task": item.task_id, "data-area": item.area,
    "data-revisions": item.revisions?.length ? "" : null, onclick: (event) => { if (!inside(event)) go(); },
    onkeydown: (event) => {
      if (inside(event) || !["Enter", " "].includes(event.key)) return;
      event.preventDefault();
      go();
    },
  }, h("div", { class: "kheading" }, h("p", { class: "title" }, item.title),
    item.task_number ? copyNumber(item.task_number) : null),
  h("p", { class: "kwho", "data-nobody": person.nobody ? "" : null, title: person.model },
    person.nobody || person.kind === "release" ? null : avatar(person.face, person.model),
    h("span", {}, person.nobody && meta && h("small", {}, meta),
      person.owner && "Отвечает ", h("span", {class:"kname"}, person.name), !person.nobody && meta && h("small", {}, meta))),
  h("p", { class: "ktime" }, timing(item), count ? h("span", { class: "ksteps", title: "Шаги: сделано из всех" }, " · шаги " + count) : null),
  h("div", { class: "klast", "data-kind": kind }, h("p", { title: text }, text),
    at || mark ? h("p", { class: "kfoot" }, h("span", {}, at ? moment(at) : ""), badge(item, mark, near, pick)) : null)));
}
