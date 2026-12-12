/** Настройки: режимы ограничителей off / observe / enforce, история и откат. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { when } from "../format.js";
import { liveView, reasonForm } from "../view.js";

const MODES = { off: "выключен", observe: "наблюдает", enforce: "блокирует" };

function guard(entry, reload) {
  const select = h("select", { "aria-label": `Режим ${entry.guard_key}` },
    ...Object.entries(MODES).map(([m, word]) => h("option", { value: m, selected: m === entry.mode }, word)));
  const form = reasonForm("Применить", "Почему меняем", async (reason) => {
    await api.setGuard(entry.guard_key, select.value, reason, entry.version);
    form.reset();
    document.activeElement?.blur();
    await reload();
  });
  form.prepend(select);
  return h("li", { "data-guard": entry.guard_key },
    h("p", {}, h("b", {}, entry.title), ` — ${MODES[entry.mode] ?? entry.mode}`),
    h("p", { class: "muted" }, `Ловит: ${entry.why}`),
    h("p", { class: "muted" }, `${entry.changed_by}, ${when(entry.updated_at)}: ${entry.reason}`),
    form);
}

function change(entry, current, reload) {
  const rollback = current && entry.version < current.version
    ? h("button", { type: "button", "data-rollback": `${entry.guard_key}:${entry.version}` },
      `Вернуть версию ${entry.version}`)
    : null;
  const slot = h("div", {});
  rollback?.addEventListener("click", () => {
    const form = reasonForm("Откатить", "Почему откатываем", async (reason) => {
      await api.rollbackGuard(entry.guard_key, entry.version, reason, current.version);
      form.reset();
      document.activeElement?.blur();
      await reload();
    });
    slot.replaceChildren(form);
    form.querySelector("input").focus();
  });
  return h("li", {},
    h("p", {}, `${current?.title ?? entry.guard_key}: ${MODES[entry.mode] ?? entry.mode}`
      + (entry.rollback_of ? ` (откат к v${entry.rollback_of})` : "")),
    h("p", { class: "muted" }, `${entry.changed_by}, ${when(entry.at)}: ${entry.reason}`),
    rollback, slot);
}

export function settingsView(root) {
  return liveView(root, () => api.guards(), (data, reload) => {
    const always = h("p", { class: "muted" }, "Вход и разграничение доступа включены всегда.");
    if (!data.available) {
      return [h("div", { class: "page" }, h("p", { class: "muted" }, `Переключатели появятся с этапом ${data.stage}.`), always)];
    }
    const byKey = new Map(data.items.map((g) => [g.guard_key, g]));
    return [h("div", { class: "page" },
      h("section", {}, h("h2", {}, "Ограничители"), always,
        h("ul", { class: "rows" }, ...data.items.map((g) => guard(g, reload)))),
      h("section", {}, h("h2", {}, "История"),
        h("ul", { class: "rows" }, ...data.history.map((c) => change(c, byKey.get(c.guard_key), reload)))))];
  });
}
