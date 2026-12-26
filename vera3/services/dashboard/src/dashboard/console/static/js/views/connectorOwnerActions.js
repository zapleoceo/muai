import { api } from "../api.js";
import { PERSONAL_ZALO } from "./connectorZaloPersonal.js";
import { rowKey } from "./connectorCatalog.js";

export function connectorOwnerActions(view, root) {
  return {
    edit(mode, row) {
      if (view.busy) return;
      if (row) view.key = rowKey(row);
      view.sequence++;
      root.removeAttribute("aria-busy");
      view.editing = mode ? {mode, row} : null;
      view.confirming = null;
      view.render();
      if (!mode) view.reveal();
      else if (row?.key === "zalo") {
        const title = root.querySelector(".connector-form h2");
        title?.focus({preventScroll:true});
        title?.scrollIntoView({block:"start"});
      } else root.querySelector(".connector-form input, .connector-form button")?.focus();
    },
    saved(id, text) {
      view.key = ["zalo", PERSONAL_ZALO, "whatsapp", "telegram"].includes(id) ? id : "listener-" + id;
      view.pending = null;
      view.editing = null;
      view.busy = false;
      view.message = text;
      view.filter = "all";
      view.refresh({keepMessage:true});
    },
    confirm(key) {
      view.confirming = key;
      view.render();
      root.querySelector(".connector-confirm button")?.focus();
    },
    check(key) { view.key = key; view.refresh({check:key}); },
    async stop(s) {
      if (view.busy || view.confirming !== s.key) return;
      view.busy = true;
      view.sequence++;
      view.render();
      try {
        await api.disconnect(s.key, s.active);
        view.pending = null;
        view.filter = "all";
        view.message = s.title + " отключён в Вере. История сохранена.";
      } catch {
        view.message = "Отключение не подтверждено. Проверьте актуальное состояние.";
      } finally {
        view.busy = false;
        view.confirming = null;
        await view.refresh({keepMessage:true});
      }
    },
  };
}
