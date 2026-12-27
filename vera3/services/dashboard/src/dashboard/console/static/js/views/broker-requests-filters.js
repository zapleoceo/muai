// Header controls: only the selected column's typed filters and sort, no persistent form above the table.
import { box, button, dialogSheet, getStored, h, input, label, remember, select, sub } from "../kit.js";
import { columns, modes, periods, states } from "./broker-requests-words.js";

const preference = "broker-request-columns";
const field = (caption, name, type = "text", extra = {}) =>
  label(caption, input("", { name, type, maxLength: 120, ...extra }));
const pick = (caption, name, options) => {
  const control = select(options);
  control.name = name;
  control.setAttribute("aria-label", caption);
  return label(caption, control);
};
const metric = (caption, name, step = "1") => [
  field(caption + " от", name + "_min", "number", { min: 0, step }),
  field(caption + " до", name + "_max", "number", { min: 0, step }),
];
const specs = {
  time: [["range", "from", "to"], () => [pick("Период", "range", periods),
    field("С даты", "from", "date"), field("По дату", "to", "date")]],
  id: [["request_id", "label"], () => [field("ID запроса", "request_id", "text", { maxLength: 64 }), field("Метка", "label")]],
  project: [["project_name", "workflow", "capability"], () => [field("Проект", "project_name"),
    field("Сценарий", "workflow"), field("Назначение", "capability")]],
  type: [["request_kind", "type"], () => [pick("Режим запуска", "request_kind",
    [["", "Все"], ["queued", "Все задания очереди"], ...Object.entries(modes).map(([kind, [name]]) => [kind, name])])]],
  status: [["status"], () => [pick("Статус", "status",
    [["", "Все"], ...["ok", "failed", "pending", "running", "cancelled"].map(k => [k, states(k)])])]],
  provider: [["provider_name"], () => [field("Провайдер", "provider_name")]],
  model: [["model_name"], () => [field("Модель", "model_name")]],
  latency: [["latency_min", "latency_max"], () => metric("Время ответа, мс", "latency")],
  tokens: [["tokens_min", "tokens_max"], () => metric("Токены", "tokens")],
  cost: [["cost_min", "cost_max"], () => metric("Стоимость, USD", "cost", "any")],
};
const keys = Object.values(specs).flatMap(([names]) => names);
const enabled = (query, key) => specs[key][0].some(name =>
  query.has(name) && (name !== "range" || query.get(name) !== "all"));

