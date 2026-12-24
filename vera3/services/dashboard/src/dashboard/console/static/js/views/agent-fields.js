/** Базовые поля агента используются в поиске без загрузки редакторов. */
export const channels={
  queue:["Очередь Офиса","Количество задач по статусам"],
  activity:["Поток задач","Создано и закрыто по часам"],
  sla:["Сроки Офиса","Сводка за семь дней"],
  sources:["Источники Веры","Подключения и режим обработки"],
  hub:["Хаб Веры","Состояние серверов Веры и Брокера"],
  usage:["Расходы API","Проекты, подписка и лимиты Веры"],
  pool:["Ключи Брокера","Количество по состоянию, без значений"]
};
export const titles=keys=>keys.map(k=>channels[k]?.[0]||k).join(", ");
export const inputSummary=a=>a.policy.sources.length?"В запрос войдут данные из выбранных источников — "+titles(a.policy.sources)+".":"На входе только ваше задание и инструкция агента.";

export function splitAgent(a){
  const m=(a.persona||"").match(/^Зона ответственности: ([^\n]+)\n([\s\S]*)$/);
  return m?{...a,zone:m[1],persona:m[2]}:a;
}

export function fullPersona(agent) {
  return (agent.zone ? "Зона ответственности: " + agent.zone + "\n" : "") + (agent.persona || "");
}
