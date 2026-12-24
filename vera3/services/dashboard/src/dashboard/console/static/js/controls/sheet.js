/** Окно с формой поверх Пульта: заголовок, крестик, поля и кнопки внизу. Без «Назад» и
 * «Развернуть» — их место в боковой карточке, а не в форме. */
import { h } from "../dom.js";
import { closePopup } from "./popup.js";

/** @returns {HTMLElement} тело окна; закрыть — `closest("dialog").close()` */
export function sheet(title, closeIcon, ...kids) {
  const body = h("div", { class: "body" }, ...kids);
  const dlg = h("dialog", { class: "sheet", "aria-label": title });
  dlg.append(h("header", {}, h("h2", {}, title),
    h("button", { type: "button", class: "tool", "aria-label": "Закрыть", title: "Закрыть",
      onclick: () => dlg.close() }, closeIcon)), body);
  dlg.addEventListener("close", () => { closePopup(); dlg.remove(); });
  // Escape закрывает только это окно, а не карточку под ним.
  dlg.addEventListener("keydown", event => { if (event.key === "Escape") event.stopPropagation(); });
  document.body.append(dlg);
  dlg.showModal();
  return body;
}
