/** Доска без переключателей и без перерисовки: старая задача сверху, новая — внизу колонки.
 * Данные — ресурс `tasks` хранилища; сигнал меняет только карточки с другой подписью
 * (docs/console-live-store.md). */
import { h } from "../dom.js";
import { parseUtc } from "../format.js";
import { busy, reconcile } from "../keyed.js";
import { taskKey } from "../store.js";
import { boardColumn, GROUPS } from "../ui.js";
import { RANGES } from "./column-time.js";
import { boardCard, cardSig } from "./kanban-card.js";
import { bundles, linkLight, relations } from "./kanban-links.js";

const COLUMNS = GROUPS;
const created = item => item.created_at ? parseUtc(item.created_at).getTime() : NaN;
function oldestFirst(a, b) {
  const x = created(a), y = created(b);
  // Старый ответ API содержит возраст, но не точную отметку создания.
  if (Number.isFinite(x) && Number.isFinite(y) && x !== y) return x - y;
  return (b.age_s ?? -1) - (a.age_s ?? -1)
    || (a.room + ":" + a.task_id).localeCompare(b.room + ":" + b.task_id);
}

/** Роли D35: кто ведёт карточку в колонке. «Готово» — история, роли нет. Только подпись:
 * держатель, адресат и board_stage карточки не меняются. */
export const COLUMN_ROLES = {
  new: "PM", work: "профильный исполнитель", check: "исполнитель", release: "CI/CD",
  waiting: "PM", stuck: "PM", paused: "владелец",
};

const COLUMN_ROLE_HINTS = {
  work: "Профильный исполнитель ведёт работу при поддержке PM.",
  release: "Выпуск идёт сам после зелёного полного CI. PM следит за выкладкой.",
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
        "Сам после зелёного CI", h("br"), "PM следит за выкладкой") : null),
    h("ul", { class: "kcards" }));
}

const setText = (node, value) => { if (node.textContent !== value) node.textContent = value; };

/** Доска: каркас строится один раз, `update` правит только изменившиеся карточки. */
export function kanbanBoard({ open, loadCompleted }) {
  const columns = COLUMNS.map(column);
  const board = h("div", { class: "board" }, ...columns);
  const load = h("button", { type: "button", class: "ghost", onclick: loadCompleted }, "Загрузить");
  const archiveError = h("p", { class: "error", role: "alert", hidden: true });
  const archive = h("div", { class: "karchive", hidden: true }, load, archiveError);
  if (loadCompleted) board.querySelector("[data-column='done']").append(archive);
  const light = linkLight(board);
  const root = h("div", { class: "kanban" }, h("div", { class: "toolbar kbar" }), board);

  /** Колонка, к которой перешли. Скрытая доска не обновлялась, и свежие карточки сдвинут её:
   * цель держится до данных, прочитанных после перехода, или до первого действия человека. */
  let goal = null;
  function aim(name) {
    goal?.input.abort();
    const target = columns.find((col) => col.dataset.column === boardColumn(name));
    goal = target ? { target, since: Date.now(), input: new AbortController() } : null;
    if (!goal) return;
    const { signal } = goal.input;
    for (const type of ["wheel", "touchmove", "pointerdown", "keydown"]) {
      window.addEventListener(type, () => { goal = null; }, { capture: true, passive: true, once: true, signal });
    }
    reveal();
  }
  function reveal(at = 0) {
    if (!goal) return;
    const { target, since, input } = goal;
    queueMicrotask(() => target.scrollIntoView({ block: "nearest", inline: "nearest" }));
    if (at < since) return;
    input.abort();
    goal = null;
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

  /** `at` — когда прочитаны данные.
   * @returns {boolean} held — часть правки ждёт, пока пользователь закончит с карточкой. */
  function update(groups, completed = null, at = 0) {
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
    const all = COLUMNS.flatMap(([id]) => groups[id] || []), near = relations(all), marks = bundles(all, near);
    const link = (item) => ({ mark: marks.get(taskKey(item)), near: near.get(taskKey(item)) });
    COLUMNS.forEach(([id], i) => {
      const items = [...(groups[id] || [])].sort(oldestFirst);
      const stats = reconcile(columns[i].querySelector(".kcards"), items,
        { key: taskKey, sig: (item) => cardSig(item, link(item)), create: (item) => boardCard(item, { open, pick: light.pick, ...link(item) }) });
      held ||= stats.held;
    });
    light.show(near);
    shownGroups = groups;
    ranges();
    counts(completed);
    archiveControls(completed);
    reveal(at);
    return held;
  }

  function clearScopeRows() {
    for (const col of columns) col.querySelector(".kcards").replaceChildren();
    counts(null);
  }

  return { root, update, clearScopeRows, aim };
}
