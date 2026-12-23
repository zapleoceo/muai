/** Owner calendar: scheduled payments and distinct ledger-backed income observations. */
import { h } from "../dom.js";

const date = value => value.split("-").reverse().join(".");
const digits = new Intl.NumberFormat("ru-RU", {maximumFractionDigits:8});
const money = (amount, currency) => digits.format(amount) + " " + currency;
const div = (cls,...items) => h("div",{class:"fin-"+cls},...items);
const title = text => h("h2",{},text);
const note = text => h("p",{class:"fin-note"},text);
const pair = (left,right) => div("pair",left,right);
const button = (label,onclick,cls,attrs={}) => h("button",{type:"button",onclick,class:cls,...attrs},label);
const personal = row => (!row.payer || row.payer==="self") && (!row.account_owner || row.account_owner==="self");
const type = {salary:"Зарплата",regular:"Регулярный доход",irregular:"Нерегулярный доход"};
const incomeStatus = {received:"Получено",forecast:"Прогноз",awaiting_evidence:"Поступление не подтверждено"};
const rowKinds = ["bill","payable"];
const applies = (entry, day) => entry.start <= day && day <= entry.end;

function incomeLine(entry) {
  const value = entry.amount != null ? money(entry.amount,entry.currency) :
    entry.min != null && entry.max != null ? money(entry.min,entry.currency)+" – "+money(entry.max,entry.currency) :
      "Сумма пока неизвестна";
  const window = entry.start===entry.end ? date(entry.day) : date(entry.start)+" – "+date(entry.end);
  return div("block",pair(h("strong",{},entry.title),h("span",{},value)),
    note(window+" · "+type[entry.category]+" · "+incomeStatus[entry.status]),
    entry.status!=="received" && entry.sample_count>0 ? note("По фактическим поступлениям: "+entry.sample_count):null);
}

export function financeCalendar({data, forecast, edit, add, currency}) {
  const month = data.month;
  const [year,m] = month.split("-").map(Number);
  const first = (new Date(Date.UTC(year,m-1,1)).getUTCDay()+6)%7;
  const matches = item=>!item.currency || !currency || item.currency===currency;
  const displayable = r=>rowKinds.includes(r.kind)&&!r.archived&&!r.reopened&&personal(r)&&matches(r);
  const monthPayments = data.items.filter(r=>displayable(r)&&r.day.startsWith(month));
  const allPending = [...new Map(data.pending.filter(r=>displayable(r)&&!r.settled)
    .map(r=>[[r.id,r.day].join(":"),r])).values()].sort((a,b)=>a.day.localeCompare(b.day));
  const hasForecast = forecast?.month===month && Array.isArray(forecast.incomes);
  const incomes = hasForecast ? forecast.incomes.filter(matches) : [];
  const nightlyDay = hasForecast && /^\d{4}-\d{2}-\d{2}$/.test(forecast.nightly_as_of_day)
    && forecast.nightly_as_of_day.slice(0,7)===month ? forecast.nightly_as_of_day : null;
  const grid = h("div",{class:"fin-calendar",role:"group","aria-label":"Дни месяца"},
    ...["Пн","Вт","Ср","Чт","Пт","Сб","Вс"].map(day=>h("small",{},day)));
  const details = h("div",{class:"fin-calendar-details"});
  const buttons = [];
  let selection = "";
  function paymentLine(r) {
    const status = r.settled ? "Исполнено" : r.day<data.today ? "Срок прошёл, оплата не подтверждена" : "К оплате";
    return div("calendar-line",pair(h("strong",{},r.title),h("span",{},money(r.amount,r.currency))),
      note(date(r.day)+" · "+status),
      edit ? button("Открыть запись",()=>edit(r,false),"ghost",{"aria-label":"Открыть: "+r.title}):null);
  }
  function draw() {
    buttons.forEach(([stamp,el])=>el.setAttribute("aria-pressed",String(stamp===selection)));
    const filter = selection ? monthPayments.filter(r=>r.day===selection) : allPending;
    const visible = selection ? incomes.filter(e=>applies(e,selection)) : incomes;
    details.replaceChildren(
      h("section",{class:"fin-card fin-calendar-section"},
        h("header",{class:"fin-panel-header"},title(selection ? date(selection) : "Подписки и платежи"),
          selection ? button("Весь месяц",()=>{selection="";draw();},"ghost") :
            add ? button("Запланировать",()=>add("bill"),"plain") : null),
        ...(filter.length ? filter.map(paymentLine) : [note("Платежей к показу нет.")])),
      h("section",{class:"fin-card fin-calendar-section"},title("Доходы"),
        ...(visible.length ? visible.map(incomeLine) : [note(hasForecast ? "Подтверждённых поступлений и прогнозов нет." :
          "Прогноз пока недоступен. Платежи показаны из журнала.")]),
        ...(hasForecast ? [note("Текущий прогноз по журналу на "+date(forecast.as_of_day)+". Прогноз не считается поступлением.")] : []),
        ...(nightlyDay ? [note("Ночной пересчёт подтверждён · "+date(nightlyDay))] : [])),
    );
  }
  for (let i=0;i<first;i++) grid.append(h("span"));
  for (let day=1;day<=new Date(Date.UTC(year,m,0)).getUTCDate();day++) {
    const stamp=month+"-"+String(day).padStart(2,"0");
    const payments=monthPayments.filter(r=>r.day===stamp);
    const inDay=incomes.filter(row=>applies(row,stamp));
    const waiting=payments.some(r=>!r.settled);
    const tone=waiting ? stamp<data.today ? "late" : "future" : payments.length ? "paid" : "";
    const description=[date(stamp),payments.length ? "платежей "+payments.length : "",
      inDay.length ? "доходы: "+inDay.map(r=>incomeStatus[r.status]).join(", ") : ""].filter(Boolean).join(" · ");
    const el=button(String(day),()=>{selection=selection===stamp?"":stamp;draw();},"fin-day "+tone,
      {"aria-label":description,"aria-current":stamp===data.today?"date":null});
    if (inDay.length) el.append(h("small",{"aria-hidden":"true"}," •"));
    buttons.push([stamp,el]);grid.append(el);
  }
  draw();
  const period = new Intl.DateTimeFormat("ru-RU",{month:"long",year:"numeric",timeZone:"UTC"})
    .format(new Date(Date.UTC(year,m-1,1)));
  return div("calendar-layout",
    h("section",{class:"fin-card fin-calendar-month","aria-label":"Календарь"},
      h("header",{class:"fin-panel-header"},title("Календарь"),h("small",{class:"fin-period-label"},period)),
      grid,note("Точка рядом с датой: поступление или прогноз.")),details);
}
