/** Режимы правил Офиса: переключатели и откат. Записи показывает `rules-journal.js`. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { when } from "../format.js";
import { agentName } from "../ui.js";
import { reasonForm } from "../view.js";

const MODES = { off: "выключен", observe: "наблюдает", enforce: "блокирует" };
const ALWAYS = "Вход и разграничение доступа включены всегда и здесь не выключаются.";
// «блокирует» сервер принимает только у правила с доверенным адаптером (E7, ревью Dot #8687)
const LOCKED = "«Блокирует» недоступно: исполнитель может не спросить правило, поэтому запрет включается, только когда сервер сам видит действие.";

export const word = (mode) => MODES[mode] ?? mode;

/** Поле причины появляется, только когда режим выбран другой: пять форм сразу — шум. */
function guard(entry, reload) {
  const slot = h("div", {});
  const select = h("select", { "aria-label": `Режим ${entry.guard_key}` },
    ...Object.entries(MODES).map(([m, text]) => {
      const locked = m === "enforce" && !entry.enforceable;
      return h("option", { value: m, selected: m === entry.mode, disabled: locked }, locked ? `${text} — недоступно` : text);
    }));
  select.setAttribute("title", entry.title);
  select.addEventListener("change", () => {
    if (select.value === entry.mode) return slot.replaceChildren();
    const form = reasonForm("Применить", "Почему меняем", async (reason) => {
      await api.setGuard(entry.guard_key, select.value, reason, entry.version);
      document.activeElement?.blur();
      await reload();
    }, { caption: `Почему «${word(select.value)}»` });
    slot.replaceChildren(form);
    form.querySelector("input").focus();
  });
  const changed = entry.changed_by === "system" ? null
    : h("p", { class: "faint" }, `${agentName(entry.changed_by)}, ${when(entry.updated_at)}: ${entry.reason}`);
  return h("li", { "data-guard": entry.guard_key },
    h("div", { class: "guard-row" },
      // режим виден в самом переключателе: повторять его текстом не нужно
      h("div", {}, h("p", {}, h("b", {}, entry.title)),
        h("p", { class: "muted" }, entry.why), changed),
      select),
    slot);
}

export function guardSettings(items, reload) {
  return h("section", { class: "jr-settings", "aria-label": "Настройка правил" },
    h("ul", { class: "rows" }, ...items.map((g) => guard(g, reload))),
    items.some((g) => !g.enforceable) ? h("p", { class: "faint" }, LOCKED) : null,
    h("p", { class: "faint" }, ALWAYS));
}

/** Отмена переключения: кнопка возвращает режим, который был до него; причина спрашивается здесь же. */
export function rollback(change, current, reload) {
  if (!current || !change.prev_mode || change.prev_mode === current.mode) return null;
  const version = change.version - 1;
  const slot = h("div", {});
  slot.append(h("button", { type: "button", class: "plain", "data-rollback": `${change.guard_key}:${version}`,
    onclick: () => {
      const form = reasonForm("Откатить", "Почему откатываем", async (reason) => {
        await api.rollbackGuard(change.guard_key, version, reason, current.version);
        document.activeElement?.blur();
        await reload();
      });
      slot.replaceChildren(form);
      form.querySelector("input").focus();
    } }, `Вернуть «${word(change.prev_mode)}»`));
  return slot;
}
