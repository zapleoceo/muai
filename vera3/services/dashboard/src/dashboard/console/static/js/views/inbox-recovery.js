/** Recover only the one explicitly selected event. No message bodies here. */
import { api } from "../api.js";
import { h } from "../dom.js";

export function recovery(root, ctx) {
  const summary = h("summary", {}, "Остаток разбора");
  const list = h("div");
  const status = h("div", {role: "status"});
  const box = h("details", {class: "inbox-recovery"}, summary, status, list);
  root.replaceChildren(box);
  let request, destroyed = false, busy = false, cursor = 0;
  const pages = [];
  async function refresh() {
    if (destroyed || busy || request || box.contains(document.activeElement)) return;
    request = new AbortController();
    try {
      const data = await api.inboxRecovery(cursor, request.signal);
      if (destroyed) return;
      box.hidden = !data.items.length && !data.more && !cursor;
      summary.textContent = "Остаток разбора · " + data.items.length + (data.more ? "+" : "");
      list.replaceChildren();
      for (const entry of data.items) {
        const action = h("button", {type: "button", disabled: !entry.can_retry,
          onclick: async () => {
            if (busy) return;
            action.disabled = busy = true;
            try {
              await api.retryInbox(entry.event_id);
              status.textContent = "Входящее №" + entry.event_id + " поставлено в очередь";
              row.remove();
            } catch (error) {
              status.textContent = error.message;
              action.disabled = false;
            } finally {
              busy = false;
              refresh();
            }
          }}, entry.can_retry ? "Повторить разбор" : "Разбор приостановлен");
        const close = h("button", {type: "button",
          onclick: async () => {
            if (busy) return;
            close.disabled = busy = true;
            try {
              await api.closeInboxWithoutTask(entry.event_id);
              status.textContent = "Входящее №" + entry.event_id + " закрыто без задачи";
              row.remove();
            } catch (error) {
              status.textContent = error.message;
              close.disabled = false;
            } finally {
              busy = false;
              refresh();
            }
          }}, "Закрыть без задачи");
        const row = h("p", {}, h("a", {href: "#event:" + entry.event_id}, "№" + entry.event_id),
          " · " + entry.reason + " ", !entry.final && action, entry.can_close && close);
        list.append(row);
      }
      if (cursor) list.append(h("button", {type: "button", onclick: () => {
        cursor = pages.pop() || 0;
        list.replaceChildren();
        refresh();
      }}, "Назад"));
      if (data.more) list.append(h("button", {type: "button", onclick: () => {
        pages.push(cursor);
        cursor = data.next;
        list.replaceChildren();
        refresh();
      }}, "Следующие"));
    } catch (error) {
      if (!destroyed) {
        box.hidden = false;
        summary.textContent = "Остаток разбора недоступен";
        status.textContent = error.message;
      }
    } finally {
      request = null;
    }
  }
  refresh();
  return {refresh, destroy() {
    destroyed = true;
    request?.abort();
    box.remove();
  }};
}
