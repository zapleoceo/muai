/** Схема потока входящих: Входящие, диспетчер и исполнители по аккаунтам. */
import { h } from "../dom.js";
import { icon } from "../kit.js";
import { dispatcherRules, queueEditor } from "./agent-management.js";
import { dispatcherCard, dispatcherSwitch } from "./agents-dispatcher-card.js";
import { financierCard } from "./agents-financier-card.js";
import { SOURCE, accountTitle } from "./agents-screen-data.js";
import { bar, sessionCard } from "./agents-sessions.js";

function routeNode(label, detail, symbol, open) {
  return h("button", { class: "ag-node ag-node-head", type: "button", onclick: open },
    h("span", { class: "ag-route-icon", "aria-hidden": "true" }, icon(symbol, 20)),
    h("span", { class: "ag-node-copy" }, h("strong", {}, label), h("small", {}, detail)), icon("next", 14));
}

export function agentFlow(data, active, now, open, reload, saved, registry) {
  const cards = list => {
    const groups = new Map();
    for (const p of list) {
      const a = p.account;
      const shared = (a?.provider && a.label && a.key!==null) || (a?.broker_account && a.key);
      const g = shared ? a : { ...a };
      if (!groups.has(g)) groups.set(g, []);
      groups.get(g).push(p);
    }
    return h("div", { class: "ag-groups" }, ...Array.from(groups, ([g, members]) =>
      h("section", { class: "ag-group", "data-key": "group:"+members[0].reference },
        h("h3", {}, accountTitle(g) || "Аккаунт не подтверждён"),
        g?.limits_source && h("small", { class: "muted" }, SOURCE[g.limits_source] || g.limits_source),
        ...(g?.windows || []).map(bar),
        h("div", { class: "ag-people-grid" }, ...members.map(p => sessionCard(p, now, open))))));
  };
  const incoming = data.dispatcher.available ? `В очереди ${data.dispatcher.queue}` : "Очередь недоступна";
  return h("section", { class: "ag-flow", "aria-label": "Маршрут входящих" },
    routeNode("Входящие", incoming, "links", () => open("inbox")),
    h("div", { class: "ag-dispatch" }, dispatcherCard(data.dispatcher, now, data.dispatcherChain),
      dispatcherSwitch(data.dispatcher, reload),
      h("details", {"data-key":"dispatcher-operations"},
        h("summary", {}, "Рабочие инструменты"),
        h("ul", {class:"bare"},
          h("li", {}, "Вера · контекст входящего, переписка и открытые карточки"),
          h("li", {}, "Брокер · классификация входящего и подготовка решения"),
          h("li", {}, "Офис · применение решения и доставка поручения"))),
      h("div", { class: "ag-resource", role: "group", "aria-label": "Ресурс диспетчера" },
        queueEditor(data.dispatcher.queue_name, saved, true), dispatcherRules(),
        registry.entries().some(a => a.project === "vera" && a.id === "dispatcher") &&
          h("details", {"data-key":"dispatcher-template"}, h("summary", {}, "Системный шаблон диспетчера"),
            registry.editor("vera", "dispatcher")))),
    h("section", { class: "ag-people", "aria-label": "Исполнители" },
      h("h2", {}, "Исполнители"),
      !data.managed?.some(a => a.id === "finance") && financierCard(data.financier, open, saved),
      data.roomAvailable ? null : h("p", { class: "muted" },
        data.roomAvailable === undefined ? "Загружаем активность Room…" : "Активность Room недоступна"),
      active.length ? cards(active) : data.roomAvailable && h("p", { class: "muted" }, "Нет сессий на связи")));
}
