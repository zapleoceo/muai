/** Канбан и краткий SLA. Активные карточки обновляются из хранилища.
 * Архив читается страницами при нажатии кнопки в колонке «Готово». */
import { api } from "../api.js";
import { AREA_EVENT, loadArea } from "../area.js";
import { h } from "../dom.js";
import { whenFree } from "../keyed.js";
import { patchChildren } from "../patch.js";
import { daySla, groupTasks, store, taskKey } from "../store.js";
import { actorName, agentName } from "../ui.js";
import { kanbanBoard } from "./kanban.js";
import { projectFilter } from "./project-filter.js";
import { departmentOfLease } from "../shell/virtual-office-model.js";

const DEPT = {dev:"Разработка",pm:"Координация"};
const deptOf = hint => Object.hasOwn(DEPT,hint) ? hint : null;

/** Кто ведёт карточку, по-человечески: исполнитель, иначе ответственный. Аренда Веры без сессии — это доставка. */
function executorOf({ holder, responsible }) {
  const held = holder && (holder.agent !== "vera" || holder.session) ? actorName(holder) : "";
  return held || (responsible ? agentName(responsible) : "-");
}

export function tasksView(root, ctx) {
  const board = kanbanBoard({ firstColumn: ctx.params?.group ?? null, open: ctx.open, loadCompleted });
  const scope = projectFilter(reset);
  let desktopArea = ctx.params?.area, department=deptOf(ctx.params?.department), slaEpoch=0;
  scope.setArea(desktopArea);
  const matches = item => scope.matches(item) &&
    (!desktopArea || desktopArea === "all" || scope.area.value !== desktopArea || item.area === desktopArea) &&
    (!department || departmentOfLease(item,Date.now())===department);
  // Архив «Готово» по исполнителю не делится: выбор действует на открытые карточки.
  const executor = h("select", {class:"kexecutor", "aria-label":"Исполнитель", onchange:() => { draw(store.get("tasks")); void sla(); }},
    h("option", {value:""}, "Все исполнители"));
  const filtered = () => Boolean(department) || scope.active() || Boolean(executor.value);
  const clearScope = () => { department=null; scope.reset(); executor.value = ""; reset(); };
  const clear = h("button", {type:"button", class:"plain", hidden:true, onclick:clearScope}, "Сбросить");
  const hintText = h("span");
  const hintReset = h("button", {type:"button", class:"plain", onclick:clearScope}, "Сбросить фильтры");
  const hint = h("p", {class:"kfilter-hint muted", hidden:true}, hintText, " ", hintReset);
  const bar = board.root.querySelector(".kbar");
  bar.prepend(h("div", {class:"kfilters"}, scope.area, scope.project, executor, clear));
  const deptLabel=h("p",{class:"kdept-hint muted",hidden:!department});
  bar.after(deptLabel,hint);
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
    if(!root.isConnected){cleanup();return;}
    generation++;
    executor.value="";
    board.clearScopeRows();
    board.setSla(null,false);
    completed.clear();
    loaded = loading = false;
    next = error = requestedCount = filteredCount = observedCount = null;
    draw(store.get("tasks"));
    void sla();
  }

  async function readCount(version, observation) {
    try {
      const data = await api.queueCompleted(null, {...scope.params(), count_only:"true"});
      if (generation !== version || observation !== observedCount) return;
      filteredCount = data.total ?? null;
    } catch (failure) {
      if (generation !== version || observation !== observedCount) return;
      error = failure.message;
    }
    draw(store.get("tasks"));
  }

  function drawExecutors(items) {
    const totals = new Map();
    for (const item of items) totals.set(executorOf(item), (totals.get(executorOf(item)) || 0) + 1);
    const selected = executor.value;
    if (selected && !totals.has(selected)) totals.set(selected, 0);
    const name = id => id === "-" ? "Не назначен" : id;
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
    const narrowed=scope.active();
    const observation=state.cursor??state.meta?.generatedAt??"board";
    if (!department && narrowed && observedCount!==observation) {
      observedCount=observation;
      void readCount(generation,observation);
    }
    const count=department?null:narrowed?filteredCount:state.meta?.completedCount??0;
    for (const key of completed.keys()) {
      if (state.items.has(key)) {
        completed.delete(key);
        requestedCount = null;
      }
    }
    deptLabel.hidden=!department;
    deptLabel.textContent=department?"Отдел: "+DEPT[department]+" · только подтверждённые действующие аренды. Архив по отделу недоступен.":"";
    const active = [...state.items.values()];
    const inScope = active.filter(matches);
    drawExecutors(inScope);
    const shownItems = inScope.filter(item => !executor.value || executorOf(item) === executor.value);
    if (shownItems.length) {
      hint.hidden = true;
    } else {
      hint.hidden = false;
      const narrowed=filtered();
      hintText.textContent=narrowed?"Нет задач по выбранным фильтрам.":"Открытых задач нет";
      hintReset.hidden=!narrowed;
    }
    clear.hidden = !filtered() || (!hint.hidden && !hintReset.hidden);
    const groups = groupTasks(shownItems);
    groups.done = [...completed.values()];
    const canLoad = count > 0 && (!loaded || next !== null || (count !== requestedCount && count > completed.size));
    const held = board.update(groups, { count:department?"—":count??"…", canLoad, loaded, loading, error });
    if (held && !waiting) {
      waiting = true;
      whenFree(root, () => { waiting = false; draw(store.get("tasks")); });
    }
  }

  async function loadCompleted() {
    if (loading || department) return;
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
    const id=++slaEpoch;
    if (filtered()) {
      board.setSla(null,false);
      return true;
    }
    const day = await daySla().catch(() => null);
    if (id===slaEpoch && !filtered()) {
      board.setSla(day?.development ? {...day.development, target_pct:day.target_pct} : null);
    }
    return true;
  }

  root.replaceChildren(h("p", { class: "muted" }, "Загрузка…"));
  const unsubscribe=store.subscribe("tasks", (state) => {
    if(root.isConnected) draw(state);
    else cleanup();
  });
  function applyDesktopArea(area, nextDepartment) {
    desktopArea=area;
    department=nextDepartment;
    scope.setArea(desktopArea);
    reset();
  }
  function cleanup() {
    unsubscribe();
    removeEventListener(AREA_EVENT,desktopScopeChanged);
    generation++; slaEpoch++;
  }
  function desktopScopeChanged() {
    if (!root.isConnected) cleanup();
    else if (desktopArea!==undefined) applyDesktopArea(loadArea(),department);
  }
  addEventListener(AREA_EVENT,desktopScopeChanged);
  void scope.refresh();
  sla();
  return {
    /** Фоновый сигнал уже обработало хранилище; явный вызов (кнопка, смена раздела) перечитывает. */
    refresh: ({ keepInput = false } = {}) => (keepInput ? sla() : Promise.all([store.refresh("tasks"), scope.refresh()]).then(sla)),
    aim: (params) => {
      if (["all", "personal", "work"].includes(params?.area)) {
        applyDesktopArea(params.area,deptOf(params.department));
      }
      if (params?.group) board.aim(params.group);
    },
    destroy: cleanup,
  };
}
