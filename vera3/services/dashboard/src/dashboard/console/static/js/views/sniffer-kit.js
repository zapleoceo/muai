/** Shared Sniffer owner views; all source strings remain text nodes. */
import { box, h, stamp } from "../kit.js";

const figures = new Intl.NumberFormat("ru-RU");
const prices = new Intl.NumberFormat("ru-RU", { style: "currency", currency: "USD", maximumFractionDigits: 6 });
export const count = value => value == null ? "—" : figures.format(value);
export const usd = value => value == null ? "—" : prices.format(value);
export const at = value => value ? stamp(value) : "—";
export const ms = value => value == null ? "—" : value < 1000 ? count(value) + " мс" : count(value / 1000) + " с";
export const yes = value => value == null ? "—" : value ? "Да" : "Нет";
export const list = value => Array.isArray(value) ? value : [];
export const href = (part, id) => "#sniffer" + (part === "overview" ? "" : ":" + part + (id ? ":" + id : ""));
export const link = (part, id, text) => id == null ? "—" : h("a", { href: href(part, id) }, String(text ?? id));
export const heading = (title, ...items) => h("section", { class: "sn-section" }, h("h3", {}, title), ...items);
export const note = (value, tone = "") => h("p", { class: "sn-note " + tone }, value);
export const tiles = pairs => box("sn-tiles", ...pairs
  .filter(([,value]) => value != null)
  .map(([label,value]) => box("sn-tile", h("span", {}, label), h("strong", {}, String(value)))));

export function disclosure(title, ...content) {
  return h("details", { class: "sn-section sn-disclosure" }, h("summary", {}, title), ...content);
}

export function table(title, headers, records, row, options = {}) {
  const { search, status, state } = options;
  const rows = h("tbody");
  const empty = note("");
  empty.setAttribute("role", "status");
  const scroller = box("sn-overflow", h("table", { "aria-label": title },
    h("thead", {}, h("tr", {}, ...headers.map(name => h("th", { scope: "col" }, name)))), rows));
  function render() {
    const query = (state?.query ?? "").trim().toLocaleLowerCase("ru");
    const found = records.filter(record =>
      (!query || search?.(record).some(value => String(value ?? "").toLocaleLowerCase("ru").includes(query)))
      && (!state?.status || status?.(record) === state.status));
    rows.replaceChildren(...found.map(record => h("tr", {}, ...row(record).map(value =>
      h("td", {}, value instanceof Node ? value : String(value ?? "—"))))));
    scroller.hidden = found.length === 0;
    empty.hidden = found.length > 0;
    empty.textContent = records.length ? "По фильтрам ничего не найдено." : "Записей пока нет.";
  }
  const controls = box("sn-filters");
  if (search && state) {
    controls.append(h("input", {
      type: "search", value: state.query ?? "", placeholder: "Поиск", "aria-label": "Поиск · " + title,
      oninput: event => { state.query = event.target.value; render(); },
    }));
  }
  if (status && state) {
    const choices = [...new Set(records.map(status).filter(Boolean))].sort();
    const select = h("select", { "aria-label": "Статус · " + title, onchange: event => {
      state.status = event.target.value;
      render();
    } }, h("option", { value: "" }, "Все статусы"), ...choices.map(value => h("option", { value }, value)));
    if (state.status && !choices.includes(state.status)) state.status = "";
    select.value = state.status ?? "";
    controls.append(select);
  }
  render();
  return box("sn-table", controls.childElementCount ? controls : null, scroller, empty);
}

export function filterMap() {
  const byName = new Map();
  return name => {
    if (!byName.has(name)) byName.set(name, {});
    return byName.get(name);
  };
}
