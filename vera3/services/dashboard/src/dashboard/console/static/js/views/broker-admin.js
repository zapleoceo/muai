/** Project limits use only the console session. No legacy page is loaded here. */
import { h } from "../dom.js";
import { box, button, icon, sub } from "../../studio/ui.js";
import { projectLimits } from "./project-limits.js";

const sections = new Map([
  ["projects", "Проекты и лимиты"], ["providers", "Провайдеры и ключи"],
  ["subscriptions", "Подписки"], ["requests", "Запросы"], ["holds", "Неясные холды"],
  ["audit", "Аудит"], ["settings", "Настройки"], ["overview", "Обзор всех проектов"],
  ["previous", "Прежняя форма проектов"],
]);

export function brokerAdmin(root, { params }) {
  const menu = h("select", { "aria-label": "Раздел AIbroker", onchange: () => show(menu.value) },
    ...Array.from(sections, ([value, label]) => h("option", { value }, label)));
  const native = box("ba-projects"), pending = box("ba-status");
  root.replaceChildren(box("ba-bar", icon("broker", 19), menu), native, pending);
  let limits;
  function show(key) {
    if (!sections.has(key)) key = "projects";
    menu.value = key;
    native.hidden = key !== "projects";
    pending.hidden = !native.hidden;
    pending.replaceChildren();
    if (!native.hidden) {
      limits ??= projectLimits(native);
      return;
    }
    // Keep explicit access to the old routes while their replacements are built.
    const path = key === "overview" ? "" : "/" + (key === "previous" ? "projects" : key);
    pending.replaceChildren(h("h2", {}, sections.get(key)),
      sub(key === "previous" ? "В пульте можно изменить лимиты. Остальные настройки пока в прежней форме." :
        "Раздел в разработке. Прежняя страница доступна отдельно."),
      h("a", { href: "https://aib.zapleo.com/dashboard" + path, target: "_blank", rel: "noopener noreferrer" },
        "Открыть прежнюю страницу", icon("external", 15)),
      button("К лимитам", () => show("projects"), "plain", "broker"));
  }
  show(params?.key);
  return {
    aim: ({ key }) => show(key),
    refresh: options => { if (!native.hidden) return limits.refresh(options); },
  };
}
