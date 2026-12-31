/** The task board and its live search share the same card renderer. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { whenFree } from "../keyed.js";
import { groupTasks, store, taskKey } from "../store.js";
import { clearStale, showStale } from "../stale.js";
import { kanbanBoard } from "./kanban.js";
import { watchRevisions } from "./revision.js";

const SEARCH_DELAY_MS = 220;

export function tasksView(root, ctx) {
  const board = kanbanBoard({firstColumn: ctx.params?.group ?? null, open: ctx.open, loadCompleted});
  const search = h("input", {class: "ksearch", type: "search", "aria-label": "Поиск задач",
    placeholder: "Поиск задач", maxLength: 200, autocomplete: "off", oninput: searchChanged});
  const notice = h("span", {role: "status"});
  const more = h("button", {type: "button", class: "ghost", onclick: loadMore}, "Показать ещё");
  const footer = h("div", {class: "ksearch-footer muted", hidden: true}, notice, more);
  const bar = board.root.querySelector(".kbar");
  bar.append(search);
  bar.after(footer);

  const completed = new Map();
  let archiveNext = null, archiveError = null, archiveTotal = null, archiveLoaded = false, archiveBusy = false;
  let archiveRequestedCount = null;
  let hits = new Map(), searchDepth = 0, refreshPending = false;
  let query = "", searchNext = null, searchError = null, searchTotal = 0, searchBusy = false;
  let timer = null, request = null, generation = 0, observedCursor = null;
  let mounted = false, destroyed = false, waiting = false;

  function draw(state) {
    if (destroyed) return;
    if (!state.ready) {
      if (state.error) root.replaceChildren(h("p", {class: "error load-error", role: "alert"}, state.error.message));
      return;
    }
    if (!mounted) {
      root.replaceChildren(board.root);
      mounted = true;
    }
    if (state.error) showStale(root, state.at, () => store.refresh("tasks"));
    else clearStale(root);
    footer.hidden = !query;
    let groups, archive;
    if (query) {
      groups = groupTasks(hits.values(), {archive: true});
      groups.done = [...hits.values()].filter(item => item.board_stage
        ? item.board_stage === "done" : ["done", "cancelled"].includes(item.state));
      notice.textContent = searchError?.message || (searchBusy && !hits.size ? "Ищем…" : searchTotal ? "Найдено: " + searchTotal : "Ничего не найдено");
      more.hidden = !searchNext && !searchError;
      more.disabled = searchBusy;
      more.textContent = searchError ? "Повторить" : "Показать ещё";
    } else {
      for (const key of completed.keys()) {
        if (state.items.has(key)) {
          completed.delete(key);
          archiveRequestedCount = null;
        }
      }
      groups = groupTasks(state.items.values());
      groups.done = [...completed.values()];
      const count = state.meta?.completedCount ?? archiveTotal ?? completed.size;
      const canLoad = count > 0 && (!archiveLoaded || archiveNext !== null
        || (archiveRequestedCount !== count && count > completed.size));
      archive = {count, canLoad,
        loaded: archiveLoaded, loading: archiveBusy, error: archiveError};
    }
    if (board.update(groups, archive) && !waiting) {
      waiting = true;
      whenFree(root, () => { waiting = false; draw(store.get("tasks")); });
    }
  }

  function cancelSearch() {
    clearTimeout(timer);
    request?.abort();
    request = null;
    generation++;
  }

  function scheduleSearch(refresh = null) {
    searchBusy = true;
    const revision = generation;
    timer = setTimeout(() => fetchSearch(revision, null, refresh), SEARCH_DELAY_MS);
  }

  function refreshSearch() {
    if (!refreshPending || searchBusy || searchError) return;
    refreshPending = false;
    scheduleSearch({hits: new Map(), remaining: searchDepth});
  }

  function searchChanged() {
    const next = search.value.trim();
    if (next === query) return;
    cancelSearch();
    query = next;
    hits.clear();
    searchNext = searchError = null;
    searchDepth = searchTotal = 0;
    searchBusy = refreshPending = false;
    board.clearScopeRows();
    if (query) scheduleSearch();
    draw(store.get("tasks"));
  }

  async function fetchSearch(revision, before, refresh = null) {
    const controller = new AbortController();
    request = controller;
    searchBusy = true;
    searchError = null;
    draw(store.get("tasks"));
    try {
      const target = refresh?.hits ?? hits;
      for (;;) {
        const data = await api.queueSearch(query, before, controller.signal);
        if (revision !== generation || destroyed) return;
        if (!Array.isArray(data?.items) || !Number.isFinite(data.total)) throw new Error("Неполный ответ поиска");
        for (const item of data.items) target.set(taskKey(item), item);
        const next = data.next ?? null;
        if (refresh && --refresh.remaining > 0 && next) {
          before = next;
          continue;
        }
        hits = target;
        if (!refresh) searchDepth++;
        searchNext = next;
        searchTotal = data.total;
        break;
      }
    } catch (error) {
      if (revision === generation && !destroyed) searchError = {message: error.message, before, refresh};
    } finally {
      if (revision === generation && !destroyed) {
        request = null;
        searchBusy = false;
        refreshSearch();
        draw(store.get("tasks"));
      }
    }
  }

  function loadMore() {
    if (searchBusy || !query) return;
    if (searchError) void fetchSearch(generation, searchError.before, searchError.refresh);
    else if (searchNext) void fetchSearch(generation, searchNext);
  }

  async function loadCompleted() {
    if (archiveBusy) return;
    const before = archiveNext;
    archiveBusy = true;
    archiveError = null;
    draw(store.get("tasks"));
    try {
      const data = await api.queueCompleted(before);
      if (destroyed) return;
      for (const item of data.items) completed.set(taskKey(item), item);
      archiveTotal = data.total ?? archiveTotal;
      const count = store.get("tasks").meta?.completedCount ?? archiveTotal ?? completed.size;
      archiveNext = completed.size < count ? (data.next ?? null) : null;
      if (before === null) archiveRequestedCount = count;
      archiveLoaded = true;
    } catch (error) {
      if (!destroyed) archiveError = error.message;
    } finally {
      archiveBusy = false;
      draw(store.get("tasks"));
    }
  }

  root.replaceChildren(h("p", {class: "muted"}, "Загрузка…"));
  const stop = watchRevisions(root, () => store.refresh("tasks"));
  const unsubscribe = store.subscribe("tasks", (state) => {
    if (!root.isConnected) {
      cleanup();
      return;
    }
    if (query && observedCursor !== null && observedCursor !== state.cursor) {
      refreshPending = true;
      refreshSearch();
    }
    observedCursor = state.cursor ?? null;
    draw(state);
  });

  function cleanup() {
    if (destroyed) return;
    destroyed = true;
    cancelSearch();
    stop();
    unsubscribe();
  }

  return {
    ready: store.current("tasks"),
    refresh: ({keepInput = false, repaint = false} = {}) => {
      if (!keepInput) return store.refresh("tasks");
      if (repaint) draw(store.get("tasks"));
      return true;
    },
    aim: (params) => { if (params?.group) board.aim(params.group); },
    destroy: cleanup,
  };
}
