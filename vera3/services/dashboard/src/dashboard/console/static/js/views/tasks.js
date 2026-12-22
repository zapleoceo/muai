/** Канбан и краткий SLA. Активные карточки обновляются из хранилища.
 * Архив читается страницами при нажатии кнопки в колонке «Готово». */
import { api } from "../api.js";
import { h } from "../dom.js";
import { whenFree } from "../keyed.js";
import { patchChildren } from "../patch.js";
import { daySla, groupTasks, store, taskKey } from "../store.js";
import { agentName } from "../ui.js";
import { kanbanBoard } from "./kanban.js";
import { projectFilter } from "./project-filter.js";

/** Кто ведёт карточку: сессия исполнителя, иначе ответственный. Аренда Веры без сессии — это доставка. */
function executorOf({ holder, responsible }) {
  const held = holder && (holder.agent !== "vera" || holder.session) ? holder.session || holder.agent : "";
  return held || responsible || "-";
}

export function tasksView(root, ctx) {
  const board = kanbanBoard({ firstColumn: ctx.params?.group ?? null, open: ctx.open, loadCompleted });
  const scope = projectFilter(reset);
  let desktopArea = ctx.params?.area;
  scope.setArea(desktopArea);
  const matches = item => scope.matches(item) &&
    (!desktopArea || desktopArea === "all" || scope.area.value !== desktopArea || item.area === desktopArea);
  // Архив «Готово» по исполнителю не делится: выбор действует на открытые карточки.
  const executor = h("select", {class:"kexecutor", "aria-label":"Исполнитель", onchange:() => draw(store.get("tasks"))},
    h("option", {value:""}, "Все исполнители"));
  const filtered = () => scope.active() || Boolean(executor.value);
  const clearScope = () => { scope.reset(); executor.value = ""; reset(); };
  const clear = h("button", {type:"button", class:"plain", hidden:true, onclick:clearScope}, "Сбросить");
  const hintText = h("span");
  const hintReset = h("button", {type:"button", class:"plain", onclick:clearScope}, "Сбросить фильтры");
  const hint = h("p", {class:"kfilter-hint muted", hidden:true}, hintText, " ", hintReset);
  const bar = board.root.querySelector(".kbar");
  bar.prepend(h("div", {class:"kfilters"}, scope.area, scope.project, executor, clear));
  bar.after(hint);
  const completed = new Map();
  let generation = 0, filteredCount = null, observedCount = null;
  let next = null;
  let loaded = false;
  let loading = false;
  let error = null;
  let requestedCount = null;
  let waiting = false;
  let shown = false;

  function reset() {
    generation++;
    completed.clear();
    loaded = loading = false;
    next = error = requestedCount = filteredCount = observedCount = null;
    draw(store.get("tasks"));
  }

  async function readCount(version) {
    try {
      const data = await api.queueCompleted(null, {...scope.params(), count_only:"true"});
      if (generation !== version) return;
      filteredCount = data.total ?? 0;
    } catch (failure) {
      if (generation !== version) return;
      error = failure.message;
    }
    draw(store.get("tasks"));
  }

  function drawExecutors(items) {
    const totals = new Map();
    for (const item of items) totals.set(executorOf(item), (totals.get(executorOf(item)) || 0) + 1);
    const selected = executor.value;
    if (selected && !totals.has(selected)) totals.set(selected, 0);
    const name = id => id === "-" ? "Не назначен" : agentName(id);
    patchChildren(executor, [h("option", {value:""}, "Все исполнители · " + items.length),
      ...[...totals].sort((a, b) => b[1] - a[1]).map(([id, count]) =>
        h("option", {value:id}, name(id) + " · " + count))]);
    if (executor.value !== selected) executor.value = selected;
  }

  function draw(state) {
    if (state.error && !state.ready) {
      root.querySelector(":scope > .load-error")?.remove();
      root.prepend(h("p", { class: "error load-error", role: "alert" }, state.error.message));
      return;
    }
    if (!state.ready) return;
    root.querySelector(":scope > .load-error")?.remove();
    if (!shown) {
      root.replaceChildren(board.root);
      shown = true;
    }
    scope.update([...state.items.values()].map(item => item.project));
    const all = state.meta?.completedCount ?? 0;
    if (scope.active() && observedCount !== all) {
      observedCount = all;
      if (all > 0) void readCount(generation);
      else filteredCount = 0;
    }
    const count = scope.active() ? filteredCount : all;
    for (const key of completed.keys()) {
      if (state.items.has(key)) {
        completed.delete(key);
        requestedCount = null;
      }
    }
    const active = [...state.items.values()];
    const inScope = active.filter(matches);
    drawExecutors(inScope);
    const shownItems = inScope.filter(item => !executor.value || executorOf(item) === executor.value);
    if (shownItems.length) {
      hint.hidden = true;
    } else {
      hint.hidden = false;
      const text = active.length ? "Фильтры скрыли задачи · " + active.length : "Открытых задач нет";
      if (hintText.textContent !== text) hintText.textContent = text;
      hintReset.hidden = !active.length;
    }
    clear.hidden = !filtered() || (!hint.hidden && !hintReset.hidden);
    const groups = groupTasks(shownItems);
    groups.done = [...completed.values()];
    const canLoad = count > 0 && (!loaded || next !== null || (count !== requestedCount && count > completed.size));
    const held = board.update(groups, { count:count ?? "…", canLoad, loaded, loading, error });
    if (held && !waiting) {
      waiting = true;
      whenFree(root, () => { waiting = false; draw(store.get("tasks")); });
    }
  }

  async function loadCompleted() {
    if (loading) return;
    const state = store.get("tasks");
    const version = generation;
    const before = next;
    loading = true;
    error = null;
    draw(state);
    try {
      const data = await api.queueCompleted(before, scope.params());
      if (generation !== version) return;
      if (scope.active()) filteredCount = data.total ?? filteredCount;
      const count = scope.active() ? filteredCount : state.meta?.completedCount ?? 0;
      for (const item of data.items) if (matches(item)) completed.set(taskKey(item), item);
      next = completed.size < count ? data.next ?? null : null;
      if (before === null) requestedCount = count;
      loaded = true;
    } catch (failure) {
      if (generation === version) error = failure.message;
    } finally {
      if (generation === version) {
        loading = false;
        draw(store.get("tasks"));
      }
    }
  }

  async function sla() {
    const day = await daySla().catch(() => null);
    board.setSla(day?.development ? {...day.development, target_pct:day.target_pct} : null);
    return true;
  }

  root.replaceChildren(h("p", { class: "muted" }, "Загрузка…"));
  store.subscribe("tasks", (state) => draw(state));
  void scope.refresh();
  sla();
  return {
    /** Фоновый сигнал уже обработало хранилище; явный вызов (кнопка, смена раздела) перечитывает. */
    refresh: ({ keepInput = false } = {}) => (keepInput ? sla() : Promise.all([store.refresh("tasks"), scope.refresh()]).then(sla)),
    aim: (params) => {
      if (["all", "personal", "work"].includes(params?.area)) {
        desktopArea=params.area;
        scope.setArea(desktopArea);
        reset();
      }
      if (params?.group) board.aim(params.group);
    },
  };
}
