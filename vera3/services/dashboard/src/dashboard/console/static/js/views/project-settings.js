/** Broker project: create, settings, one-time key, removal. A project key is shown once and dropped. */
import { api, box, button, h, icon } from "../../studio/ui.js";

const base = "studio/broker/projects";
let known = null;

async function projectScopes() {
  known ??= (await api("studio/broker/settings")).project_scopes;
  return known;
}

function field(title, el, help) {
  return h("label", {}, title, el, help && h("small", {}, help));
}

function sheet(root, title, back, ...kids) {
  const status = h("div", {class:"bl-status", role:"status", "aria-live":"polite"});
  const save = h("button", {type:"submit", class:"bl-save"}, icon("check"), "Сохранить");
  const form = h("form", {class:"bl-sheet"}, h("h3", {}, title), ...kids,
    box("bl-actions", save, button("Отмена", () => back(""), "")));
  root.replaceChildren(box("bl-content pk", form, status));
  const say = (text, error=false) => { status.textContent = text; status.classList.toggle("bl-error", error); };
  return {form, save, say};
}

/** The new key, once. Leaving the screen removes it from the page. */
export function issuedKey(root, project, key, back) {
  const value = h("input", {readOnly:true, value:key, spellcheck:false, autocomplete:"off",
    "aria-label":"Ключ проекта", class:"ps-key"});
  const note = h("small", {role:"status"});
  const copy = button("Скопировать", async () => {
    try { await navigator.clipboard.writeText(key); note.textContent = "Ключ скопирован"; }
    catch { value.select(); note.textContent = "Выделите и скопируйте ключ вручную"; }
  }, "", "links");
  const done = button("Готово", () => { value.value = ""; back("Ключ проекта «" + project.name + "» выдан", project.id); }, "bl-save", "check");
  root.replaceChildren(box("bl-content pk", box("bl-sheet",
    h("h3", {}, "Ключ проекта «" + project.name + "»"),
    h("p", {class:"ps-warn"}, "Сохраните ключ сейчас. Брокер хранит только его хеш, и показать ключ ещё раз нельзя."),
    value, box("bl-actions", copy, done), note)));
  value.focus();
  value.select();
}

/** Create (project = null) or change name, contact and scopes. */
export async function projectSheet(root, project, back) {
  const scopes = await projectScopes();
  const name = h("input", {required:true, maxLength:100, value:project?.name || "", autocomplete:"off"});
  const email = h("input", {type:"email", maxLength:255, value:project?.owner_email || "", autocomplete:"off"});
  const chosen = project?.allowed_scopes || ["llm:chat", "llm:embed"];
  const boxes = box("pk-scopes", ...scopes.map(s => h("label", {class:"pk-check"},
    h("input", {type:"checkbox", value:s, checked:chosen.includes(s)}), s)));
  const num = (title, step, help) => {
    const el = h("input", {type:"number", min:"0", step, inputMode:step === "1" ? "numeric" : "decimal",
      placeholder:"Без лимита"});
    return [el, field(title, el, help)];
  };
  const [daily, dailyField] = num("Лимит в день, $", "any", "Обязателен. 0 — только бесплатные вызовы.");
  const [monthly, monthlyField] = num("Лимит в месяц, $", "any");
  const [total, totalField] = num("Всего запросов", "1");
  daily.required = true;
  const {form, save, say} = sheet(root, project ? "Настройки проекта «" + project.name + "»" : "Новый проект", back,
    field("Название", name), field("Почта владельца", email, "Необязательно."),
    h("label", {}, "Права проекта", boxes),
    !project && box("bl-fields", dailyField, monthlyField, totalField),
    project && h("small", {}, "Лимиты меняются на экране проекта, ключ — кнопкой «Новый ключ»."));
  name.focus();
  form.onsubmit = async event => {
    event.preventDefault();
    const picked = [...boxes.querySelectorAll("input:checked")].map(i => i.value);
    if (!picked.length) return say("Выберите хотя бы одно право.", true);
    const body = {name: name.value.trim(), owner_email: email.value.trim() || null, allowed_scopes: picked};
    let payload = body;
    if (project) {
      payload = {version: project.version};
      for (const [k, v] of Object.entries(body)) if (JSON.stringify(v) !== JSON.stringify(project[k])) payload[k] = v;
      if (Object.keys(payload).length === 1) return say("Изменений нет");
    } else {
      const value = el => el.value === "" ? null : el.valueAsNumber;
      Object.assign(payload, {daily_cost_cap_usd: value(daily), monthly_cost_cap_usd: value(monthly),
        total_request_cap: value(total)});
    }
    save.disabled = true;
    say("Сохраняем…");
    try {
      if (!project) {
        const issued = await api(base, payload);
        return issuedKey(root, issued.project, issued.key, back);
      }
      const saved = await api(base + "/" + project.id + "/settings", payload);
      back("Настройки проекта сохранены", saved.id);
    } catch (err) { say(err.message, true); save.disabled = false; }
  };
}

export async function rotateKey(root, project, back) {
  if (!window.confirm("Выдать новый ключ проекту «" + project.name + "»? Старый ключ перестанет работать сразу.")) return;
  const issued = await api(base + "/" + project.id + "/rotate-key", {version: project.version});
  issuedKey(root, issued.project, issued.key, back);
}

export function removeProject(root, project, back) {
  const confirmName = h("input", {required:true, autocomplete:"off", "aria-label":"Название для подтверждения"});
  const {form, save, say} = sheet(root, "Удалить проект «" + project.name + "»", back,
    h("p", {class:"ps-warn"}, "Ключ проекта перестанет работать сразу, задачи в очереди удалятся. История расходов останется."),
    field("Введите название проекта", confirmName));
  save.replaceChildren(icon("close"), "Удалить");
  save.classList.replace("bl-save", "pk-danger");
  confirmName.focus();
  form.onsubmit = async event => {
    event.preventDefault();
    if (confirmName.value.trim() !== project.name) return say("Название не совпадает.", true);
    save.disabled = true;
    say("Удаляем…");
    try {
      await api(base + "/" + project.id + "/delete", {version: project.version});
      back("Проект «" + project.name + "» удалён");
    } catch (err) { say(err.message, true); save.disabled = false; }
  };
}
