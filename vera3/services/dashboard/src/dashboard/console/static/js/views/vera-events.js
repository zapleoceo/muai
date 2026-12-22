/** «События»: всё, что Вера приняла, с фильтрами по источнику, состоянию и тексту. */
import { api, box, button, h, sub, stamp } from "../kit.js";
import { eventWindow } from "./vera-event.js";

export function eventsView(root, { open } = {}) {
  const source = h("select", { "aria-label": "Источник" }, h("option", { value: "" }, "Все источники"));
  const status = h("select", { "aria-label": "Состояние" }, h("option", { value: "" }, "Любое состояние"));
  const text = h("input", { type: "search", maxLength: 200, placeholder: "Текст события", "aria-label": "Текст" });
  const list = h("ul", { class: "rows" });
  const more = h("div", {});
  const note = h("p", { class: "muted", role: "status" });
  let sequence = 0;
  let known = false;

  function fillFilters(data) {
    if (known || (data.sources.length === 0 && data.statuses.length === 0)) return;
    known = true;
    source.append(...data.sources.map((s) => h("option", { value: s.key }, `${s.title} · ${s.count}`)));
    status.append(...data.statuses.map((s) => h("option", { value: s.key }, s.label)));
  }

  function row(item) {
    const show = () => eventWindow(item.id, (entity) => open?.("vera-people", { focus: entity }));
    return h("li", {}, box("row between wrap",
      button(`${item.who}${item.venue ? " · " + item.venue : ""}`, show, "text"),
      sub(`${item.source_title} · ${stamp(item.occurred_at)} · ${item.status_label}`)),
    item.text && sub(item.text));
  }

  async function load(before = "") {
    const current = ++sequence;
    const query = new URLSearchParams({ limit: "50" });
    for (const [key, value] of [["source", source.value], ["status", status.value], ["q", text.value.trim()],
      ["before", before]]) if (value) query.set(key, value);
    note.textContent = "Загрузка…";
    try {
      const data = await api(`vera/events?${query}`);
      if (current !== sequence) return;
      fillFilters(data);
      if (!before) list.replaceChildren();
      list.append(...data.items.map(row));
      note.textContent = data.timed_out ? "Слишком долгий поиск: уточните запрос или выберите источник."
        : list.children.length === 0 ? "Событий не нашлось." : "";
      more.replaceChildren(...(data.next_before ? [button("Показать ещё", () => load(data.next_before), "plain")] : []));
    } catch (error) {
      if (current === sequence) note.textContent = error.message;
    }
  }

  let timer;
  const reload = () => { clearTimeout(timer); timer = setTimeout(() => load(), 250); };
  source.onchange = status.onchange = () => load();
  text.oninput = reload;
  root.replaceChildren(h("div", { class: "page vera-page" }, h("h1", {}, "События"),
    box("toolbar", source, status, text), note, list, more));
  load();
  return { refresh: ({ keepInput = true } = {}) => {
    if (keepInput) return true;
    clearTimeout(timer);
    return load();
  } };
}
