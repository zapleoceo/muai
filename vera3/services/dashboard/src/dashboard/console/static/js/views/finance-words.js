/** Подписи экрана Финансов без DOM: виды записей, участники, суммы, даты и строки записей и предложений. */

export const kinds = {expense:"Расход", refund:"Возврат", income:"Доход", transfer:"Перевод", bill:"Платёж по плану",
  payable:"Я должен", receivable:"Мне должны", budget:"Бюджет", opening:"Начальный остаток"};
export const plans = ["bill","payable","receivable"];
export const parties = {unknown:"Неизвестно",self:"Я",other:"Другой"};
const digits = new Intl.NumberFormat("ru-RU", {maximumFractionDigits:8});
export const money = (v, code) => digits.format(v) + " " + code;
export const date = value => value.split("-").reverse().join(".");
/** Сегодня по UTC+7, как `ledger.today`. */
export const now = () => new Date(Date.now() + 7*3600000).toISOString().slice(0,10);
export const personal = r => [r.payer,r.account_owner].every(v=>!v || v==="self" || (v==="unknown" && (r.auto_since || r.provisional)));
export const stopped = r => !r.leftover&&["declined","hold","offer"].includes(r.classification);
/** «Ноябрь 2026» для выбора месяца ручного журнала. */
export const monthTitle = month => new Date(month+"-01T12:00:00Z").toLocaleDateString("ru-RU",
  {month:"long",year:"numeric",timeZone:"UTC"}).replace(/ г\.$/,"");
/** Короткое имя месяца под столбцом полугода. */
export const monthShort = month => new Date(month+"-01T12:00:00Z").toLocaleDateString("ru-RU",{month:"short"}).replace(".","");

/** Строка записи журнала: пояснение под названием и просрочка плана на `today`. */
export function lineFacts(r, today, draft) {
  const due = plans.includes(r.kind) && !r.settled;
  const late = due && r.day<today;
  const detail = [kinds[r.kind]||"Уточнить направление",r.category,r.account,r.source,date(r.day),
    r.repeat==="monthly" ? "Ежемесячно" : "",
    (due||r.settled||!personal(r)) ? "Владелец счёта · "+parties[r.account_owner||"self"]+" · Плательщик · "+parties[r.payer||"self"] : "",
    !personal(r) && !draft ? "Вне баланса" : "",
    r.settled ? "Исполнено "+date(r.settled) : late ? "Просрочено" : due ? "Ожидается" : ""].filter(Boolean).join(" · ");
  return {late, detail};
}

/** Строка предложения: слово, направление для цвета, знак суммы и пояснение. */
export function proposalFacts(item) {
  const status=item.classification;
  const kind=stopped(item)?status:item.kind;
  const label={hold:"Удержание",declined:"Отказ",offer:"Предложение",bill:"К оплате",transfer:"Перевод",
    refund:"Возврат",income:"Доход",expense:"Расход",unknown:"Уточнить направление"}[kind]||kinds[kind]||"Сверить";
  const outside=item.payer==="other"||item.account_owner==="other";
  const direction=outside||status==="unverified"?"neutral":kind;
  const sign=direction==="income"?"+ ":direction==="expense"?"− ":"";
  const info=[date(item.day),item.source,item.possible_duplicate?"Возможный повтор":"",
    outside?"Другой участник":""].filter(Boolean).join(" · ");
  const text=status==="unverified"&&["expense","income"].includes(kind)?label+"?":label;
  return {direction, sign, info, text};
}