export function requestControls(s, { changed, columnsChanged, reset, zone }) {
  const stored = getStored(preference, null);
  s.visible = columns.map(([key]) => key).filter(key => !Array.isArray(stored) || stored.includes(key));
  if (!s.visible.length) s.visible = columns.map(([key]) => key);
  const visible = () => columns.filter(([key]) => s.visible.includes(key));
  const hidden = box("row wrap breq-active");
  const clear = button("Сбросить фильтры", reset, "plain");
  const pickColumns = button("Колонки", chooseColumns, "plain", "settings");
  const toolbar = box("row wrap breq-controls", pickColumns, clear, hidden);
  const headers = columns.map(([key, name]) => {
    const mark = h("span", { "aria-hidden": true, class: "breq-header-mark" });
    const trigger = h("button", { type: "button", class: "breq-sort", "aria-haspopup": "dialog",
      "aria-label": name, onclick: () => edit(key) }, h("span", {}, name), " ", mark);
    return h("th", { scope: "col", "data-column": key }, trigger);
  });

  function closeMenu() {
    if (s.menu?.open) s.menu.close();
    s.menu = null;
  }
  function sheet(title, form) {
    closeMenu();
    s.menu = dialogSheet(title, form).closest("dialog");
  }
  function applyFilters(key, form) {
    const next = new URLSearchParams(s.query);
    for (const name of specs[key][0]) next.delete(name);
    if (form) for (const [name, value] of new FormData(form)) {
      if (name === "request_kind" && value === "queued") next.set("type", "job");
      else if (value.trim()) next.set(name, value.trim());
    }
    if (!next.has("range")) next.set("range", "all");
    if (key === "time" && !form) s.filterZone = zone;
    s.query = next;
    closeMenu();
    changed();
  }
  function edit(key) {
    const name = columns.find(([id]) => id === key)[1];
    const setSort = dir => {
      s.sort = key;
      s.dir = dir;
      closeMenu();
      changed();
    };
    const form = h("form", { class: "stack breq-column-form", onsubmit: event => {
      event.preventDefault();
      const [low, high] = key === "time" ? ["from", "to"] : [key + "_min", key + "_max"];
      const lower = form.elements.namedItem(low), upper = form.elements.namedItem(high);
      if (lower?.value && upper?.value && (key === "time" ? lower.value > upper.value :
          Number(lower.value) > Number(upper.value))) {
        upper.setCustomValidity("Конец диапазона должен быть не меньше начала.");
        upper.reportValidity();
        return;
      }
      applyFilters(key, form);
    }, onchange: event => {
      if (key !== "time") return;
      if (event.target.name === "range") {
        form.elements.namedItem("from").value = "";
        form.elements.namedItem("to").value = "";
      } else if (["from", "to"].includes(event.target.name)) {
        form.elements.namedItem("range").value = "all";
      }
    }, oninput: () => {
      for (const control of form.elements) control.setCustomValidity?.("");
    } },
    box("row wrap breq-order",
      h("button", { type: "button", class: "plain", "aria-pressed": String(s.sort === key && s.dir === "asc"),
        onclick: () => setSort("asc") }, "По возрастанию ↑"),
      h("button", { type: "button", class: "plain", "aria-pressed": String(s.sort === key && s.dir === "desc"),
        onclick: () => setSort("desc") }, "По убыванию ↓")),
    ...specs[key][1](),
    key === "time" && sub("Даты · " + (s.filterZone || zone)),
    box("end row wrap", button("Очистить", () => applyFilters(key), "plain"),
      h("button", { type: "submit", class: "primary" }, "Применить")));
    for (const control of form.elements) if (control.name && s.query.has(control.name)) {
      control.value = s.query.get(control.name);
    }
    if (key === "type" && s.query.get("type") === "job" && !s.query.has("request_kind")) {
      form.elements.namedItem("request_kind").value = "queued";
    }
    sheet(name, form);
  }

  function chooseColumns() {
    const options = columns.map(([key, name]) => h("label", { class: "breq-column-pick" },
      h("input", { type: "checkbox", name: key, checked: s.visible.includes(key), onchange: check }), name));
    const apply = h("button", { type: "submit", class: "primary" }, "Готово");
    const form = h("form", { class: "stack breq-column-form", onsubmit: event => {
      event.preventDefault();
      const next = columns.map(([key]) => key).filter(key => form.elements.namedItem(key).checked);
      if (!next.length) return;
      s.visible = next;
      remember(preference, next);
      closeMenu();
      columnsChanged();
    } }, ...options, box("end row wrap",
      button("Все колонки", () => { for (const option of options) option.firstChild.checked = true; check(); }, "plain"), apply));
    function check() { apply.disabled = !options.some(option => option.firstChild.checked); }
    sheet("Колонки таблицы", form);
  }

  function paint() {
    headers.forEach((header, index) => {
      const [key, name] = columns[index], sorted = key === s.sort, active = enabled(s.query, key);
      header.hidden = !s.visible.includes(key);
      header.setAttribute("aria-sort", sorted ? (s.dir === "asc" ? "ascending" : "descending") : "none");
      const trigger = header.firstElementChild;
      trigger.dataset.filtered = String(active);
      trigger.title = name + (active ? " · фильтр включён" : "") + " · фильтр и сортировка";
      trigger.setAttribute("aria-description", active ? "Фильтр включён" : "Фильтр и сортировка");
      trigger.lastElementChild.textContent = (sorted ? (s.dir === "asc" ? "↑" : "↓") : "⌄") + (active ? " •" : "");
    });
    clear.hidden = !columns.some(([key]) => enabled(s.query, key)) && s.sort === "time" && s.dir === "desc";
    hidden.replaceChildren(...columns.filter(([key]) => !s.visible.includes(key) &&
        (enabled(s.query, key) || key === s.sort)).map(([key, name]) =>
      button(name + (enabled(s.query, key) ? " · фильтр" : "") +
        (key === s.sort ? (s.dir === "asc" ? " ↑" : " ↓") : ""), () => edit(key), "plain")));
  }

  function aim(filters) {
    s.query = new URLSearchParams({ range: "all" });
    for (const [key, value] of Object.entries(filters)) if (value != null && String(value).trim()) {
      const name = key === "type" && value !== "job" ? "request_kind" : key;
      if (keys.includes(name)) s.query.set(name, String(value));
    }
  }
  return { headers, toolbar, visible, paint, aim, closeMenu };
}
