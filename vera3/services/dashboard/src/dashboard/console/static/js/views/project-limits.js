import { api, box, h, icon, number } from "../kit.js";

const path = "studio/broker/projects";
const fields = [
  ["daily_cost_cap_usd", "В день, $"],
  ["monthly_cost_cap_usd", "В месяц, $"],
  ["total_request_cap", "Всего запросов"],
];

export function projectLimits(project, onUpdate) {
  let row = project, busy = false, dirty = false, conflict = false;
  const status = h("div", { class: "bl-status", role: "status" });
  const hint = h("small", {}, "Ноль сохраняется как ограничение. Пустое поле снимает лимит после подтверждения.");
  const feedback = box("bl-feedback", hint);
  const used = h("strong");
  const meter = h("progress", { "aria-label": "Использовано запросов" });
  const save = h("button", { class: "bl-save", type: "submit" }, icon("check"), "Сохранить");
  const inputs = new Map();
  const view = h("form", { class: "bl-sheet", onsubmit: submit },
    box("bl-volume", box("bl-row", "Запросы за всё время", used), meter),
    h("h3", {}, "Лимиты"),
    box("bl-fields", ...fields.map(([name, title]) => {
      const count = name === "total_request_cap";
      const control = h("input", { type: "number", name, min: "0", step: count ? "1" : "any",
        max: count ? "2147483647" : null, inputMode: count ? "numeric" : "decimal", placeholder: "Без лимита",
        oninput: () => {
          dirty = true;
          if (!conflict) message("");
          controls();
        } });
      inputs.set(name, control);
      return h("label", {}, title, control);
    })), feedback, box("bl-actions", save));

  function message(text, error = false) {
    feedback.replaceChildren(text ? status : hint);
    status.textContent = text;
    status.classList.toggle("bl-error", error);
  }

  function controls() {
    save.disabled = busy || !dirty || conflict;
    inputs.forEach(control => { control.disabled = busy; });
  }

  function show(project, text = "") {
    row = project;
    dirty = conflict = false;
    const cap = row.total_request_cap;
    used.textContent = number(row.total_requests_used) + (cap == null ? "" : " из " + number(cap));
    meter.hidden = !(cap > 0);
    meter.max = cap > 0 ? cap : 1;
    meter.value = row.total_requests_used;
    inputs.forEach((control, key) => { control.value = row[key] ?? ""; });
    message(text);
    controls();
  }

  async function submit(event) {
    event.preventDefault();
    if (busy || conflict || !dirty) return;
    const changed = {}, cleared = [];
    for (const [name, title] of fields) {
      const control = inputs.get(name);
      const value = control.value === "" ? null : control.valueAsNumber;
      if (value === row[name]) continue;
      if (value === null) cleared.push(title);
      changed[name] = value;
    }
    if (!Object.keys(changed).length) return show(row, "Изменений нет");
    if (cleared.length) {
      if (!window.confirm("Снять лимит «" + cleared.join("», «") + "»?")) return;
      changed.confirm_clear = true;
    }
    busy = true;
    controls();
    message("Сохраняем…");
    try {
      const project = await api(path + "/" + row.id + "/limits", { version: row.version, ...changed });
      show(project, "Лимиты сохранены");
      onUpdate(project);
    } catch (err) {
      conflict = true;
      message(err.message, true);
    } finally {
      busy = false;
      controls();
    }
  }

  show(row);
  return {
    view,
    mayLeave: () => !busy && (!dirty || window.confirm("Отменить несохранённые изменения?")),
    editing: () => busy || dirty || view.contains(document.activeElement),
  };
}
