import { api } from "../api.js";
import { preserve } from "../preserve.js";
import { h } from "../dom.js";
import { PERSONAL_ZALO } from "./connectorZaloPersonal.js";
import { rowKey, descriptions, states, attention, connected, btn } from "./connectorCatalog.js";

export async function refreshConnectors(view, root, {keepInput = false, check, keepMessage = false} = {}) {
  if (view.busy || view.editing || (keepInput && (root.querySelector("details[open]") || view.confirming || view.pending || Date.now() - view.last < 30000))) return;
  const current = ++view.sequence, lastBefore = view.last;
  view.confirming = null;
  if (!keepMessage) view.message = "";
  root.setAttribute("aria-busy", "true");
  try {
    const data = await api.connectors();
    if (current !== view.sequence) return;
    view.rows = data.filter(s => ["zalo", PERSONAL_ZALO].includes(s.key) || Object.hasOwn(descriptions, s.key));
    if (view.key === "listener") {
      const first = view.rows.find(s => s.key === "listener" && connected(s)) || view.rows.find(s => s.key === "listener");
      if (first) view.key = rowKey(first);
    }
    view.last = Date.now();
    view.failure = false;
    const key = check || view.pending;
    if (key) {
      const s = view.rows.find(row => rowKey(row) === key);
      if (s) view.message = s.title + " · " + states[s.state] + ". " + (view.pending ? "Сверьте результат входа в открытой вкладке." : "");
      view.pending = null;
      view.filter = "all";
    }
  } catch {
    if (current !== view.sequence) return;
    view.rows = [];
    view.failure = true;
    view.message = "Не удалось проверить подключения. Повторите обновление.";
  } finally {
    if (current === view.sequence) {
      root.removeAttribute("aria-busy");
      if (keepInput) preserve(root, view.render);
      else view.render();
      if (view.key && (!keepInput || !lastBefore)) view.reveal();
    }
  }
}

/** Только наблюдаемые сбои и незаконченные проверки. Никаких записей в Room. */
export function connectorAlerts(open) {
  const slot = h("div", {class:"connector-alerts"});
  api.connectors().then(rows => {
    for (const s of rows.filter(attention)) {
      slot.append(btn(s.title + " · " + states[s.state], () => open("connectors", {key:rowKey(s)})));
    }
  }).catch(() => {}); // Сбой сводки не должен закрывать доступ к задачам.
  return slot;
}
