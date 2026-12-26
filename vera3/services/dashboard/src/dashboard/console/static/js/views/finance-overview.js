/**
 * «Обзор» ручного журнала: суммы и остатки месяца по счетам и категориям, предложения за месяц,
 * предварительный расчёт без журнала и начисления AIbroker. Состояние `s` и действия `act` даёт `finance.js`.
 */
import { h } from "../dom.js";
import { list } from "./finance-entries.js";
import { inCurrency, previewFacts } from "./finance-figures.js";
import { monthly, trend } from "./finance-months.js";
import { finance } from "./finance-request.js";
import { bar, bold, btn, card, div, note, pair, title } from "./finance-ui.js";
import { date, money, proposalFacts } from "./finance-words.js";

export function service(s) {
  if (!s.broker) return note("Загрузка расходов AIbroker…");
  if (!s.broker.available) return note(s.broker.reason);
  return div("block",pair(bold("AIbroker · Вера"),bold(money(s.broker.usd,"USD"))),
    note(date(s.broker.start)+" – "+date(s.broker.through)+" по UTC. Начисления сервиса показаны отдельно от списаний со счёта."));
}

/** Расходы AIbroker показывает только «Обзор», поэтому до него они не запрашиваются. */
export async function loadBroker(s, act, seq){
  if(s.tab!=="legacy"||!s.data||s.broker||s.brokerRun===seq) return;
  s.brokerRun=seq;
  const hit=s.costs.get(s.month);
  const b=hit && Date.now()-hit.at<120000 ? hit.value :
    await finance("/broker?month="+s.month).catch(()=>({available:false,reason:"Начисления AIbroker недоступны."}));
  if(seq!==s.generation) return;
  if(b.available && b!==hit?.value) s.costs.set(s.month,{value:b,at:Date.now()});
  s.broker=b;act.repaint();
}

function proposalRow(act, item) {
  const {direction, sign, info, text} = proposalFacts(item);
  return btn(div("line",div("label",bold(text),h("small",{},info)),
    div("value",sign+money(item.amount,item.currency)),h("span",{"aria-hidden":"true"},"›")),
    ()=>act.edit(item,true),"fin-proposal",{"data-direction":direction,
      "aria-label":"Сверить · "+text+" · "+money(item.amount,item.currency)+" · "+info});
}

function proposalPanel(s, act, coverage, firstPass) {
  // All currencies remain visible even if the ledger has no entries in the selected currency.
  return div("card fin-proposals",pair(title("Предложения за месяц"),coverage),
    note("До подтверждения не входят в баланс. Выберите операцию для сверки."),
    div("recent",...s.drafts.filter(r=>r.classification!=="offer").slice(0,4).map(item=>proposalRow(act,item))),
    pair(note("Последние операции · все валюты"),firstPass));
}

function preview(s) {
  if(!s.drafts) return note(s.sourceError || "Ищем суммы и проверяем повторы…");
  const {items, income, expense, sources} = previewFacts(s.drafts, s.code);
  if(!items.length) return s.drafts.length?note("По выбранной валюте нет предложений для предварительного расчёта."):null;
  const estimate=(sum,label)=>sum==null ? null : div("metric fin-estimate",h("span",{},label),bold(money(sum,s.code)));
  return div("block",bold("Предварительно · "+s.code+" · операций "+items.length+(s.next?"+":"")),
    estimate(income,"Возможные доходы"),estimate(expense,"Возможные расходы"),
    ...sources.map(([key,n])=>
      div("category",pair(key,bold(String(n))),bar(n,items.length,key))),
    note("Без возможных повторов. Подтвердите записи, чтобы учесть их в остатках."));
}

export function home(s, act) {
  const summary=s.data.summaries[s.code];
  const due=s.data.pending.filter(inCurrency(s.code));
  const sum=(name,amount,cls="")=>div("metric "+cls,h("span",{},name),bold(money(amount,s.code)));
  const coverage=btn(s.sourceError?"Повторить проверку":s.drafts?
    "На проверку · "+s.drafts.length+(s.next?" +":""):"Ищем операции…",()=>s.sourceError?act.refresh():act.go("review"),"fin-check",{"aria-live":"polite"});
  const notice=(!s.sourceError&&s.drafts&&!s.data.coverage?.length&&!s.drafts.length)
    ? note("Бюджет · нет разрешённых источников. Доступен ручной журнал.") : null;
  const openCount=due.filter(r=>r.day<s.data.today).length;
  const firstPass=btn("Разобрать историю",act.history,"ghost");
  const proposals=s.drafts?.length?proposalPanel(s,act,coverage,firstPass):null;
  const layout=(metrics,...sections)=>div("overview",metrics,proposals,...sections);
  if (!summary) return layout(null,div("split",card(title("Сверка по источникам"),
    note("Нет подтверждённых операций в "+s.code+". Остаток бюджета пока не рассчитан."),preview(s),
    !proposals&&coverage,notice,!proposals&&firstPass,
    pair(btn("Начальный остаток",()=>act.add("opening")),btn("Добавить расход",()=>act.add("expense")))),
    card(title("Начисления сервиса"),service(s))));
  const budget=summary.left!=null;
  const left=budget ? sum(Number(summary.left)<0?"Сверх бюджета":"Остаток бюджета",Math.abs(Number(summary.left)),"total") :
    sum("Разница",summary.net,"total");
  return layout(div("metrics",sum("Потрачено",summary.expense,"minus"),left,sum("Доходы",summary.income,"plus")),
    !budget&&pair(note("Общий бюджет на месяц не задан."),btn("Задать лимит",()=>act.add("budget"),"ghost")),
    div("split",monthly(summary,s.code,act.jump),card(pair(title("Ближайшие платежи"),btn("Календарь",()=>act.go("calendar"),"ghost")),
      openCount>0&&div("warning","Просрочено · "+openCount),
      list(s,act,due.slice(0,3),"Неисполненных платежей нет."),!proposals&&coverage,notice,!proposals&&firstPass)),
    div("split",card(pair(title("Счета"),btn("Перевод",()=>act.add("transfer"),"ghost")),
      ...summary.accounts.map(a=>pair(a.account||"Без счёта",bold(money(a.balance,s.code)))),
      note("Остатки рассчитаны по записям по конец выбранного месяца, без будущих списаний."),
      btn("Указать остаток",()=>act.add("opening"),"ghost")),
      card(pair(title("Категории"),btn("Бюджеты",()=>act.go("budget"),"ghost")),
        !summary.categories.length&&note("Пока нет расходов."),
        ...summary.categories.map(r=>div("category",pair(btn(r.category,()=>act.jump(s.month,{category:r.category}),"ghost"),bold(money(r.amount,s.code))),
          bar(Math.abs(Number(r.amount)),Math.max(Math.abs(Number(summary.expense)),Math.abs(Number(r.amount))),r.category))))),
    div("split",trend(summary,s.code,s.month),card(title("Источники дохода"),
      ...summary.origins.map(r=>pair(btn(r.name,()=>act.jump(s.month,{kind:"income",origin:r.name}),"ghost"),bold(money(r.amount,s.code)))),
      !summary.origins.length&&note("За месяц нет подтверждённых доходов."),service(s))));
}
