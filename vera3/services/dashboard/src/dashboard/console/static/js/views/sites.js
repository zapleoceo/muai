/** Блок «Сайты» в «Коннекторах»: подключение Cloudflare, посещаемость и Core Web Vitals из его Web Analytics. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { when } from "../format.js";
import { liveView } from "../view.js";
import { cloudflareSection } from "./cloudflare.js";

const PERIODS = [1, 7, 30];
const VITALS = [
  ["lcp_ms", "LCP", "мс"], ["inp_ms", "INP", "мс"], ["cls", "CLS", ""],
  ["fcp_ms", "FCP", "мс"], ["ttfb_ms", "TTFB", "мс"],
];

function figure(value, caption) {
  return h("div", { class: "figure" }, h("b", {}, value), h("span", { class: "muted" }, caption));
}

function top(title, items) {
  const rows = items.map((item) => h("tr", {},
    h("td", {}, item.name), h("td", {}, String(item.views)), h("td", {}, String(item.visits))));
  return h("section", {}, h("h3", {}, title), rows.length
    ? h("table", { class: "counts" },
      h("thead", {}, h("tr", {}, h("th", {}, ""), h("th", {}, "просмотры"), h("th", {}, "визиты"))),
      h("tbody", {}, ...rows))
    : h("p", { class: "muted" }, "Нет данных"));
}

function vitals(data) {
  if (data.vitals_error) return h("p", { class: "error" }, data.vitals_error);
  if (!data.vitals) return h("p", { class: "muted" }, "Нет данных");
  return h("div", { class: "figures" }, ...VITALS.map(([key, name, unit]) => {
    const value = data.vitals[key];
    const text = value === null ? "—" : unit ? `${Math.round(value)} ${unit}` : value.toFixed(2);
    return figure(text, `${name}, p75`);
  }));
}

export function sitesSection() {
  let host = "zapleo.com";
  let days = 7;
  // Управление подключением доступно независимо от ответа аналитики.
  const analytics = h("div", {});
  const view = liveView(analytics, () => api.sites(host, days), (data) => {
    if (!data.available) return [h("p", { class: "muted" }, data.hint)];
    const select = h("select", { "aria-label": "Сайт", onchange: () => { host = select.value; view.refresh(); } },
      ...[...new Set([host, ...data.hosts])].map((name) =>
        h("option", { value: name, selected: name === host }, name)));
    const periods = h("div", { class: "toolbar", role: "group", "aria-label": "Период" }, select,
      ...PERIODS.map((n) => h("button", {
        type: "button", class: "plain", "aria-pressed": n === days,
        onclick: () => { days = n; view.refresh(); },
      }, `${n} дн`)));
    return [h("div", { class: "page" },
      h("div", { class: "row between wrap" }, periods, h("div", { class: "figures" },
        figure(String(data.visits), "визиты"), figure(String(data.views), "просмотры"))),
      h("div", { class: "site-tables" }, top("Страницы", data.pages),
        top("Источники", data.referrers), top("Страны", data.countries)),
      h("section", {}, h("h3", {}, "Скорость загрузки"), vitals(data)),
      h("p", { class: "faint" }, `Данные Cloudflare на ${when(data.fetched_at)}.`))];
  });
  const connection = cloudflareSection(() => view.refresh());
  const node = h("section", { class: "connector-page", "data-section": "sites", "aria-label": "Сайты и Cloudflare" },
    h("h2", { tabIndex: -1 }, "Сайты и Cloudflare"),
    h("p", { class: "muted" }, "Посещаемость и скорость ваших сайтов. Данные даёт Cloudflare, поэтому он подключается здесь же."),
    connection, analytics);
  return { node, refresh: options => Promise.all([connection.refresh(options), view.refresh(options)]) };
}
