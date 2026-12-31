/** Only server-confirmed grants. Opening a passport never changes permissions. */
import { api } from "../api.js";
import { h } from "../dom.js";

const states = new Map(Object.entries({
  ok:"На связи", down:"Недоступен", pending:"Идёт проверка", off:"Выключен",
  no_secret:"Нет подключения", needs_setup:"Нужна настройка",
}));

const sniffer = new Map([
  ["sniffer/catalog","Публичный каталог"],
  ["sniffer/personal","Личные рассылки"],
  ["sniffer/owner","Состояние сервиса"],
]);

function subjectId(actor) {
  if (actor?.profile?.agent_def_id) return "persona:" + actor.profile.agent_def_id;
  if (actor?.service) {
    const {id,project} = actor.service;
    const scope = project || (id === "sniffer" ? "sniffer" : "vera");
    return "tool:" + scope + ":" + (!project && id === "session-parser" ? "claude-session" : id);
  }
  if (actor?.kind === "dispatcher") return "tool:vera:dispatcher";
  if (actor?.kind === "financier") return "tool:vera:finance";
}

export function connectorAccess(redraw) {
  let data, busy = false, failed = false, notice, reading;
  const filters = new Map();
  async function refresh(change) {
    if (busy || (reading && !change)) return;
    reading?.abort();
    const current = reading = new AbortController();
    if (change) {
      busy = true;
      notice = null;
      redraw();
      try {
        const result = await api.setAgentConnector(change);
        const actual = result?.subject;
        if (actual?.id !== change.subject_id || actual.allow?.includes(change.connector_id) !== change.grant) {
          throw new Error();
        }
      } catch (error) {
        notice = {id:change.subject_id, text:error.status === 409
          ? "Права уже изменились. Сверьте доступ перед повтором."
          : "Изменение не подтверждено. Проверьте доступ."};
      }
    }
    // Reload dependent tool revisions after any change, including concurrent edits.
    try {
      const next = await api.agentConnectors(AbortSignal.any([current.signal,AbortSignal.timeout(13000)]));
      if (current.signal.aborted) return;
      if (!Array.isArray(next?.subjects) || !Array.isArray(next.connectors)) throw new Error();
      data = next;
      failed = false;
    } catch {
      if (current.signal.aborted) return;
      failed = true;
      data = null;
    } finally {
      if (current === reading) {
        reading = null;
        busy = false;
        redraw();
      }
    }
  }
  function row(subject, connector, label) {
    const {id, enabled, state} = connector;
    const repeated = data.connectors.some(c=>c.id !== id && c.title === connector.title);
    const title = label || (repeated ? connector.title+" · "+(id.startsWith("source:") ? "Канал" : id) : connector.title);
    const allowed = subject.allow.includes(id);
    const inherited = subject.inherited?.includes(id);
    const source = subject.direct?.includes(id) ? (inherited ? "Напрямую и по должности" : "Напрямую") :
      inherited ? "По должности" : "Разрешён";
    const setup = state === "needs_setup";
    const status = states.get(!enabled && !setup ? "off" : state) || "Нет данных";
    const action = allowed ? "Отозвать" : "Разрешить";
    const change = {subject_id:subject.id,connector_id:id,grant:!allowed,expected_rev:subject.rev};
    return h("div", {class:"ag-permission","data-key":id,"data-allowed":allowed},
      h("div",{}, h("strong",{},title), h("small",{},(allowed ? source : "Нет доступа")+" · "+status),
        setup && connector.reason && h("small",{},connector.reason)),
      (allowed || (enabled === true && ["ok","down","pending"].includes(state))) && h("button",{type:"button",disabled:busy,
        "data-key":subject.rev+":"+action,"aria-label":action+" · "+title,onclick:()=>refresh(change)},action));
  }
  function snifferGroup(subject, members) {
    const granted = members.filter(c=>subject.allow.includes(c.id));
    const issues = granted.filter(c=>!c.enabled || c.state !== "ok");
    const access = granted.length ? "Чтение · "+granted.length+" из "+members.length : "Нет доступа";
    const health = issues.length ? " · Проверить подключения ("+issues.length+")" : granted.length ? " · На связи" : "";
    return h("details",{class:"ag-sniffer","data-key":"sniffer"},
      h("summary",{},"SnifferBot",h("small",{},access+health)),
      ...members.map(c=>row(subject,c,sniffer.get(c.id))));
  }
  function list(subject, scope) {
    const q = filters.get(subject.id) || "";
    const search = h("input",{type:"search",placeholder:"Найти коннектор","aria-label":"Поиск · "+scope,value:q});
    search.oninput = () => {
      filters.set(subject.id,search.value);
      redraw();
    };
    const members = data.connectors.filter(c=>sniffer.has(c.id));
    const sorted = [...data.connectors].sort((a,b)=>Number(subject.allow.includes(b.id))-Number(subject.allow.includes(a.id)));
    const query = q.trim().toLowerCase();
    const visible = [];
    let grouped = false;
    for (const c of sorted) {
      if (sniffer.has(c.id)) {
        if (!grouped && members.some(m=>("snifferbot сниффер "+m.title+" "+sniffer.get(m.id)).toLowerCase().includes(query))) {
          visible.push(snifferGroup(subject,members));
          grouped = true;
        }
      } else if (c.title.toLowerCase().includes(query)) visible.push(row(subject,c));
    }
    return h("div",{class:"ag-access-body"},
      subject.id.startsWith("role:") && h("small",{},"Доступ для всех инструментов должности, кроме явных исключений."),
      (data.connectors.length > 5 || q) && search,
      h("div",{class:"ag-access-list"}, ...visible,
        !visible.length && h("small",{},q ? "Совпадений нет" : "Список коннекторов пуст")));
  }
  function panel(id, scope) {
    const subject = data?.subjects.find(s=>s.id === id);
    const known = Array.isArray(subject?.allow) && Number.isSafeInteger(subject.rev);
    const absent = data?.unavailable?.includes(id.split(":")[1]) ? "Источник недоступен" : "Права не получены";
    return h("details",{class:"ag-access","data-key":"access:"+id,
      ontoggle:e=>{if (e.target.open && e.target.isConnected) void refresh();}},
      h("summary",{},id.startsWith("role:") ? "Доступы должности" : id.startsWith("tool:") ? "Доступы инструмента" : "Доступы и коннекторы",known && h("b",{},String(new Set(subject.allow.map(key=>sniffer.has(key) ? "group:sniffer" : key)).size)),h("small",{},scope)),
      notice?.id === id && h("small",{role:"alert"},notice.text),
      known ? list(subject,scope) : h("div",{class:"ag-access-empty"},
        h("small",{},failed || data ? absent : "Проверка доступа…"),
        (failed || data) && h("button",{type:"button",disabled:busy,onclick:()=>refresh()},"Обновить")));
  }
  function forActor(actor) {
    const id = subjectId(actor);
    return id && panel(id,actor.label);
  }
  return {refresh,panel,forActor};
}
