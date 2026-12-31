import { acceptedHistory } from "./prompt-history.js";
/** Role drafts and one explicit submission per user action. No automatic POST retries. */
import { assignmentLog } from "./assignments.js";
import { api as http } from "../api.js";
import { api, button, form, h, label, modal, pending as busyButton, select, sub } from "../kit.js";
import { queueEditor } from "./agent-management.js";
import { codeRules, versionNotice } from "./prompt-versions.js";

export function staffRegistry(redraw) {
  const selected = new Map(), drafts = new Map(), pending = new Set(), notices = new Map();
  let items = [], issue = "", loading;
  async function load() {
    if (loading) return loading;
    loading = http.agentRoles(AbortSignal.timeout(4500)).then(data => {
      if (!Array.isArray(data.items)) throw Error();
      items = data.items.map(row => {
        const old = items.find(item => item.id === row.id);
        return old && (old.version > row.version || old.tools.some(t=>
          row.tools.some(next=>t.id===next.id && t.version>next.version))) ? old : row;
      });
      issue = "";
    }).catch(() => { issue = "Реестр должностей недоступен"; }).finally(() => { loading = null; });
    return loading;
  }
  function assignment(preselect, reading=false, draft="") {
    const allowed = reading ? items : items.filter(r=>["translator","investigator","secretary"].includes(r.id));
    const who = h("select", {}, reading ? null : h("option", {value:"auto"}, "Выбрать автоматически"),
      ...allowed.map(role=>h("option", {value:role.id},role.name)));
    if (allowed.some(r=>r.id===preselect)) who.value = preselect;
    const task = h("textarea", {rows:reading ? 3 : 5,  required:true, placeholder:"Что нужно сделать?"});
    task.value = draft;
    const scope = h("select", {"aria-label":"Доступ"});
    function scopes() {
      const tools = items.find(r=>r.id===who.value)?.tools || [];
      scope.replaceChildren(h("option", {value:""}, "Только должность"),
        ...tools.map(t=>h("option",{value:t.id}, "С инструментом «" + t.name + "»")));
    }
    scopes();
    const notice = h("div", {role:"status",class:"role-note"});
    const log = assignmentLog(()=>items,id=>{ if (id===accepted) task.oninput(); });
    let sent = null, accepted = null;
    const send = button(reading ? "Прочитать" : "Поручить", async () => {
      if (send.disabled || !task.value.trim()) return;
      const job = {role:who.value,task:task.value.trim(),
        ...(reading ? {read_only:true,...(scope.value ? {tool:scope.value} : {})} : {})};
      // Пока сервер не принял поручение, повтор идёт с тем же ключом и второго не запускает.
      if (sent?.job !== JSON.stringify(job)) sent = {job:JSON.stringify(job),id:crypto.randomUUID()};
      send.disabled = task.disabled = scope.disabled = who.disabled = true;
      notice.textContent = "Отправка…";
      try {
        const row = await http.assignAgent({...job,request_id:sent.id});
        accepted = row.id;
        sent = null;
        notice.textContent = "";
        log.add(row);
        if (row.state==="failed") send.disabled = false;
      } catch (err) {
        notice.textContent = err.status && err.status<500 ? err.message :
          "Сервер не ответил. Нажмите ещё раз: второе поручение не запустится.";
        send.disabled = false;
      } finally { task.disabled = scope.disabled = who.disabled = false; }
    }, "primary");
    send.disabled = !task.value.trim();
    task.oninput = () => { send.disabled = !task.value.trim(); };
    who.onchange = () => { scopes(); task.oninput(); };
    scope.onchange = task.oninput;
    const slot = modal(reading ? "Чтение из источника" : "Поручить задачу",h("div",{class:"stack"},label("Сотрудник",who),
      reading ? label("Доступ",scope) : null,
      label(reading ? "Вопрос" : "Задача",task),send,notice,
      reading ? sub("Только данные назначенного источника. Рабочие действия не запускаются.") :
        button("Прочитать из источника",()=>assignment(who.value==="auto" ? preselect : who.value,true,task.value),"plain"),
      log.root));
    slot.addEventListener("resume",log.refresh);
    log.refresh();
  }
  function confirmScope(role, tool, text, submit) {
    const breaks = [...text.matchAll(/\n\n/g)].map(m=>m.index)
      .filter(i=>text.slice(0,i).trim() && text.slice(i+2).trim());
    if (!breaks.length) return false;
    const boundary = select(breaks.map((i,n)=>[i,"После абзаца "+(n+1)]),
      text.endsWith("\n\n"+tool.prompt) ? text.length-tool.prompt.length-2 : breaks[0]);
    const preview = h("div",{class:"note",style:"white-space:pre-wrap;overflow-wrap:anywhere"});
    const show = () => { preview.textContent = text.slice(0,Number(boundary.value)); };
    boundary.onchange = show;
    show();
    modal("Изменить общую инструкцию?",form("Применить ко всем", async close=>{
      if (close()) await submit(preview.textContent);
    }, sub("Общее начало изменится у всех инструментов должности «"+role.name+"»."),
    h("p",{},role.tools.map(t=>t.name).join(", ")),
    breaks.length>1 && label("Где заканчивается общая инструкция",boundary),
    preview, sub("Остальной текст изменится только у инструмента «"+tool.name+"».")));
    return true;
  }
  function edit(role, tool, fixed) {
    const id = role.id, key = id+":"+tool.id, draft = drafts.get(key);
    const busy = pending.has(id), version = draft?.version ?? role.version;
    const toolVersion = draft?.toolVersion ?? tool.version;
    const stale = role.version !== version || tool.version !== toolVersion;
    const locked = busy || stale || !!issue;
    const prefix = role.prompt ? role.prompt + "\n\n" : "";
    const full = prefix + tool.prompt;
    const field = h("textarea", {rows:10, required:true,  disabled:busy, value:draft?.text ?? full});
    const status = h("small", {role:"status"}, notices.get(key) || "");
    const save = button("Сохранить", () => {
      if (pending.has(id) || save.disabled || !field.reportValidity()) return;
      const text = field.value;
      const submit = async shared_prefix => {
        if (pending.has(id) || drafts.get(key)?.text !== text) return;
        pending.add(id);
        notices.set(key,"Сохранение…");
        redraw();
        try {
          const response = await api("agents/roles", {project:role.project,id,tool:tool.id,prompt:text,
            expected_version:version,expected_tool_version:toolVersion,shared_prefix});
          const row = response.item, saved = row?.tools?.find(t=>t.id===tool.id);
          if (row?.id !== id || row.project !== role.project || !saved ||
              (row.version <= version && saved.version <= toolVersion) ||
              (row.prompt ? row.prompt+"\n\n" : "")+saved.prompt !== text) throw Error("Сохранение не подтверждено");
          items = items.map(old => old.id === id && old.version <= row.version ? row : old);
          drafts.delete(key);
          notices.set(key,"Сохранено");
        } catch (err) {
          notices.set(key,err.message);
          await load();
        } finally { pending.delete(id); redraw(); }
      };
      if (role.tools.length > 1 && !text.startsWith(prefix)) {
        if (!confirmScope(role,tool,text,submit)) {
          status.replaceChildren("Отделите общую инструкцию от текста инструмента пустой строкой. ",
            button("Вернуть общее начало",()=>{
              field.value = prefix + text;
              field.oninput();
              field.focus();
            },"text"));
        }
      } else submit();
    }, "primary");
    const reset = button("Отменить правки", () => {
      drafts.delete(key);
      notices.delete(key);
      field.value = full;
      reset.disabled = save.disabled = true;
      status.textContent = "";
      redraw();
    }, "plain");
    field.oninput = () => {
      drafts.set(key,{text:field.value, version, toolVersion});
      notices.delete(key);
      save.disabled = locked || !field.value.trim() || full === field.value;
      reset.disabled = false;
      status.textContent = "";
    };
    save.disabled = locked || !draft?.text.trim() || full === draft?.text;
    reset.disabled = busy || !draft;
    const picker = select(role.tools.map(t=>[t.id,t.name]),tool.id);
    picker.setAttribute("aria-label","Инструмент");
    picker.onchange = () => { selected.set(id,picker.value); redraw(); };
    const versions = {disabled:busy || !!issue, saved:async () => { await loading; await load(); redraw(); }};
    const rules = button("Правила в коде", () => busyButton(rules, () => codeRules(tool.id), "Загрузка…"), "plain");
    return h("section", {class:"role-edit stack", "data-key":"prompt:"+key,
      "data-local":JSON.stringify([key,role.version,tool.version,busy,stale,issue,fixed,notices.get(key),
        role.template_state,tool.template_state])},
      !fixed && role.tools.length>1 && label("Инструмент",picker),
      versionNotice("role", role, {...versions, name:role.name, shared:role.tools.length > 1}),
      versionNotice("tool", tool, {...versions, name:tool.name}),
      label("Промпт агента",field),
      tool.id==="outgoing-editor" && sub(prefix
        ? "Первый блок задаёт работу редактора. Ниже после пустой строки — общий стиль новых текстов Веры."
        : "Здесь задаётся общий стиль новых текстов Веры. Согласованные сообщения сохраняются дословно."),
      tool.fields?.length>0 && sub("Переменные шаблона · "+tool.fields.map(k=>"{"+k+"}").join(", ")),
      tool.id==="embedding" && sub("Модель поиска получает только исходные тексты."),
      tool.id==="media_transcribe" && sub("Модель распознавания получает только исходное аудио."),
      stale && h("details",{},h("summary",{},"Версия изменилась. Сверьте действующий текст"),h("div",{class:"note",style:"white-space:pre-wrap;overflow-wrap:anywhere"},full)),
      h("div",{class:"toolbar"},save,reset,tool.code_rules>0 && rules,
        acceptedHistory(["role:"+role.project+":"+role.id,"tool:"+role.project+":"+tool.id])),status);
  }
  function panel(role, dispatch, controls, saved, grouped, access, fixedTool) {
    const tool = role.tools.find(t=>t.id===(fixedTool || selected.get(role.id))) || role.tools[0];
    if (!tool) return sub("Нет доступных инструментов");
    const service = tool.id === "claude-session" ? "session-parser" : tool.id;
    const card = [...(controls?.children || [])].find(c=>c.dataset.key === "managed:"+service ||
      c.dataset.key === "managed:"+role.project+":"+tool.id);
    const extra = [...(card?.querySelector(".ag-node-body")?.children || [])]
      .filter(node=>!node.dataset.key?.startsWith("prompt:"));
    if (tool.id === "dispatcher") {
      dispatch.querySelector('[data-key="dispatcher-template"]')?.remove();
      extra.splice(0,extra.length,dispatch);
    } else if (tool.queue && !extra.some(el=>el.matches(".ag-agent-queue"))) extra.push(queueEditor(tool.queue,saved));
    return h("section", {class:"ag-settings role-settings","data-key":"role:"+role.id,"data-active":String(!grouped)},
      access?.panel("role:"+role.project+":"+role.id,"Должность · "+role.name),
      access?.panel("tool:"+role.project+":"+tool.id,"Инструмент · "+tool.name),
      edit(role,tool,Boolean(fixedTool)), extra.length>0 && (fixedTool
        ? h("div",{class:"stack"},...extra)
        : h("details", {class:"role-tool","data-key":"tool:"+tool.id},
          h("summary",{},"Настройки · "+tool.name),h("div",{class:"stack"},...extra))));
  }
  function actions(role) {
    return h("div",{class:"role-actions", "data-key":"actions:"+(role?.id || "")},
      items.length > 0 && button("Поручить задачу",()=>assignment(role?.id),"primary","plus"),
      issue && sub(issue),issue && button("Повторить",async()=>{await load();redraw();},"plain"));
  }
  return {load,actions,panel,items:()=>items,failed:()=>!!issue};
}
