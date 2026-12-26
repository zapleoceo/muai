/** «Спросить Веру»: вопрос, ответ и события, на которых он основан. */
import { api, box, button, fill, h, stamp, sub } from "../kit.js";
import { eventWindow } from "./vera-event.js";

export function searchView(root) {
  const question = h("input", { type: "search", maxLength: 1000, minLength: 2, required: true,
    placeholder: "Что вы хотите узнать у Веры?", "aria-label": "Вопрос" });
  const send = h("button", { type: "submit", class: "primary" }, "Спросить");
  const result = h("div", { class: "stack", "aria-live": "polite" });
  let busy = false;
  const form = h("form", { class: "toolbar", onsubmit: async (event) => {
    event.preventDefault();
    if (busy) return;
    busy = true;
    send.disabled = true;
    result.replaceChildren(h("p", { class: "muted" }, "Вера ищет ответ…"));
    try {
      const data = await api("vera/search", { q: question.value.trim() },
        { ms: 95000, write: false }); // поиск отвечает до 90 с
      fill(result,
        h("div", { class: "story-text" }, data.answer || "Ответа нет"),
        data.sources.length > 0 && box("stack", h("h2", {}, "На чём основан ответ"),
          h("ul", { class: "rows" }, ...data.sources.map((s) => h("li", {},
            button(`${s.headline} · ${s.source_title}`, () => eventWindow(s.event_id), "row-link"),
            sub([stamp(s.occurred_at), s.snippet].filter(Boolean).join(" · ")))))),
        sub(`${data.provider || "—"} · найдено событий: ${data.found}`));
    } catch (error) {
      result.replaceChildren(h("p", { class: "error", role: "alert" }, error.message));
    } finally {
      busy = false;
      send.disabled = false;
    }
  } }, question, send);
  root.replaceChildren(h("div", { class: "page vera-page" }, h("h1", {}, "Спросить Веру"), form, result));
  return { refresh: () => true };
}
