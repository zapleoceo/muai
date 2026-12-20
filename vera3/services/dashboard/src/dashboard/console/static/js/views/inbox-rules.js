/** Общие и проектные правила диспетчера. Область редактора независима от фильтра ленты. */
import { api } from "../api.js";
import { h } from "../dom.js";

export function inboxRulesEditor({standalone = false} = {}) {
  let generation = 0, ready = false, busy = false, catalogLoaded = false;
  const writes = new Map();
  const common = h("option", {value:""}, "Общие");
  const project = h("select", {onchange:() => load()}, common);
  const scope = h("label", {class:"inbox-rule-scope field", hidden:true}, "Область правил", project);
  const catalogNote = h("span", {class:"muted", hidden:true, role:"status"});
  const field = h("textarea", {rows:standalone ? 9 : 5, maxLength:2000, disabled:true, "aria-label":"Правила диспетчера"});
  const note = h("span", {class:"muted", role:"status"});
  const save = h("button", {type:"button", class:"primary", disabled:true,
    onclick:() => write(key => api.saveInboxRules(field.value, key), "Сохранено")}, "Сохранить правила");
  const revert = h("button", {type:"button", class:"plain", disabled:true,
    onclick:() => write(api.revertInboxRules, "Возвращено")}, "Вернуть прежние");
  const setBusy = value => {
    busy = value;
    field.disabled = save.disabled = revert.disabled = busy || !ready;
  };

  async function run(request, saved = "") {
    const key = project.value;
    const current = ++generation;
    setBusy(true);
    note.textContent = saved ? "" : "Загрузка…";
    try {
      const result = await request(key);
      if (current !== generation) return;
      if (typeof result?.text !== "string" || (result.project ?? "") !== key) {
        throw new Error("Правила для выбранного проекта недоступны");
      }
      field.value = result.text;
      ready = true;
      note.textContent = saved;
    } catch (err) {
      if (current === generation) note.textContent = err.message;
    } finally {
      if (current === generation) setBusy(false);
    }
  }

  function load() {
    ready = false;
    field.value = "";
    return run(async key => {
      const pending = writes.get(key);
      if (pending) await pending.catch(() => {});
      return api.inboxRules(key);
    });
  }

  function write(request, label) {
    return run(async key => {
      const pending = request(key);
      writes.set(key, pending);
      try { return await pending; }
      finally { writes.delete(key); }
    }, label);
  }

  async function loadCatalog() {
    catalogLoaded = true;
    catalogNote.hidden = true;
    try {
      const {projects} = await api.inboxRuleProjects();
      project.append(...projects.map(({key, label}) => h("option", {value:key}, label)));
      scope.hidden = projects.length === 0;
    } catch {
      catalogLoaded = false;
      catalogNote.textContent = "Список проектов недоступен";
      catalogNote.hidden = false;
    }
  }

  function read() {
    if (!catalogLoaded) void loadCatalog();
    if (!ready && !busy) void load();
  }
  const controls = [
    h("p", {class:"muted"}, "Общие правила дополняют системный промпт для всех входящих. После определения проекта добавляются его правила."),
    scope, catalogNote, field,
    h("div", {class:"inbox-rules-actions toolbar"}, save, revert, note),
  ];
  if (standalone) {
    read();
    return h("div", {class:"inbox-rules stack"}, ...controls);
  }
  const rules = h("details", {class:"inbox-rules", ontoggle:() => { if (rules.open) read(); }},
    h("summary", {}, "Правила диспетчера"), ...controls);
  return rules;
}
