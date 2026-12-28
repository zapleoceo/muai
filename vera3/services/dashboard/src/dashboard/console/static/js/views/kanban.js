/** Доска без переключателей и без перерисовки: старая задача сверху, новая — внизу колонки.
 * Данные — ресурс `tasks` хранилища; сигнал меняет только карточки с другой подписью
 * (docs/console-live-store.md). */
import { batchText } from "../batch-stage.js";
import { h } from "../dom.js";
import { executorLine, executorOf } from "../executor.js";
import { revisions } from "./revision.js";
import { duration, hoursLabel, parseUtc, when } from "../format.js";
import { busy, reconcile } from "../keyed.js";
import { taskKey } from "../store.js";
import { agentName, boardColumn, checkpointText, firstSentence, GROUPS, statusPill, statusText, statusTitle } from "../ui.js";
import { RANGES } from "./column-time.js";
import { waitFacts } from "./wait-facts.js";

const COLUMNS = GROUPS;
const created = item => item.created_at ? parseUtc(item.created_at).getTime() : NaN;
function oldestFirst(a, b) {
  const x = created(a), y = created(b);
  // Старый ответ API содержит возраст, но не точную отметку создания.
  if (Number.isFinite(x) && Number.isFinite(y) && x !== y) return x - y;
  return (b.age_s ?? -1) - (a.age_s ?? -1)
    || (a.room + ":" + a.task_id).localeCompare(b.room + ":" + b.task_id);
}

/** Пробные решения остаются в журнале. На доске важнее текущая причина ожидания. */
function janitorLine(item) {
  const j = item.janitor;
  if (!j?.applied || item.waiting_until || item.owner_signal || item.attention_reason) return null;
  return h("p", { class: "kmeta janitor" }, `${when(j.at)} · Сторож выполнил действие «${j.verdict_label}»`);
}

// Возраст в подписи — уже округлённым текстом: секунды не должны трогать карточку.
// Блок ожидания входит целиком: событие, сменившее вид или срок ожидания, перерисует карточку.
const cardSig = item => JSON.stringify([item.title, statusText(item), item.state_label, item.project, item.area,
  executorOf(item), item.attention_reason, checkpointText(item), item.age_s == null ? null : duration(item.age_s), item.janitor,
  item.remaining_hours, item.forecast_at, batchText(item), waitFacts(item), item.revisions,
  item.assignment_reason, item.estimate_pending, item.pm_work_estimate, item.board_action]);

function nextActor(item) {
  const action = item.board_action;
  if (!action || !["check", "release"].includes(item.board_stage)) return null;
  const who = action.actor ? agentName(action.actor) : action.role;
  return h("p", {class: "kmeta", "data-board-action": action.availability}, [who, action.condition].filter(Boolean).join(" · "));
}

/** «Ждёт», «Сейчас мешает», «Разблокирует», «Срок» коротко; полная причина в раскрытии. Раскрытие не открывает карточку. */
function waitBlock(facts) {
  if (!facts) return null;
  const row = (name, value, extra = {}) => value ? h("p", { class: "kwait-row", ...extra },
    h("span", { class: "kwait-name" }, name + ": "), h("span", { class: "kwait-value" }, value)) : null;
  const summary = h("summary", { "aria-expanded": "false" }, "Полная причина");
  const dep = facts.dependency;
  const unblock = dep ? h("span", {}, "Закрытие карточки ",
    h("a", { href: dep.href, class: "kwait-dependency" }, [`№${dep.number}`, dep.title].filter(Boolean).join(" · ")),
    " · " + dep.status) : facts.unblocks;
  return h("div", { class: "kwait", "data-wait": facts.kind },
    row("Ждёт", facts.waits, { "data-wait-what": "" }),
    row("Сейчас мешает", facts.now, { "data-wait-now": "" }),
    row("Разблокирует", unblock, { "data-wait-by": "" }),
    row(facts.kind === "pause" ? "Пауза" : "Срок и проверка", facts.next, { "data-wait-next": "" }),
    facts.review ? h("p", { class: "kwait-review", role: "note" }, facts.review) : null,
    facts.full ? h("details", { class: "kwait-full",
      // Пока раскрытие открыто, живое обновление ждёт: так его не закроет новая подпись (keyed.js `busy`).
      ontoggle: (e) => summary.setAttribute("aria-expanded", String(e.currentTarget.open)) },
    summary, h("p", { class: "kwait-text" }, facts.full)) : null);
}

