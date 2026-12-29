import { h } from "../kit.js";

export function poolTable(title, columns, rows) {
  for (const row of rows) {
    if (row.cells.length !== columns.length) continue;
    columns.forEach((name, i) => { row.cells[i].dataset.label = name; });
  }
  return h("div", { class: "bp-scroll", tabIndex: 0, role: "region", "aria-label": title },
    h("table", { class: "bp-table", "aria-label": title },
      h("thead", {}, h("tr", {}, ...columns.map((name, i) =>
        h("th", { scope: "col", class: i === 0 ? "bp-first" : "" }, name)))),
      h("tbody", {}, ...rows)));
}

export function poolRow(...cells) {
  return h("tr", {}, h("th", { scope: "row", class: "bp-first" }, cells[0]),
    ...cells.slice(1).map(cell => h("td", {}, cell)));
}
