/** Owner calendar: confirmed daily income and expense, scheduled payments and ledger-backed income forecasts. */
import { h } from "../dom.js";

const date = value => value.split("-").reverse().join(".");
const digits = new Intl.NumberFormat("ru-RU", {maximumFractionDigits:8});
const short = new Intl.NumberFormat("ru-RU", {notation:"compact", maximumFractionDigits:1});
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
const ORIGIN = {ledger:"Журнал", statement:"Выписка банка", candidate:"Предложение · не подтверждено", deposit:"Poster · справочно"};
const sign = row => ["income","refund","receivable"].includes(row.kind) ? "+ " : ["expense","bill","payable"].includes(row.kind) ? "− " : "";
// Currency the owner picked for the grid; survives redraws and month changes.
let chosen = "";

function incomeLine(entry) {
  const value = entry.amount != null ? money(entry.amount,entry.currency) :
    entry.min != null && entry.max != null ? money(entry.min,entry.currency)+" – "+money(entry.max,entry.currency) :
      "Сумма пока неизвестна";
  const window = entry.start===entry.end ? date(entry.day) : date(entry.start)+" – "+date(entry.end);
  return div("block",pair(h("strong",{},entry.title),h("span",{},value)),
    note(window+" · "+type[entry.category]+" · "+incomeStatus[entry.status]),
    entry.status!=="received" && entry.sample_count>0 ? note("По фактическим поступлениям: "+entry.sample_count):null);
}

function operationLine(row) {
  const account=[row.account,row.target].filter(Boolean).join(" → ");
  return div("calendar-line",pair(h("strong",{},row.title||"Без названия"),
    h("span",{class:"fin-cal-amount","data-sign":sign(row).trim()||"none"},row.amount&&row.currency ? sign(row)+money(row.amount,row.currency) : "Сумма не указана")),
    note([account,ORIGIN[row.origin]||row.origin].filter(Boolean).join(" · ")));
}

/** Month totals per currency from the server's confirmed daily movements. */
function monthTotals(days) {
  const totals=new Map();
  for (const d of days) {
    const t=totals.get(d.currency)||{income:0,expense:0,count:0};
    t.income+=Number(d.income);t.expense+=Number(d.expense);t.count+=d.count;
    totals.set(d.currency,t);
  }
  return totals;
}