/** Вложенные элементы ожидания обрабатывают собственные щелчки и клавиши. */
const inside = (e) => Boolean(e.target.closest?.(".kwait-full, .kwait-dependency"));

const remainingText = item => item.remaining_hours != null ? `Осталось ≈ ${hoursLabel(item.remaining_hours)}`
  : item.holder ? "без оценки" : null;

function card(item, open) {
  const go = () => open("task", { room: item.room, taskId: item.task_id });
  const wait = waitFacts(item);
  const realWait = item.board_stage === "waiting" && wait && wait.kind !== "missing";
  const facts = [
    h("span", { class: "badge" }, item.project || "без проекта"),
    statusPill(item),
    item.estimate_pending ? h("span", {}, "Подготовка · PM оценивает работу") : null,
    item.pm_work_estimate ? h("span", {title: item.pm_work_estimate.reason},
      "Предварительная оценка PM ≈ " + hoursLabel(item.pm_work_estimate.hours)) : null,
    executorOf(item) && executorLine(executorOf(item)),
    // У выданной пачкой карточки об этом уже говорит её этап.
    !realWait && !item.batch && !executorOf(item) && item.board_stage !== "check" && !["done","cancelled"].includes(item.state) ? h("span", {}, "Исполнитель не назначен") : null,
    // У ждущей карточки следующая проверка стоит в блоке ожидания.
    checkpointText(item) && !wait ? h("span", {}, checkpointText(item)) : null,
    remainingText(item) && h("span", {}, remainingText(item)),
    item.forecast_at && h("span", {}, "Прогноз готовности " + when(item.forecast_at)),
    item.age_s != null ? h("span", { class: "age" }, duration(item.age_s)) : null,
  ];
  return h("li", {}, h("div", {
    class: "kcard", role: "button", tabIndex: 0, title: statusTitle(item),
    "data-task": item.task_id, "data-area": item.area, onclick: (e) => { if (!inside(e)) go(); },
    onkeydown: (e) => { if (!inside(e) && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); go(); } },
  }, h("p", { class: "title" }, item.title), h("p", { class: "kmeta" }, ...facts),
    nextActor(item),
    revisions(item),
    item.assignment_reason ? h("p", { class: "kmeta", title: item.assignment_reason },
      "Решение PM: " + firstSentence(item.assignment_reason, 160)) : null,
    batchText(item) ? h("p", { class: "kmeta", "data-batch": item.batch.stage }, batchText(item)) : null,
    wait ? waitBlock(wait) : item.attention_reason ? h("p", { class: "kmeta", title: item.attention_reason },
      firstSentence(item.attention_reason, 160)) : null, janitorLine(item)));
}

/** Роли D35: кто ведёт карточку в колонке. «Готово» — история, роли нет. Только подпись:
 * держатель, адресат и board_stage карточки не меняются. */
export const COLUMN_ROLES = {
  new: "PM", work: "профильный исполнитель", check: "ОТК", release: "CI/CD",
  waiting: "PM", stuck: "PM", paused: "владелец",
};

const COLUMN_ROLE_HINTS = {
  work: "Профильный исполнитель ведёт работу при поддержке PM.",
  release: "PM координирует выпуск. ОТК или уполномоченный выпускающий сливает изменения и проверяет выкладку.",
  paused: "Решение принимает владелец, PM сопровождает.",
};

function column([id, title]) {
  const role = COLUMN_ROLES[id];
  const hint = COLUMN_ROLE_HINTS[id];
  return h("section", { class: "kcol", "data-column": id, "aria-label": role ? `${title} · ${role}` : title,
    "aria-description": hint },
    h("h2", { class: "kcol-head" },
      h("span", {}, h("span", { class: "kcol-title" }, title), " ", RANGES[id] ? h("span", {
        class: "kcol-range", title: id === "work" ? "Прогноз готовности" : "Сроки проверки ожиданий",
      }) : null),
      h("span", { class: "count" }, "0"),
      role ? h("span", { class: "kcol-role", "data-role": role, title: hint }, "Роль: " + role) : null,
      id === "release" ? h("span", { class: "kcol-role-detail" },
        "PM координирует", h("br"), "ОТК или выпускающий · слияние и проверка") : null),
    h("ul", { class: "kcards" }));
}

