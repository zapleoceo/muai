/** «Подробности» карточки задачи: путь, ожидание, расход, PR с версиями, источник, журнал и служебное. По умолчанию закрыты. */
import { batchText } from "../batch-stage.js";
import { h } from "../dom.js";
import { executorOf } from "../executor.js";
import { hoursLabel, parseUtc, when } from "../format.js";
import { modelOf, ownFace } from "../portraits.js";
import { actorName, agentName, checkpointText } from "../ui.js";
import { revisions } from "./revision.js";
import { taskAccounting } from "./task-accounting.js";
import { estimateFacts, estimateHistory, pauseFact, timeBlock } from "./task-estimate.js";
import { taskSource } from "./task-source.js";
import { headline, path } from "./task-state.js";
import { story } from "./task-story.js";
import { fold, label, portrait, worked } from "./task-summary.js";
import { repeats } from "./task-words.js";
import { waitFacts } from "./wait-facts.js";

const RECENT = 3;
const MARKS = {past: "пройдено", now: "сейчас", next: "впереди", unknown: "нет записи"};

function track(card, item) {
  return h("ol", {class: "task-path tone-" + headline(card, item).tone, "aria-label": "Путь задачи", "data-key": "path"},
    ...path(card, item).map(({id, name, mark}) => h("li", {
      "data-key": id, "data-mark": mark, "aria-current": mark === "now" ? "step" : null, title: MARKS[mark],
    }, name, h("span", {class: "task-sr"}, ", " + MARKS[mark]))));
}

/** «Ждёт», «Сейчас мешает», «Разблокирует», «Срок» коротко; полная причина в раскрытии. */
function waitBlock(facts) {
  if (!facts) return null;
  const row = (name, value, extra = {}) => value ? h("p", { class: "kwait-row", ...extra },
    h("span", { class: "kwait-name" }, name + ": "), h("span", { class: "kwait-value" }, value)) : null;
  const dep = facts.dependency;
  const unblock = dep ? h("span", {}, "Закрытие карточки ",
    h("a", { href: dep.href, class: "kwait-dependency" }, [`№${dep.number}`, dep.title].filter(Boolean).join(" · ")),
    " · " + dep.status) : facts.unblocks;
  return h("div", { class: "kwait", "data-wait": facts.kind, "data-key": "wait" },
    row("Ждёт", facts.waits, { "data-wait-what": "" }),
    row("Сейчас мешает", facts.now, { "data-wait-now": "" }),
    row("Разблокирует", unblock, { "data-wait-by": "" }),
    row(facts.kind === "pause" ? "Пауза" : "Срок и проверка", facts.next, { "data-wait-next": "" }),
    facts.review ? h("p", { class: "kwait-review", role: "note" }, facts.review) : null,
    facts.full ? h("details", { class: "kwait-full", "data-key": "wait-full" }, h("summary", {}, "Полная причина"), h("p", { class: "kwait-text" }, facts.full)) : null);
}

/** Кто держал карточку раньше. Модель тех дней не записана, поэтому словами её нет, а лицо берётся по нынешней модели сессии. */
function former(span) {
  const name = actorName({agent: span.agent, session: span.name});
  return h("div", {class: "task-person", "data-key": span.name}, portrait(ownFace(span.agent), modelOf({agent: span.agent, session: span.name})),
    h("span", {}, h("b", {}, name), h("small", {}, worked(span))));
}

function formers(card, item) {
  const now = executorOf(item), spans = new Map((card.performed ?? []).map((span) => [span.name, span]));
  const past = [...spans.values()].filter(({name}) => now?.id !== name).sort((a, b) => parseUtc(b.until) - parseUtc(a.until));
  if (!past.length) return null;
  const cards = past.map(former), rest = cards.splice(RECENT);
  return h("div", {class: "task-formers", "data-key": "formers"}, label(now ? "Выполняли раньше" : "Выполняли"), ...cards,
    rest.length ? h("details", {"data-key": "performers"}, h("summary", {}, "ещё " + rest.length), h("div", {class: "task-formers"}, ...rest)) : null);
}

/** Факты для «Служебного»: ничего не теряется, но и вывода из них не сделать. */
function serviceFacts(card, item) {
  const {text, full} = headline(card, item);
  const unseen = (value) => value && !repeats(value, text) && !repeats(value, full) && value;
  return [
    ["Этап", unseen(batchText(item))],
    ["Причина ожидания", item.waiting_until && unseen(card.waiting_reason)],
    ["Причина", unseen(item.attention_reason)],
    ["Мешает сейчас", unseen(item.wait_obstacle)],
    ["Последняя запись", unseen(item.progress_text)],
    // Пока карточку держат, имя уже стоит сверху: второе здесь только сбивает.
    ["Ответственный", !item.holder && (item.responsible || (checkpointText(item) && "Не назначен"))],
    ["Следующая проверка", checkpointText(item) && (item.next_checkpoint_at ? when(item.next_checkpoint_at) : "Не назначена")],
    pauseFact(card),
    ...estimateFacts(card),
  ];
}

function service(card, item) {
  const pairs = [["ID", item.task_id], ["Комната", item.room], ["Создал", agentName(card.created_by)],
    ["Сессия", item.holder?.session], ["Аккаунт", item.holder?.account], ["Заметка", card.note],
    ["Текущий шаг целиком", (card.full_brief || item.next_step) !== card.brief && (card.full_brief || item.next_step)], ...serviceFacts(card, item)];
  return h("details", {"data-key": "service"}, h("summary", {}, "Служебное"),
    h("dl", {class: "facts", style: "margin-top:10px"},
      ...pairs.filter(([, v]) => v).flatMap(([k, v]) => [h("dt", {}, k), h("dd", {class: "faint"}, v)])),
    estimateHistory(card), taskAccounting(item));
}

/** `mark` это отметка «личное»: её собирает экран, у него есть перечитывание. */
export function taskDetails(card, item, mark) {
  const action = item.board_action;
  return h("details", {class: "task-details", "data-key": "details"}, h("summary", {}, "Подробности"),
    h("div", {class: "task-more"},
      track(card, item),
      waitBlock(waitFacts(item)),
      action && ["check", "release"].includes(item.board_stage)
        ? fold("board-action", "task-step", label(action.actor ? agentName(action.actor) : action.role), action.condition) : null,
      item.assignment_reason ? fold("assignment", "task-step", label("Решение PM"), item.assignment_reason) : null,
      item.pm_work_estimate ? fold("pm-estimate", "task-step", label("Предварительная оценка PM"),
        hoursLabel(item.pm_work_estimate.hours), item.pm_work_estimate.reason) : null,
      timeBlock(card), formers(card, item), revisions(item), taskSource(card), mark, service(card, item),
      h("section", {}, h("h2", {}, "История"), story(card.events))));
}
