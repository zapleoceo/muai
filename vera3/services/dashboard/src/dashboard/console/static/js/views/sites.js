/** Cloudflare в «Коннекторах»: подключение, посещаемость и Core Web Vitals из его Web Analytics. */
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

export function sites(changed) {
  let host = "zapleo.com";
  let days = 7;
  // Управление подключением доступно независимо от ответа аналитики. Её саму читаем, когда карточку открыли.
  const analytics = h("div", {});
  let view, status = "checking";
  const show = () => { view = liveView(analytics, () => api.sites(host, days), (data) => {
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
  }); };
  const connection = cloudflareSection(() => view?.refresh(), state => {
    status = !state ? "down" : state.source === "console" || state.source === "server" ? "ok" : "off";
    changed();
  });
  const node = h("div", { class: "stack", "data-section": "sites" }, connection, analytics);
  return {
    refresh: options => Promise.all([connection.refresh(options), node.isConnected && view.refresh(options)]),
    row: () => ({ key: "sites", title: "Cloudflare", sub: "Статистика сайтов", status, node() {
      if (!view) show();
      return node;
    } }),
  };
}
