/** «Ещё»: разделы, которым нет места в нижнем меню, и выход. */
import { api } from "../api.js";
import { APPS } from "../apps.js";
import { h } from "../dom.js";

export function moreView(root, { open }) {
  const items = Object.entries(APPS).filter(([id, app]) => !app.menu && id !== "task");
  const row = (label, onclick) => h("li", {}, h("button", { type: "button", class: "row-link", onclick }, h("span", { class: "row-title" }, label)));
  root.replaceChildren(h("div", { class: "page" }, h("ul", { class: "plain menu" },
    ...items.map(([id, app]) => row(app.title, () => open(id))),
    row("Выйти", async () => { await api.logout(); location.reload(); }))));
  return { refresh: () => {} };
}
