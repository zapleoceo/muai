/** Телефон и планшет: одна полноэкранная панель, те же экраны и действия. */
import { APPS, windowKey } from "../apps.js";
import { h } from "../dom.js";
import { icon } from "../icons.js";

export function panels(stage, { onChange }) {
  let current = null;
  let back = "home";

  function show(id, params = {}) {
    const key = windowKey(id, params);
    if (id !== "task") back = id;
    const body = h("div", { class: "body" });
    const bar = APPS[id].desktop ? null : h("header", { class: "titlebar" },
      id === "task"
        ? h("button", { type: "button", "aria-label": "Назад", onclick: () => show(back) }, icon("back"))
        : null,
      h("h2", {}, APPS[id].title));
    stage.replaceChildren(h("section", { class: "panel", "data-window": key, "aria-label": APPS[id].title }, bar, body));
    current = APPS[id].render(body, { params, open: show });
    onChange(id === "task" ? back : key);
  }

  return {
    show,
    refresh: () => current?.refresh({ keepInput: true }),
    destroy: () => stage.replaceChildren(),
  };
}
