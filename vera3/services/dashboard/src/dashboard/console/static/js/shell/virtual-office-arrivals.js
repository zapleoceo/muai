/** Две подробности в общей панели сцены. Читаются только после выбора участка или журнала. */
import { h } from "../dom.js";
import { when } from "../format.js";
import { api } from "../kit.js";
import { activityFeed } from "../store.js";
import { actorName } from "../ui.js";

export function officeArrivals(ctx, panel) {
  const state = {id:null, feed:null, list:null, error:false, request:0};
  const visible = () => panel.root.isConnected && !document.hidden && !panel.root.closest("#launcher[hidden], [data-covered]");

  function events() {
    const cards = (state.list?.items ?? []).map(event => ({
      room:"activity", id:event.task_id + ":" + event.id, title:event.title || event.task_id,
      word:h("span", {}, h("b", {}, event.agent && actorName(event) || "Офис"), " · ", event.label, " · ", when(event.at),
        event.text && h("span", {class:"event-progress"}, event.text)),
      stage:event.kind, open:() => ctx.task(event.room, event.task_id),
    }));
    panel.show("events", {
      title:"События задач", cards, search:cards.length > 0,
      empty:state.error ? "Журнал сейчас недоступен." : state.list ? "Пока нет событий." : "Загружаю события…",
      source:state.error ? "Не удалось обновить журнал." : state.list ? "Обновлено " + when(state.list.generated_at) : "",
      jump:() => ctx.open("office", "office-journal"),
    });
  }

  async function readEvents() {
    const request = ++state.request;
    try {
      const list = await activityFeed(() => api("activity"));
      if (request !== state.request) return;
      state.list = list;
      state.error = false;
    } catch (error) {
      if (request !== state.request) return;
      if ([401,403].includes(error?.status)) state.list = null;
      state.error = true;
    }
    events();
    return !state.error;
  }

  async function readInbox() {
    const request = ++state.request;
    const note = h("p", {class:"vo-note", role:"status"}, "Загружаю ход обработки…");
    panel.root.append(note);
    state.feed = {root:note, stop:() => {}};
    try {
      const {inboxActivity} = await import("../views/inbox-feed.js");
      if (request !== state.request || !panel.root.isConnected) return;
      state.feed = inboxActivity(panel.root.closest("#launcher") ?? panel.root);
      note.replaceWith(state.feed.root);
    } catch {
      if (request === state.request) note.textContent = "Не удалось загрузить ход обработки. Откройте участок ещё раз.";
    }
  }

  function refresh(force=false) {
    if (!visible()) return;
    if (state.id === "events") return readEvents();
    // Подписка сама получает изменения. Повторное чтение нужно только по явной команде.
    if (force && state.id === "in") return state.feed?.refresh?.();
  }

  function select(id) {
    state.request++;
    state.feed?.stop();
    state.feed?.root.remove();
    state.feed = state.list = null;
    state.id = id;
    state.error = false;
    if (id === "in") void readInbox();
    if (id === "events") void refresh();
  }

  return {select, events, refresh, destroy:() => select(null)};
}
