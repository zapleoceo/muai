import { api, box, button, h, icon, number } from "../../studio/ui.js";
import { projectSheet, removeProject, rotateKey } from "./project-settings.js";

const path = "studio/broker/projects";
const fields = [
  ["daily_cost_cap_usd", "В день, $"],
  ["monthly_cost_cap_usd", "В месяц, $"],
  ["total_request_cap", "Всего запросов"],
];

export function projectLimits(root) {
  let projects = [], active = null, busy = false, dirty = false, conflict = false;
  const status = h("div", {class: "bl-status", role: "status", "aria-live":"polite"});
  const hint = h("small", {}, "Чтобы снять лимит, очистите поле и подтвердите изменение. Ноль сохраняется как ограничение.");
  const feedback = box("bl-feedback", hint);
  const picker = h("select", {"aria-label":"Проект", onchange: () => {
    if (!allowDiscard()) { picker.value = String(active.id); return; }
    show(projects.find(p => String(p.id) === picker.value));
  }});
  const enabled = h("span", {class:"bl-state"});
  const used = h("strong");
  const meter = h("progress", {"aria-label": "Использовано запросов"});
  const save = h("button", {class:"bl-save", type:"submit"}, icon("check"), "Сохранить");
  const refresh = button("Обновить", () => { if (allowDiscard()) load(); }, "bl-reload", "refresh");
  const inputs = new Map();
  const form = h("form", {class:"bl-sheet", onsubmit:submit},
    box("bl-top", h("label", {}, "Проект", picker), enabled),
    box("bl-volume", box("bl-row", "Запросы за всё время", used), meter),
    h("h3", {}, "Лимиты"),
    box("bl-fields", ...fields.map(([name, title]) => {
      const count = name === "total_request_cap";
      const el = h("input", {type:"number", name, min:"0", step:count ? "1" : "any",
        max:count ? "2147483647" : null, inputMode:count ? "numeric":"decimal",
        placeholder:"Без лимита", "aria-label": title, oninput: () => {
          dirty = true;
          if (!conflict) message("");
          buttons();
        }});
      inputs.set(name,el);
      return h("label", {}, title, el);
    })),
    feedback,
    box("bl-actions", save, refresh));
  const retry = button("Повторить", () => load(), "bl-reload", "refresh");
  // Project actions open their own screen in this tab; `back` returns here and reloads.
  const act = (title, symbol, task, cls="") => button(title, () => {
    if (busy || !allowDiscard()) return;
    Promise.resolve(task()).catch(err => { home(); message(err.message, true); });
  }, cls, symbol);
  const create = act("Новый проект", "plus", () => projectSheet(root, null, back));
  const own = [
    act("Настройки проекта", "settings", async () => projectSheet(root, await api(path + "/" + active.id), back)),
    act("Новый ключ", "lock", () => rotateKey(root, active, back)),
    act("Удалить проект", "close", () => removeProject(root, active, back), "pk-danger"),
  ];
  const tools = box("bl-actions pk-head", create, ...own);
  const view = box("bl-content", tools, form, status, retry);
  function home() { root.replaceChildren(view); }
  function back(note = "", id = null) {
    home();
    dirty = false;
    if (id) active = {id};
    if (note !== "" || id) load(note); else buttons();
  }
  home();
  form.hidden = retry.hidden = true;

  function allowDiscard() {
    return !dirty || window.confirm("Отменить несохранённые изменения?");
  }
  function message(text, error=false) {
    if (!form.hidden) {
      feedback.replaceChildren(text ? status : hint);
    } else {
      retry.before(status);
    }
    status.textContent = text;
    status.classList.toggle("bl-error",error);
    if (text && !form.hidden) status.scrollIntoView({block:"nearest"});
  }
  function buttons() {
    own.forEach(b => b.disabled = busy || !active);
    create.disabled = busy;
    save.disabled = busy || !dirty || conflict;
    refresh.disabled = picker.disabled = busy;
    inputs.forEach(el => el.disabled = busy);
  }
  function show(row, text = "") {
    active = row;
    form.hidden = !row;
    dirty = conflict = false;
    message(text);
    if (!row) return;
    picker.value = String(row.id);
    enabled.textContent = row.is_active ? "Активен" : "Отключён";
    enabled.classList.toggle("bl-on", row.is_active);
    const cap = row.total_request_cap;
    used.textContent = number(row.total_requests_used) + (cap === null ? " · без лимита" : " из " + number(cap));
    meter.hidden = !cap;
    meter.max = cap || 1;
    meter.value = row.total_requests_used;
    inputs.forEach((el, key) => el.value = row[key] ?? "");
    buttons();
  }
  async function load(note = "") {
    if (busy) return;
    busy = true;
    buttons();
    retry.hidden = true;
    message("Загружаем проекты…");
    try {
      projects = await api(path);
      if (!Array.isArray(projects)) throw Error("Не удалось загрузить проекты.");
      picker.replaceChildren(...projects.map(item => h("option", {value:String(item.id)}, item.name)));
      show(projects.find(item => item.id === active?.id) || projects[0],
           projects.length ? note : note || "Проектов пока нет");
      retry.hidden = projects.length > 0;
    } catch (err) {
      retry.hidden = !!active;
      message(err.message, true);
    } finally { busy = false; buttons(); }
  }
  async function submit(event) {
    event.preventDefault();
    if (busy || conflict || !active || !dirty) return;
    const changed = {}, cleared = [];
    for (const [name, title] of fields) {
      const el = inputs.get(name);
      const value = el.value === "" ? null : el.valueAsNumber;
      if (value === active[name]) continue;
      if (value === null) cleared.push(title);
      changed[name] = value;
    }
    if (!Object.keys(changed).length) return show(active, "Изменений нет");
    if (cleared.length) {
      if (!window.confirm("Снять лимит «" + cleared.join("», «") + "»?")) return;
      changed.confirm_clear = true;
    }
    busy = true;
    buttons();
    message("Сохраняем…");
    try {
      const updated = await api(path + "/" + active.id + "/limits", {version:active.version, ...changed});
      projects = projects.map(item => item.id === updated.id ? updated : item);
      show(updated, "Лимиты сохранены");
    } catch (err) {
      conflict = true;
      message(err.message, true);
    } finally { busy = false; buttons(); }
  }
  load();
  return {refresh: ({keepInput}) => {
    if (!keepInput && !dirty && !busy && view.isConnected && !form.contains(document.activeElement)) return load();
  }};
}
