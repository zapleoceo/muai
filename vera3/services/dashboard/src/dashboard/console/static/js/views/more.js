/** «Ещё» на телефоне: экраны, которым нет места в нижней панели, и выход. */
import { api } from "../api.js";
import { APPS } from "../apps.js";
import { h } from "../dom.js";
import { icon } from "../icons.js";

export function moreView(root, { open }) {
  const items = Object.entries(APPS).filter(([id, app]) => !app.menu && id !== "task");
  root.replaceChildren(h("div", { class: "menu" },
    ...items.map(([id, app]) => h("button", { type: "button", onclick: () => open(id) }, icon(app.icon), app.title)),
    h("button", { type: "button", onclick: async () => { await api.logout(); location.reload(); } }, icon("logout"), "Выход")));
  return { refresh: () => {} };
}
