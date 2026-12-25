/** Права агентов на коннекторы из двух источников: клиенты хаба и внутренние агенты Веры.
 * Здесь только чтение ответов сервера; экран — в agent-access.js. */

export const GROUPS = [["client", "Внешние агенты"], ["agent", "Агенты Веры"], ["role", "Должности"]];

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
  const categories = hub ? hub.categories
    : own.size ? [{id:"all", title:"Коннекторы", connectors:[...own.values()]}] : [];
  const connectors = categories.flatMap(group => group.connectors);
  const clients = (hub?.clients || []).map(client => ({...client, key:"client:" + client.id, kind:"client", label:client.name}));
  const staff = (inner?.subjects || []).map(subject => ({...subject, key:subject.id,
    kind:subject.id.startsWith("role:") ? "role" : "agent"}));
  return {categories, connectors, own, subjects:[...clients, ...staff].sort((a, b) => a.label.localeCompare(b.label, "ru"))};
}

/** Право одного агента на один коннектор: `change` — можно ли включить, `why` — почему нельзя. */
export function accessOf(model, subject, connector) {
  if (subject.kind === "client") {
    const {level = "none", via = ""} = subject.access[connector.id] || {};
    const how = {all:"Есть доступ ко всем коннекторам", project:`Есть доступ ко всему проекту ${connector.project}`}[via] || "";
    return {level, via, how, change:true, why:""};
  }
  const row = model.own.get(connector.id);
  const level = subject.allow.includes(connector.id) ? "read" : "none";
  const direct = subject.direct?.includes(connector.id), inherited = subject.inherited?.includes(connector.id);
  const how = inherited ? (direct ? "Напрямую и по должности" : "По должности") : "";
  if (!row) return {level, via:"", how, change:false, why:"Агентам Веры этот коннектор не выдаётся"};
  if (level !== "none") return {level, via:"", how, change:true, why:""};
  if (row.state === "needs_setup") return {level, via:"", how, change:false, why:row.reason || "Нужна настройка"};
  const ready = row.enabled === true && ["ok", "down", "pending"].includes(row.state);
  return {level, via:"", how, change:ready, why:ready ? "" : "Сначала подключите и включите коннектор"};
}

export const hasAccess = (model, subject, connector) => accessOf(model, subject, connector).level !== "none";

/** Коннекторы, которые добавит «Включить все нынешние»: особые владелец включает по одному. */
export const missing = (model, subject) => subject.kind !== "client" ? []
  : model.connectors.filter(row => !row.exact_only && !hasAccess(model, subject, row));
