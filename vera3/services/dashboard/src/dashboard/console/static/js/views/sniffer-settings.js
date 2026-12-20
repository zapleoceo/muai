/** Версионные настройки широкого поиска. Черновик принадлежит только открытой карточке. */
import { api } from "../api.js";
import { api as post, box, button, h, label } from "../kit.js";

const limits = [
  ["max_turns", "Шагов поиска", 2, 8],
  ["max_calls", "Вызовов инструментов", 1, 12],
  ["deadline_s", "Время поиска, с", 1, 20],
];

function valid(data) {
  return data?.queue === "agent.sniffer" && Number.isSafeInteger(data.version) && data.version >= 0 &&
    typeof data.enabled === "boolean" && typeof data.prompt === "string" && data.prompt.trim() &&
    limits.every(([key, , min, max]) => Number.isInteger(data[key]) && data[key] >= min && data[key] <= max);
}

export function searchSettings() {
  const enabled = h("input", { type: "checkbox" });
  const prompt = h("textarea", { rows: 5, maxLength: 3000, required: true });
  const controls = limits.map(([, , min, max]) => h("input", { type: "number", min, max, step: 1, required: true }));
  const hint = h("p", { class: "sn-note" });
  const info = h("p", { class: "sn-note" });
  const message = h("p", { class: "sn-note", role: "status" });
  const save = h("button", { type: "submit", class: "primary", disabled: true }, "Сохранить настройки SnifferBot");
  const reload = button("Загрузить заново", () => load(true), "plain");
  const fields = h("fieldset", { hidden: true, class: "sn-search-fields" },
    h("label", { class: "sn-search-toggle" }, enabled, "Использовать модель для широкого поиска"),
    hint, label("Инструкция для поиска", prompt),
    box("sn-limits", ...controls.map((input, i) => label(limits[i][1], input))),
    info, save);
  const form = h("form", { class: "sn-search-settings", onsubmit: submit, oninput: edit },
    box("sn-strip", h("strong", {}, "Широкий поиск"), reload), fields, message);
  let version, controller, dirty = false, disposed = false, saving = false, checked = 0;

  function describe() {
    hint.textContent = enabled.checked ? "Модель уточняет результаты поиска в базе." :
      "Работает только поиск по базе. Модель не вызывается.";
  }
  function edit() {
    prompt.setCustomValidity(prompt.value.trim() ? "" : "Введите инструкцию.");
    dirty = true;
    save.disabled = false;
    reload.textContent = "Отменить правки";
    message.textContent = "";
    describe();
  }
  function show(data) {
    if (!valid(data)) throw new Error();
    version = data.version;
    enabled.checked = data.enabled;
    prompt.value = data.prompt;
    prompt.setCustomValidity("");
    controls.forEach((field, i) => { field.value = data[limits[i][0]]; });
    info.textContent = [data.queue, data.catalog_mode && "Каталог · " + data.catalog_mode,
      "Версия " + version].filter(Boolean).join(" · ");
    fields.hidden = dirty = false;
    checked = Date.now();
    save.disabled = true;
    reload.textContent = "Загрузить заново";
    describe();
  }
  async function load(reset = false) {
    if (disposed || saving || reload.disabled || (!reset && (dirty || form.contains(document.activeElement)
        || Date.now() - checked < 30000))) return;
    controller = new AbortController();
    reload.disabled = true;
    fields.disabled = reset;
    message.textContent = "Загружаем настройки…";
    try {
      const data = await api.sniffer("agent-settings", controller.signal);
      if (disposed || (!reset && dirty)) return;
      show(data);
      message.textContent = "";
    } catch {
      if (!disposed) message.textContent = "Настройки поиска недоступны. Попробуйте загрузить их заново.";
    } finally {
      reload.disabled = fields.disabled = false;
    }
  }
  async function submit(event) {
    event.preventDefault();
    if (!dirty || saving || disposed || reload.disabled || !form.reportValidity()) return;
    saving = fields.disabled = reload.disabled = true;
    message.textContent = "Сохраняем…";
    const body = { expected_version: version, enabled: enabled.checked, prompt: prompt.value.trim() };
    controls.forEach((field, i) => { body[limits[i][0]] = field.valueAsNumber; });
    try {
      const data = await post("sniffer/agent-settings", body);
      if (disposed) return;
      show(data);
      message.textContent = "Настройки SnifferBot сохранены.";
    } catch (error) {
      if (!disposed) message.textContent = (error.message || "Сохранение не подтверждено.") + " Правки остались в форме.";
    } finally {
      saving = fields.disabled = reload.disabled = false;
    }
  }
  void load();
  return { form, refresh: () => load(), destroy() { disposed = true; controller?.abort(); } };
}
