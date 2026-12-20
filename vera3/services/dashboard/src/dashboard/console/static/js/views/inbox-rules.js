/** Общие и проектные правила диспетчера. Область редактора независима от фильтра ленты. */
import { api } from "../api.js";
import { h } from "../dom.js";

export function inboxRulesEditor(agent = "", {standalone = false} = {}) {
  let generation = 0, ready = false, busy = false, catalogLoaded = false;
  const writes = new Map();
  const common = h("option", {value:""}, "Общие");
  const project = h("select", {onchange:() => load()}, common);
  const agents = {dispatcher:"Диспетчер", finance:"Финансист", pm:"Менеджер проекта", otk:"ОТК"};
  const agentKey = key => agent || (key.startsWith("@") ? key.slice(1) : "");
  const scope = h("label", {class:"inbox-rule-scope field", hidden:true}, "Область правил", project);
  const catalogNote = h("span", {class:"muted", hidden:true, role:"status"});
  const field = h("textarea", {rows:standalone ? 9 : 5, maxLength:2000, disabled:true, "aria-label":agent ? "Правила агента" : "Правила диспетчера"});
  const note = h("span", {class:"muted", role:"status"});
  const save = h("button", {type:"button", class:"primary", disabled:true,
    onclick:() => write(key => agentKey(key) ? api.saveAgentRules(field.value, agentKey(key)) : api.saveInboxRules(field.value, key), "Сохранено")}, "Сохранить правила");
  const revert = h("button", {type:"button", class:"plain", disabled:true,
    onclick:() => write(key => agentKey(key) ? api.revertAgentRules(agentKey(key)) : api.revertInboxRules(key), "Возвращено")}, "Вернуть прежние");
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
      const valid = agentKey(key) ? result?.agent === agentKey(key).toLowerCase() : (result?.project ?? "") === key;
      if (typeof result?.text !== "string" || !valid) {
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
      return agentKey(key) ? api.agentRules(agentKey(key)) : api.inboxRules(key);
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
      project.append(...Object.entries(agents).map(([id, label]) => h("option", {value:"@" + id}, "Агент · " + label)));
      scope.hidden = false;
    } catch {
      catalogLoaded = false;
      catalogNote.textContent = "Список проектов недоступен";
      catalogNote.hidden = false;
    }
  }

  function read() {
    if (!agent && !catalogLoaded) void loadCatalog();
    if (!ready && !busy) void load();
  }
  const controls = [
    h("p", {class:"muted"}, agent ? "Действуют вместе с правилами проекта. При конфликте нужен ответ владельца." :
      "Общие правила диспетчера дополняются правилами проекта и агента. Запрет любого уровня обязателен."),
    ...(!agent ? [h("a", {href:"#projects"}, "Описания и правила проектов")] : []),
    scope, catalogNote, field, h("div", {class:"inbox-rules-actions toolbar"}, save, revert, note),
  ];
  if (standalone) {
    read();
    return h("div", {class:"inbox-rules stack"}, ...controls);
  }
  const rules = h("details", {class:"inbox-rules", ontoggle:() => { if (rules.open) read(); }},
    h("summary", {}, agent ? "Правила агента" : "Правила диспетчера"), ...controls);
  return rules;
}
