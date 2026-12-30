/** Действия владельца в карточке аккаунта: формы, проверка и отключение. */
import { api } from "../api.js";
import { deviceForm } from "./connectorDevices.js";
import { whatsappForm } from "./connectorWhatsApp.js";
import { zaloForm } from "./connectorZalo.js";
import { PERSONAL_ZALO, personalZaloForm } from "./connectorZaloPersonal.js";

const formOf = ({mode, row}) => mode === "whatsapp" ? whatsappForm : mode === PERSONAL_ZALO ? personalZaloForm
  : row?.key === "zalo" ? zaloForm : deviceForm;

export function connectorOwnerActions(view) {
  return {
    edit(mode, row) {
      if (view.busy) return;
      view.sequence++;
      view.confirming = null;
      view.message = "";
      view.editing = mode ? {mode, row} : null;
      if (!mode) return view.render();
      const body = view.body(), form = formOf(view.editing)(view);
      Object.assign(view.editing, {form, key:body.dataset.connector});
      body.replaceChildren(form);
      body.parentElement.scrollTop = 0;
      form.querySelector("input, button").focus({preventScroll:true});
    },
    saved(key, text) {
      view.pending = view.editing = null;
      view.busy = false;
      view.message = text;
      if (view.body()) view.retarget(key);
      view.refresh({keepMessage:true});
    },
    confirm(key) {
      view.confirming = key;
      view.render();
      view.body()?.querySelector(".connector-confirm button")?.focus();
    },
    check:key => view.refresh({check:key}),
    async stop(s) {
      if (view.busy) return;
      view.busy = true;
      view.sequence++;
      view.render();
      try {
        await api.disconnect(s.key, s.active);
        view.pending = null;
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
