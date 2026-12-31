/** Права агентов на коннекторы из двух источников: клиенты хаба и внутренние агенты Веры.
 * Здесь только чтение ответов сервера; экран — в agent-access.js. */

export const GROUPS = [["client", "Внешние агенты"], ["agent", "Агенты Веры"]];

const STATES = {
  ok:["Работает", "ok"], down:["Не отвечает", "warn"], pending:["Ещё не проверен", ""], off:["Выключен", ""],
  no_secret:["Не подключён", "warn"], needs_setup:["Нужна настройка", "warn"],
};
export const stateOf = connector => STATES[connector.state] || ["Нет данных", "warn"];

/** Источник входящих агент вызвать не может: переключателя для него нет. */
const callable = row => !row.id.startsWith("source:");

/** `hub` или `inner` равен null, если его чтение не удалось: вторая половина экрана работает. */
export function accessModel(hub, inner) {
  const own = new Map((inner?.connectors || []).filter(callable).map(row => [row.id, row]));
  const groups = hub?.categories || [];
  const external = new Set(groups.flatMap(group=>group.connectors.map(c=>c.id)));
  const onlyInner = [...own.values()].filter(c=>!external.has(c.id));
  const categories = [...groups,...(onlyInner.length?[{id:"internal",title:"Внутренние коннекторы",connectors:onlyInner}]:[])];
  const connectors = categories.flatMap(group => group.connectors);
  const clients = (hub?.clients || []).map(client => ({...client, key:"client:" + client.id, kind:"client", label:client.name || String(client.id)}));
  const staff = (inner?.subjects || []).map(subject => ({...subject, key:subject.id, label:subject.label || subject.id,
    kind:"agent", role:subject.id.startsWith("role:")}));
  return {categories, connectors, own, external, subjects:[...clients, ...staff].sort((a, b) => a.label.localeCompare(b.label, "ru"))};
}

/** Право одного агента на один коннектор: `change` — можно ли включить, `why` — почему нельзя. */
const hasRevision = subject => Number.isSafeInteger(subject.rev) && subject.rev >= 0;
const unknown = {level:"none",via:"",how:"",change:false,unknown:true,why:"Права не получены"};

export function accessOf(model, subject, connector) {
  if (subject.kind === "client") {
    if (!model.external.has(connector.id)) return {level:"none",via:"",how:"",change:false,why:"Недоступно внешним агентам"};
    const grant = subject.access?.[connector.id];
    if (!grant || !["none","read","write"].includes(grant.level)) return unknown;
    const {level,via=""}=grant;
    const how = {all:"Есть доступ ко всем коннекторам", project:`Есть доступ ко всему проекту ${connector.project}`, role:"Есть доступ по роли «Разработчик»"}[via] || "";
    return {level, via, how, change:hasRevision(subject), why:hasRevision(subject)?"":"Версия прав не получена"};
  }
  const row = model.own.get(connector.id);
  if (!Array.isArray(subject.allow)) return unknown;
  const level = subject.allow.includes(connector.id) ? "read" : "none";
  const direct = subject.direct?.includes(connector.id), inherited = subject.inherited?.includes(connector.id);
  const how = inherited ? (direct ? "Напрямую и по должности" : "По должности") : "";
  if (subject.connector_reader === false) return {level, via:"", how, change:false, why:"Этот вызов не читает коннекторы"};
  if (!row) return {level, via:"", how, change:false, why:"Агентам Веры этот коннектор не выдаётся"};
  if (!hasRevision(subject)) return {level,via:"",how,change:false,why:"Версия прав не получена"};
  if (level !== "none") return {level, via:"", how, change:true, why:""};
  if (row.state === "needs_setup") return {level, via:"", how, change:false, why:row.reason || "Нужна настройка"};
  const ready = row.enabled === true && ["ok", "down", "pending"].includes(row.state);
  return {level, via:"", how, change:ready, why:ready ? "" : "Сначала подключите и включите коннектор"};
}

export const hasAccess = (model, subject, connector) => accessOf(model, subject, connector).level !== "none";

/** Коннекторы, которые добавит «Включить все нынешние»: особые владелец включает по одному. */
export const missing = (model, subject) => subject.kind !== "client" ? []
  : model.connectors.filter(row => model.external.has(row.id) && !row.exact_only && accessOf(model,subject,row).change && !hasAccess(model, subject, row));