export function financeCalendar({data, forecast, edit, add, currency, operations = [], shift}) {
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
  const movements = hasForecast && Array.isArray(forecast.days) ? forecast.days : null;
  const totals = monthTotals(movements||[]);
  const codes = [...totals.keys()].sort((a,b)=>totals.get(b).count-totals.get(a).count||a.localeCompare(b));
  const code = codes.includes(chosen) ? chosen : codes[0] || "";
  const dayOps = stamp => operations.filter(r=>r.movement_day===stamp);

  const grid = h("div",{class:"fin-calendar fin-cal-grid",role:"group","aria-label":"Дни месяца"},
    ...["Пн","Вт","Ср","Чт","Пт","Сб","Вс"].map(day=>h("small",{class:"fin-cal-weekday"},day)));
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
    const ops = selection ? dayOps(selection) : [];
    details.replaceChildren(
      selection ? h("section",{class:"fin-card fin-calendar-section","aria-label":"Операции дня"},
        h("header",{class:"fin-panel-header"},title(date(selection)),button("Весь месяц",()=>{selection="";draw();},"ghost")),
        ...(movements||[]).filter(d=>d.day===selection).map(d=>note(d.currency+" · доход "+money(d.income,d.currency)+
          " · расход "+money(d.expense,d.currency)+" · подтверждено операций "+d.count)),
        ...(ops.length ? ops.map(operationLine) : [note("Операций за этот день в загруженной истории нет.")])) : null,
      h("section",{class:"fin-card fin-calendar-section"},
        h("header",{class:"fin-panel-header"},title(selection ? "Платежи дня" : "Подписки и платежи"),
          !selection && add ? button("Запланировать",()=>add("bill"),"plain") : null),
        ...(filter.length ? filter.map(paymentLine) : [note("Платежей к показу нет.")])),
      h("section",{class:"fin-card fin-calendar-section"},title("Доходы"),
        ...(visible.length ? visible.map(incomeLine) : [note(hasForecast ? "Подтверждённых поступлений и прогнозов нет." :
          "Прогноз пока недоступен. Платежи показаны из журнала.")]),
        ...(hasForecast ? [note("Текущий прогноз по журналу на "+date(forecast.as_of_day)+". Прогноз не считается поступлением.")] : []),
        ...(nightlyDay ? [note("Ночной пересчёт подтверждён · "+date(nightlyDay))] : [])),
    );
  }
  for (let i=0;i<first;i++) grid.append(h("span",{class:"fin-cal-blank","aria-hidden":"true"}));
  for (let day=1;day<=new Date(Date.UTC(year,m,0)).getUTCDate();day++) {
    const stamp=month+"-"+String(day).padStart(2,"0");
    const payments=monthPayments.filter(r=>r.day===stamp);
    const inDay=incomes.filter(row=>applies(row,stamp));
    const moved=(movements||[]).filter(d=>d.day===stamp);
    const main=moved.find(d=>d.currency===code);
    const waiting=payments.some(r=>!r.settled);
    const tone=waiting ? stamp<data.today ? "late" : "future" : payments.length ? "paid" : "";
    const description=[date(stamp),
      ...moved.map(d=>d.currency+": доход "+digits.format(d.income)+", расход "+digits.format(d.expense)),
      payments.length ? "платежей "+payments.length : "",
      inDay.length ? "доходы: "+inDay.map(r=>incomeStatus[r.status]).join(", ") : ""].filter(Boolean).join(" · ");
    const el=button(h("span",{class:"fin-cal-num"},String(day)),()=>{selection=selection===stamp?"":stamp;draw();},
      "fin-day fin-cal-day "+tone,{"aria-label":description,"aria-current":stamp===data.today?"date":null,
        "data-future":String(stamp>data.today)});
    if (main && Number(main.income)) el.append(h("small",{class:"fin-cal-in","aria-hidden":"true"},"+"+short.format(Number(main.income))));
    if (main && Number(main.expense)) el.append(h("small",{class:"fin-cal-out","aria-hidden":"true"},"−"+short.format(Number(main.expense))));
    if (moved.some(d=>d.currency!==code)) el.append(h("small",{class:"fin-cal-more","aria-hidden":"true"},"+ др. валюта"));
    if (inDay.length) el.append(h("i",{class:"fin-cal-forecast","aria-hidden":"true"}));
    buttons.push([stamp,el]);grid.append(el);
  }
  draw();
  const period = new Intl.DateTimeFormat("ru-RU",{month:"long",year:"numeric",timeZone:"UTC"})
    .format(new Date(Date.UTC(year,m-1,1))).replace(/ г\.$/,"");
  const nav = shift ? h("div",{class:"fin-cal-nav"},
    button("‹",()=>shift(-1),"plain",{"aria-label":"Предыдущий месяц"}),
    h("strong",{class:"fin-period-label"},period),
    button("›",()=>shift(1),"plain",{"aria-label":"Следующий месяц"})) : h("small",{class:"fin-period-label"},period);
  const picker = codes.length>1 ? h("div",{class:"fin-lines-codes",role:"group","aria-label":"Валюта календаря"},
    ...codes.map(c=>button(c,()=>{chosen=c;grid.closest(".fin-calendar-layout")?.replaceWith(
      financeCalendar({data,forecast,edit,add,currency,operations,shift}));},"",{"aria-pressed":String(c===code)}))) : null;
  const pendingCount = allPending.filter(r=>r.day.startsWith(month)).length;
  const summary = h("div",{class:"fin-cal-summary",role:"list","aria-label":"Итоги месяца"},
    ...codes.flatMap(c=>{
      const t=totals.get(c);
      return [h("div",{class:"fin-cal-stat",role:"listitem","data-kind":"income"},h("small",{},"Доходы · "+c),h("strong",{},"+"+money(t.income,c))),
        h("div",{class:"fin-cal-stat",role:"listitem","data-kind":"expense"},h("small",{},"Расходы · "+c),h("strong",{},"−"+money(t.expense,c)))];
    }),
    h("div",{class:"fin-cal-stat",role:"listitem"},h("small",{},"К оплате в месяце"),h("strong",{},String(pendingCount))));
  return div("calendar-layout",
    h("section",{class:"fin-card fin-calendar-month","aria-label":"Календарь"},
      h("header",{class:"fin-panel-header"},title("Календарь"),nav),
      summary,picker,grid,
      h("div",{class:"fin-cal-keys","aria-hidden":"true"},h("span",{"data-kind":"income"},"Доход"),h("span",{"data-kind":"expense"},"Расход"),
        h("span",{"data-kind":"late"},"Просрочен платёж"),h("span",{"data-kind":"future"},"Ожидается"),h("span",{"data-kind":"paid"},"Оплачен"),
        h("span",{"data-kind":"forecast"},"Прогноз дохода")),
      movements ? note("В днях — подтверждённые доходы и расходы журнала и выписок банка. Предложения, удержания и переводы между своими счетами не входят; пустой день не доказывает отсутствие операций.")
        : note(hasForecast ? "Движения по дням недоступны: обзор счетов не прочитан. Показаны платежи и прогноз." :
          "Движения по дням пока не загружены.")),
    details);
}
