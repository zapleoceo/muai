/** The read-only facts of the old AIbroker Settings page, with its links. */
import { api, box, button, h, icon, number, usd } from "../../studio/ui.js";

export function brokerSettings(root) {
  const status = h("div", {class:"bl-status", role:"status", "aria-live":"polite"});
  const body = box("bl-sheet");
  root.replaceChildren(box("bl-content", body, status));
  async function load() {
    status.textContent = "Загружаем…";
    status.classList.remove("bl-error");
    try {
      const s = await api("studio/broker/settings");
      const row = (k, v) => box("bl-row", h("span", {}, k), h("b", {}, v));
      const link = (text, path) => h("a", {href:"https://" + s.public_host + path, target:"_blank",
        rel:"noopener noreferrer", class:"ps-link"}, text, icon("external", 15));
      body.replaceChildren(h("h3", {}, "Об этом брокере"),
        row("Версия", "v" + s.version), row("Публичный адрес", s.public_host),
        row("Общий дневной лимит", usd(s.global_daily_cap_usd) + " в день"),
        row("Хранение истории", number(s.usage_retention_days) + " дн."),
        h("label", {}, "Известные права", box("pk-scopes", ...s.project_scopes.map(x => h("span", {class:"ps-pill"}, x)))),
        h("h3", {}, "Ссылки"),
        box("bl-actions", link("Справочник API", "/docs"), link("Состояние провайдеров", "/v1/health"),
          link("Публичная страница", "/")));
      status.textContent = "";
    } catch (err) {
      body.replaceChildren(button("Повторить", load, "bl-reload", "refresh"));
      status.textContent = err.message;
      status.classList.add("bl-error");
    }
  }
  load();
  return {refresh: ({keepInput} = {}) => { if (!keepInput) return load(); }};
}
