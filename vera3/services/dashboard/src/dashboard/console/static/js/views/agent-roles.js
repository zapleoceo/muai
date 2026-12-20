/** Role drafts and one explicit submission per user action. No automatic POST retries. */
import { api as http } from "../api.js";
import { api, button, h, label, modal, sub } from "../kit.js";
import { queueEditor } from "./agent-management.js";

export function staffRegistry(redraw) {
  const drafts = new Map(), pending = new Set(), notices = new Map();
  let items = [], issue = "", loading;
  async function load() {
    if (loading) return loading;
    loading = http.agentRoles(AbortSignal.timeout(4500)).then(data => {
      if (!Array.isArray(data.items)) throw Error();
      items = data.items.map(row => {
        const old = items.find(item => item.id === row.id);
        return old && old.version > row.version ? old : row;
      });
      issue = "";
    }).catch(() => { issue = "Реестр должностей недоступен"; }).finally(() => { loading = null; });
    return loading;
  }
  function assignment(preselect) {
    const allowed = items.filter(r=>["translator","investigator","secretary"].includes(r.id));
    const who = h("select", {}, h("option", {value:"auto"}, "Выбрать автоматически"),
      ...allowed.map(role=>h("option", {value:role.id},role.name)));
    if (allowed.some(r=>r.id===preselect)) who.value = preselect;
    const task = h("textarea", {rows:5, maxLength:4000, required:true, placeholder:"Что нужно сделать?"});
    const result = h("div", {role:"status",class:"stack role-result"});
    const send = button("Поручить", async () => {
      if (send.disabled || !task.value.trim()) return;
      send.disabled = task.disabled = who.disabled = true;
      result.textContent = "Выполняется…";
      try {
        const answer = await http.assignAgent({role:who.value,task:task.value.trim()});
        const role = items.find(r=>r.id===answer.role);
        const tool = role?.tools.find(t=>t.id===answer.tool);
        result.replaceChildren(h("strong",{},[role?.name || answer.role,tool?.name || answer.tool].filter(Boolean).join(" · ")),
          sub(answer.reason || "Причина выбора не записана"),h("p",{},answer.result || "Ответ без текста"));
      } catch (err) {
        result.textContent = err.name==="TimeoutError" ? "Время ожидания истекло. Проверьте активность перед повтором." : err.message;
        send.disabled = false;
      } finally { task.disabled = who.disabled = false; }
    }, "primary");
    send.disabled = true;
    task.oninput = () => { send.disabled = !task.value.trim(); };
    who.onchange = task.oninput;
    modal("Поручить задачу",h("div",{class:"stack"},label("Сотрудник",who),label("Задача",task),send,result));
  }
  function edit(role) {
    const id = role.id, draft = drafts.get(id);
    const busy = pending.has(id), version = draft?.version ?? role.version;
    const stale = role.version !== version, locked = busy || stale || !!issue;
    const field = h("textarea", {rows:3, maxLength:20000, disabled:busy, value:draft?.text ?? role.prompt});
    const save = button("Сохранить", async () => {
      if (pending.has(id) || save.disabled || !field.reportValidity()) return;
      pending.add(id);
      notices.set(id,"Сохранение…");
      redraw();
      try {
        const response = await api("agents/roles", {project:role.project,id,prompt:field.value,expected_version:version});
        const row = response.item;
        if (row?.id !== id || row.project !== role.project || !(row.version > version)) throw Error("Версия не подтверждена");
        items = items.map(old => old.id === id && old.version <= row.version ? row : old);
        drafts.delete(id);
        notices.set(id,"Сохранено");
      } catch (err) {
        notices.set(id,err.message);
        await load();
      } finally { pending.delete(id); redraw(); }
    }, "primary");
    const reset = button("Отменить правки", () => {
      drafts.delete(id);
      notices.delete(id);
      field.value = role.prompt;
      reset.disabled = save.disabled = true;
      status.textContent = "";
      redraw();
    }, "plain");
    const status = h("small", {role:"status"}, notices.get(id) || "");
    field.oninput = () => {
      drafts.set(id,{text:field.value, version});
      notices.delete(id);
      save.disabled = locked || !field.value.trim() || role.prompt === field.value;
      reset.disabled = false;
      status.textContent = "";
    };
    save.disabled = locked || !draft?.text.trim() || role.prompt === draft?.text;
    reset.disabled = busy || !draft;
    return h("section", {class:"role-edit stack", "data-key":"goal:"+id,
      "data-local":JSON.stringify([id,role.version,busy,stale,issue,notices.get(id)])},
      label("Цель и общий промпт",field),
      stale && sub("Версия изменилась. Сверьте ваш черновик с действующим текстом."),
      stale && label("Действующий текст",h("textarea",{value:role.prompt,readOnly:true})),
      h("div",{class:"toolbar"},save,reset),status);
  }
  function panel(role, registry, dispatch, controls, saved, grouped) {
    const tools = role.tools.map(t => {
      const editor = registry.editor(role.project,t.id,"Промпт инструмента");
      const service = t.id === "claude-session" ? "session-parser" : t.id;
      const card = [...controls.children].find(c=>c.dataset.key === "managed:"+service ||
        c.dataset.key === "managed:"+role.project+":"+t.id);
      const extra = [...(card?.querySelector(".ag-node-body")?.children || [])]
        .filter(node=>!node.dataset.key?.startsWith("prompt:"));
      return h("details", {class:"role-tool","data-key":"tool:"+t.id},
        h("summary",{},t.name),
        h("div",{class:"stack"}, ...(t.id === "dispatcher" ? [dispatch] : [
          editor || h("div",{},sub("Промпт доступен только для чтения"),h("p",{},t.prompt)),
          ...extra, t.queue && !extra.some(el=>el.matches(".ag-agent-queue")) && queueEditor(t.queue,saved),
        ])));
    });
    return h("section", {class:"ag-settings role-settings","data-key":"role:"+role.id,"data-active":String(!grouped)},
      edit(role),h("h3",{},"Инструменты · "+tools.length),...tools);
  }
  function actions(role) {
    return h("div",{class:"role-actions", "data-key":"actions:"+(role?.id || "")},
      items.length > 0 && button("Поручить задачу",()=>assignment(role?.id),"primary","plus"),
      issue && sub(issue),issue && button("Повторить",async()=>{await load();redraw();},"plain"));
  }
  return {load,actions,panel,items:()=>items};
}
