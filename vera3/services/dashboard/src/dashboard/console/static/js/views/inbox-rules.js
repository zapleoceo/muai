import { acceptedHistory } from "./prompt-history.js";
/** Общие и проектные правила диспетчера. Область редактора независима от фильтра ленты. */
import { api } from "../api.js";
import { h } from "../dom.js";

// Несохранённая правка каждой области: только в памяти вкладки, на сервер не уходит.
// Выход из Пульта перезагружает страницу, и черновики забываются.
const drafts = new Map();

export function inboxRulesEditor(agent = "", {standalone = false} = {}) {
  let generation = 0, ready = false, busy = false, catalogLoaded = false;
  // область, текст которой сейчас в поле, и что о ней последним сказал сервер
  let shown = null, base = "";
  const writes = new Map();
  const common = h("option", {value:""}, "Общие");
  const project = h("select", {onchange:() => { keepDraft(); load(); }}, common);
  const agents = {dispatcher:"Диспетчер", finance:"Финансист", pm:"Менеджер проекта", otk:"ОТК"};
  const agentKey = key => agent || (key.startsWith("@") ? key.slice(1) : "");
  const draftKey = key => agent + "\n" + key;
  const scope = h("label", {class:"inbox-rule-scope field", hidden:true}, "Область правил", project);
  const catalogNote = h("span", {class:"muted", hidden:true, role:"status"});
  const field = h("textarea", {rows:standalone ? 9 : 5, disabled:true, "aria-label":agent ? "Правила агента" : "Правила диспетчера"});
  const note = h("span", {class:"muted", role:"status"});
  const save = h("button", {type:"button", class:"primary", disabled:true,
    onclick:() => write(key => agentKey(key) ? api.saveAgentRules(field.value, agentKey(key)) : api.saveInboxRules(field.value, key), "Сохранено")}, "Сохранить правила");
  const revert = h("button", {type:"button", class:"plain", disabled:true,
    onclick:() => write(key => agentKey(key) ? api.revertAgentRules(agentKey(key)) : api.revertInboxRules(key), "Возвращено")}, "Вернуть прежние");
  const setBusy = value => {
    busy = value;
    field.disabled = save.disabled = revert.disabled = busy || !ready;
  };

  /** Уходя из области, запомнить её несохранённую правку. */
  function keepDraft() {
    if (!ready || shown === null) return;
    if (field.value === base) drafts.delete(draftKey(shown));
    else drafts.set(draftKey(shown), field.value);
  }

  async function run(request, saved = "", {draft = false} = {}) {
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
      const kept = draft ? drafts.get(draftKey(key)) : undefined;
      if (kept === result.text) drafts.delete(draftKey(key));
      const restored = kept !== undefined && kept !== result.text;
      field.value = restored ? kept : result.text;
      shown = key;
      base = result.text;
      ready = true;
      note.textContent = restored ? "Правка не сохранена" : saved;
    } catch (err) {
      if (current === generation) note.textContent = err.message;
    } finally {
      if (current === generation) setBusy(false);
    }
  }

  function load() {
    ready = false;
    shown = null;
    field.value = "";
    return run(async key => {
      const pending = writes.get(key);
      if (pending) await pending.catch(() => {});
      return agentKey(key) ? api.agentRules(agentKey(key)) : api.inboxRules(key);
    }, "", {draft:true});
  }

  function write(request, label) {
    return run(async key => {
      const pending = request(key);
      writes.set(key, pending);
      try {
        const result = await pending;
        // Записано: черновик этой области больше не нужен, даже если владелец уже ушёл в другую.
        drafts.delete(draftKey(key));
        return result;
      } finally { writes.delete(key); }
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
    scope, catalogNote, field, acceptedHistory(()=>[agentKey(project.value) ? "agent:"+agentKey(project.value) :
      project.value ? "project:"+project.value : "rules:common"]), h("div", {class:"inbox-rules-actions toolbar"}, save, revert, note),
  ];
  if (standalone) {
    read();
    return h("div", {class:"inbox-rules stack"}, ...controls);
  }
  const rules = h("details", {class:"inbox-rules", ontoggle:() => { if (rules.open) read(); }},
    h("summary", {}, agent ? "Правила агента" : "Правила диспетчера"), ...controls);
  return rules;
}
