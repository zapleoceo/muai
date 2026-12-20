/** Правила Офиса (E7): режимы ограничителей и история изменений с откатом; журнал «сработал бы» — отдельным разделом. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { when } from "../format.js";
import { agentName, plural } from "../ui.js";
import { liveView, reasonForm } from "../view.js";

const MODES = { off: "выключен", observe: "наблюдает", enforce: "блокирует" };
const ALWAYS = "Вход и разграничение доступа включены всегда и здесь не выключаются.";
// «блокирует» сервер принимает только у правила с доверенным адаптером (E7, ревью Dot #8687)
const LOCKED = "«Блокирует» недоступно: исполнитель может не спросить правило, поэтому запрет включается, только когда сервер сам видит действие.";

const ACTIONS = {
  deploy: "выкат", git_push: "пуш", branch_delete: "удаление ветки", db_delete: "удаление из БД",
  db_drop: "удаление таблицы", file_delete: "удаление файла", volume_delete: "удаление тома",
  payment: "платёж", secret_read: "чтение секрета", credential_change: "смена учётных данных",
  send_message: "сообщение",
  // вердикты сторожа карточек (vera_shared.office.janitor.rules)
  janitor_propose_close: "предложить закрыть карточку", janitor_set_waiting: "перевести в ожидание решения",
  janitor_return_to_pool: "вернуть карточку в пул",
};
// сторож пишет в журнал от своего имени, а его название уже стоит в заголовке записи
const ACTORS = { janitor: null, system: "система" };
const who = (name) => (name === "system" ? "система" : agentName(name));
const word = (mode) => MODES[mode] ?? mode;

function lead(items, hits) {
  const blocking = items.filter((g) => g.mode === "enforce").length;
  const title = blocking
    ? `${blocking} ${plural(blocking, "правило блокирует", "правила блокируют", "правил блокируют")} действия`
    : items.some((g) => g.mode === "observe") ? "Правила наблюдают и ничего не блокируют"
      : items.length ? "Все правила выключены" : "Нет настраиваемых правил";
  const last = hits[0];
  const line = last
    ? h("p", {}, `Последний раз сработало бы ${when(last.at)}: ${items.find((g) => g.guard_key === last.guard_key)?.title ?? last.guard_key}.`)
    : null;
  return h("header", { class: "lead small" }, h("h1", {}, title), line);
}

/** Поле причины появляется, только когда режим выбран другой: пять форм сразу — шум. */
function guard(entry, reload) {
  const slot = h("div", {});
  const select = h("select", { "aria-label": `Режим ${entry.guard_key}` },
    ...Object.entries(MODES).map(([m, text]) => {
      const locked = m === "enforce" && !entry.enforceable;
      return h("option", { value: m, selected: m === entry.mode, disabled: locked }, locked ? `${text} — недоступно` : text);
    }));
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
    : h("p", { class: "faint" }, `${who(entry.changed_by)}, ${when(entry.updated_at)}: ${entry.reason}`);
  return h("li", { "data-guard": entry.guard_key },
    h("div", { class: "guard-row" },
      // режим виден в самом переключателе: повторять его текстом не нужно
      h("div", {}, h("p", {}, h("b", {}, entry.title)),
        h("p", { class: "muted" }, `Ловит: ${entry.why}`), changed),
      select),
    slot);
}

function hit(entry, titles, open) {
  const task = entry.task_id && entry.room
    ? h("button", { type: "button", class: "ghost", onclick: () => open("task", { room: entry.room, taskId: entry.task_id }) }, "задача")
    : null;
  const actor = entry.actor in ACTORS ? ACTORS[entry.actor] : agentName(entry.actor);
  const what = [actor, ACTIONS[entry.action] ?? entry.action].filter(Boolean).join(" · ");
  return h("li", { "data-hit": entry.guard_key },
    h("p", { title: `${entry.guard_key} · ${entry.actor} · ${entry.action}` },
      h("b", {}, titles.get(entry.guard_key) ?? entry.guard_key), ` · ${what}`),
    h("p", { class: "muted" }, entry.reason), h("p", { class: "faint" }, when(entry.at), task ? " · " : "", task));
}

function change(entry, current, reload) {
  const rollback = current && entry.mode !== current.mode && entry.version < current.version
    ? h("button", { type: "button", class: "plain", "data-rollback": `${entry.guard_key}:${entry.version}` },
      `Вернуть «${word(entry.mode)}»`)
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
  const was = entry.prev_mode ? `${word(entry.prev_mode)} → ` : "";
  return h("li", {},
    h("p", {}, `${current?.title ?? entry.guard_key}: ${was}${word(entry.mode)}`
      + (entry.rollback_of ? " (откат)" : "")),
    h("p", { class: "faint" }, `${who(entry.changed_by)}, ${when(entry.at)}: ${entry.reason}`),
    rollback, slot);
}

function waiting(data) {
  return [h("div", { class: "page" }, h("p", { class: "muted" }, `Переключатели появятся с этапом ${data.stage}.`),
    h("p", { class: "faint" }, ALWAYS))];
}

export function settingsView(root) {
  return liveView(root, () => api.guards(), (data, reload) => {
    if (!data.available) return waiting(data);
    const byKey = new Map(data.items.map((g) => [g.guard_key, g]));
    const locked = data.items.some((g) => !g.enforceable);
    return [h("div", { class: "page" },
      lead(data.items, data.hits),
      h("section", {}, h("h2", {}, "Правила"),
        h("ul", { class: "rows" }, ...data.items.map((g) => guard(g, reload))),
        locked ? h("p", { class: "faint", style: "margin-top:10px" }, LOCKED) : null,
        h("p", { class: "faint", style: "margin-top:6px" }, ALWAYS)),
      h("section", {}, h("h2", {}, "История изменений"),
        !data.history.length ? h("p", { class: "muted" }, "Изменений пока нет") :
          h("ul", { class: "rows" }, ...data.history.map((c) => change(c, byKey.get(c.guard_key), reload)))))];
  });
}

/** Журнал правил: последние срабатывания «сработал бы» со ссылкой на задачу. */
export function guardLogView(root, { open }) {
  return liveView(root, () => api.guards(), (data) => {
    if (!data.available) return waiting(data);
    const titles = new Map(data.items.map((g) => [g.guard_key, g.title]));
    const title = data.hits.length ? "Сработал бы" : "Пока ни одно правило не сработало бы";
    return [h("div", { class: "page" }, h("header", { class: "lead small" }, h("h1", {}, title)),
      data.hits.length ? h("ul", { class: "rows" }, ...data.hits.map((e) => hit(e, titles, open))) : null)];
  });
}
