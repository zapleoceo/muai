/** Настройки: режимы ограничителей off / observe / enforce, история и откат. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { when } from "../format.js";
import { liveView, reasonForm } from "../view.js";

const MODES = ["off", "observe", "enforce"];

function guard(entry, reload) {
  const select = h("select", { "aria-label": `Режим ${entry.key}` },
    ...MODES.map((m) => h("option", { value: m, selected: m === entry.mode }, m)));
  const form = reasonForm("Применить", "Почему меняем", async (reason) => {
    await api.setGuard(entry.key, select.value, reason, entry.version);
    form.reset();
    document.activeElement?.blur();
    await reload();
  });
  form.prepend(select);
  return h("li", { "data-guard": entry.key },
    h("p", {}, h("b", {}, entry.title || entry.key), ` — ${entry.mode}, версия ${entry.version}`),
    entry.why ? h("p", { class: "muted" }, `Ловит: ${entry.why}`) : null,
    h("p", { class: "muted" }, `${entry.changed_by}, ${when(entry.updated_at)}: ${entry.reason}`),
    form);
}

function change(entry, current, reload) {
  const rollback = current && entry.version < current.version
    ? h("button", { type: "button", "data-rollback": `${entry.key}:${entry.version}` },
      `Вернуть версию ${entry.version}`)
    : null;
  const slot = h("div", {});
  rollback?.addEventListener("click", () => {
    const form = reasonForm("Откатить", "Почему откатываем", async (reason) => {
      await api.rollbackGuard(entry.key, entry.version, reason, current.version);
      form.reset();
      document.activeElement?.blur();
      await reload();
    });
    slot.replaceChildren(form);
    form.querySelector("input").focus();
  });
  return h("li", {},
    h("p", {}, `${entry.key} v${entry.version}: ${entry.mode}`),
    h("p", { class: "muted" }, `${entry.changed_by}, ${when(entry.at)}: ${entry.reason}`),
    rollback, slot);
}

export function settingsView(root) {
  return liveView(root, () => api.guards(), (data, reload) => {
    const always = h("p", { class: "muted" }, "Вход и разграничение доступа включены всегда.");
    if (!data.available) {
      return [h("h3", {}, "Ограничители"),
        h("p", { class: "muted" }, `Переключатели появятся с этапом ${data.stage}.`), always];
    }
    const byKey = new Map(data.items.map((g) => [g.key, g]));
    return [
      h("h3", {}, "Ограничители"), always,
      h("ul", { class: "rows" }, ...data.items.map((g) => guard(g, reload))),
      h("h3", {}, "История"),
      h("ul", { class: "rows" }, ...data.history.map((c) => change(c, byKey.get(c.key), reload))),
    ];
  });
}
