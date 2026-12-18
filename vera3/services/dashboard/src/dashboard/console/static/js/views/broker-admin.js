/** Management uses the console session and the scoped management API: projects, keys, requests, subscriptions, holds, audit, settings. */
import { box, h, icon } from "../../studio/ui.js";
import { projectLimits } from "./project-limits.js";
import { providerKeys } from "./provider-keys.js";
import { brokerSettings } from "./broker-settings.js";
import { brokerRuns } from "./broker-runs.js";
import { brokerAudit, brokerHolds, brokerSubscriptions } from "./broker-ops.js";

const tabs = [["projects", "Проекты и лимиты", projectLimits], ["keys", "Ключи провайдеров", providerKeys],
  ["runs", "Запросы", brokerRuns], ["subscriptions", "Подписки", brokerSubscriptions],
  ["holds", "Неясные холды", brokerHolds], ["audit", "Аудит", brokerAudit], ["settings", "Настройки", brokerSettings]];

export function brokerAdmin(root, ctx) {
  const pane = box("ba-projects");
  const title = h("h2");
  const switches = new Map();
  let current = null, view = null;
  const bar = box("ba-bar", icon("broker", 19), title, box("ba-tabs", ...tabs.map(([key, text]) => {
    const b = h("button", {type:"button", role:"tab", onclick: () => open(key)}, text);
    switches.set(key, b);
    return b;
  })));
  root.replaceChildren(bar, pane);
  function open(key) {
    const tab = tabs.find(t => t[0] === key) || tabs[0];
    if (current === tab[0]) return view;
    current = tab[0];
    title.textContent = tab[1];
    switches.forEach((b, k) => b.setAttribute("aria-selected", String(k === current)));
    switches.get(current).scrollIntoView?.({block:"nearest", inline:"nearest"});
    view = tab[2](pane);
    return view;
  }
  open(ctx?.params?.key);
  return {
    refresh: opts => view?.refresh?.(opts),
    aim: params => open(params?.key),
  };
}