const setText = (node, value) => { if (node.textContent !== value) node.textContent = value; };

/** Доска: каркас строится один раз, `update` правит только изменившиеся карточки. */
export function kanbanBoard({ firstColumn = null, open, loadCompleted }) {
  const columns = COLUMNS.map(column);
  const board = h("div", { class: "board" }, ...columns);
  const load = h("button", { type: "button", class: "ghost", onclick: loadCompleted }, "Загрузить");
  const archiveError = h("p", { class: "error", role: "alert", hidden: true });
  const archive = h("div", { class: "karchive", hidden: true }, load, archiveError);
  if (loadCompleted) board.querySelector("[data-column='done']").append(archive);
  const root = h("div", { class: "kanban" }, h("div", { class: "toolbar kbar" }), board);

  function reveal() {
    const column = boardColumn(firstColumn);
    if (!COLUMNS.some(([id]) => id === column)) return;
    const target = board.querySelector(`[data-column="${column}"]`);
    firstColumn = null;
    if (target) queueMicrotask(() => target.scrollIntoView({ block: "nearest", inline: "nearest" }));
  }

  function counts(completed) {
    for (const col of columns) {
      const shown = col.querySelector(".kcards").children.length;
      const history = col.dataset.column === "done" ? completed : null;
      const total = history?.count ?? shown;
      setText(col.querySelector(".count"), String(total));
      const empty = col.querySelector(".kempty");
      if (!history && !total && !empty) col.append(h("p", { class: "kempty", "aria-label": "пусто" }, "—"));
      if ((history || total) && empty) empty.remove();
    }
  }

  function archiveControls(completed) {
    if (!completed) {
      archive.hidden = true;
      return;
    }
    const hidden = !(completed.canLoad || completed.loading || completed.error);
    if (archive.hidden !== hidden) archive.hidden = hidden;
    if (load.disabled !== completed.loading) load.disabled = completed.loading;
    const label = completed.loading ? "Загрузка…" : completed.error ? "Повторить" :
      completed.loaded ? "Загрузить ещё" : "Загрузить";
    setText(load, label);
    const errorHidden = !completed.error;
    if (archiveError.hidden !== errorHidden) archiveError.hidden = errorHidden;
    setText(archiveError, completed.error ?? "");
  }

  let shownGroups = {}, clock = null;
  /** Срок приближается и без новых данных: пока он на экране, подпись раз в минуту считается заново. */
  function ranges() {
    clearTimeout(clock);
    let ticking = false;
    for (const [id, text] of Object.entries(RANGES)) {
      const label = text(shownGroups[id] || []);
      setText(board.querySelector(`[data-column="${id}"] .kcol-range`), label);
      ticking ||= Boolean(label);
    }
    if (ticking) {
      clock = setTimeout(() => root.isConnected && ranges(), 60000);
    }
  }

  /** @returns {boolean} held — часть правки ждёт, пока пользователь закончит с карточкой. */
  function update(groups, completed = null) {
    const destinations = new Map();
    for (const [id] of COLUMNS) {
      for (const item of groups[id] || []) destinations.set(taskKey(item), id);
    }
    // Проверяем перенос до правки любой колонки. Иначе reconcile удержит старый узел,
    // а другая колонка вставит второй экземпляр той же карточки и посчитает его.
    for (const column of columns) {
      for (const node of column.querySelector(".kcards").children) {
        const destination = destinations.get(node.dataset.key);
        if (destination && destination !== column.dataset.column && busy(node)) return true;
      }
    }
    let held = false;
    COLUMNS.forEach(([id], i) => {
      const items = [...(groups[id] || [])].sort(oldestFirst);
      const stats = reconcile(columns[i].querySelector(".kcards"), items,
        { key: taskKey, sig: cardSig, create: (item) => card(item, open) });
      held ||= stats.held;
    });
    shownGroups = groups;
    ranges();
    counts(completed);
    archiveControls(completed);
    reveal();
    return held;
  }

  function clearScopeRows() {
    for (const col of columns) col.querySelector(".kcards").replaceChildren();
    counts(null);
  }

  return { root, update, clearScopeRows, aim: (col) => { firstColumn = col; reveal(); } };
}
