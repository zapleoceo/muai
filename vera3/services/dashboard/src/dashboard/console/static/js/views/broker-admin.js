/** Admin forms run on AIbroker. The console never reads a document or submits a form. */
import { h } from "../dom.js";
import { box, button, icon } from "../../studio/ui.js";

const origin = "https://aib.zapleo.com";
const sections = new Map([
  ["projects", "Проекты и лимиты"], ["providers", "Провайдеры и ключи"],
  ["subscriptions", "Подписки"], ["requests", "Запросы"], ["holds", "Неясные холды"],
  ["audit", "Аудит"], ["settings", "Настройки"], ["overview", "Обзор всех проектов"],
]);
const url = key => origin + "/dashboard" + (key === "overview" ? "" : "/" + key);

export function brokerAdmin(root, { params }) {
  const menu = h("select", { "aria-label": "Раздел AIbroker", onchange: () => show(menu.value) },
    ...Array.from(sections, ([value, label]) => h("option", { value }, label)));
  const external = h("a", { target: "_blank", rel: "noopener noreferrer", title: "Открыть AIbroker в новой вкладке" },
    "Отдельно", icon("external", 15));
  const status = h("div", { class: "ba-status", role: "status" });
  const frame = h("iframe", { title: "Управление AIbroker", referrerPolicy: "no-referrer" });
  frame.setAttribute("sandbox", "allow-scripts allow-forms allow-same-origin allow-downloads allow-popups");
  root.replaceChildren(box("ba-bar", icon("broker", 19), menu, external), status, frame);

  let timer;
  function stop() {
    window.removeEventListener("message", receive);
    clearTimeout(timer);
  }

  function unavailable() {
    stop();
    frame.hidden = true;
    status.hidden = false;
    status.replaceChildren(h("h2", {}, "Нет связи с AIbroker"),
      h("p", {}, "Откройте AIbroker отдельно и проверьте вход владельца. Затем вернитесь сюда."),
      h("a", { href: external.href, target: "_blank", rel: "noopener noreferrer" }, "Открыть AIbroker ", icon("external", 15)),
      button("Повторить", () => show(menu.value), "plain", "refresh"));
  }

  function select(key) {
    menu.value = key;
    external.href = url(key);
  }

  function receive(event) {
    if (event.origin !== origin || event.source !== frame.contentWindow || typeof event.data !== "string") return;
    const prefix = "aib:section:";
    if (!event.data.startsWith(prefix)) return;
    const key = event.data.slice(prefix.length);
    if (!sections.has(key)) return;
    stop();
    select(key);
    frame.hidden = false;
    status.hidden = true;
  }

  // Even an expired session or a CSP rejection can fire load. Require a reply
  // from the actual owner page on every navigation, including form redirects.
  frame.onload = () => {
    stop();
    window.addEventListener("message", receive);
    timer = setTimeout(unavailable, 1800);
    frame.contentWindow.postMessage("aib:section?", origin);
  };

  function show(key) {
    if (!sections.has(key)) return;
    stop();
    select(key);
    status.textContent = "Открываем AIbroker…";
    status.hidden = false;
    frame.hidden = true;
    timer = setTimeout(unavailable, 20000);
    frame.src = url(key);
  }

  show(params?.key || "projects");
  return {
    aim: ({ key }) => show(key),
    // Keep the current document (including unsaved edits) on background refresh.
    refresh: ({ keepInput }) => { if (!keepInput) show(menu.value); },
  };
}
