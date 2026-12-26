/** «Ручной журнал и исключения»: шапка с месяцем и валютой, его вкладки и выбранный раздел. */
import { h } from "../dom.js";
import { icon } from "../kit.js";
import { balanceChart } from "./finance-balances.js";
import { budgets, book } from "./finance-book.js";
import { currencies } from "./finance-figures.js";
import { home } from "./finance-overview.js";
import { finance } from "./finance-request.js";
import { review } from "./finance-review.js";
import { historyPanel } from "./finance-rules.js";
import { sectionTabs } from "./finance-tabs.js";
import { btn, choose, div, pair } from "./finance-ui.js";
import { monthTitle } from "./finance-words.js";

const TABS={home:"Баланс и история",legacy:"Обзор",book:"Журнал",budget:"Бюджет",review:"Проверка"};
const PANELS={home,legacy:home,book,budget:budgets,review,history:historyPanel};

export function drawLegacy(s, act) {
  const available=currencies(s.data,s.drafts,s.code);
  const period=h("input",{type:"month",value:s.month,"aria-label":"Период",min:"0002-01",max:"9999-11",
    onchange:ev=>{if(ev.target.value){s.month=ev.target.value;s.day="";s.jumpFilter=null;if(s.tab==="history")s.tab="home";act.refresh();}}});
  const currency=choose(Object.fromEntries(available.map(k=>[k,k])),s.code,{"aria-label":"Валюта",
    onchange:ev=>{s.code=ev.target.value;s.jumpFilter=null;act.draw();}});
  const periodPicker = h("label",{class:"fin-month"},h("span",{},monthTitle(s.month)),icon("down",14),period);
  period.onclick=()=>period.showPicker?.();
  s.page.replaceChildren(...[div("head",pair(h("h1",{},"Финансы"),btn("+ Запись",()=>act.add("expense"),"primary")),
    div("period",periodPicker,currency,btn(icon("refresh",15),()=>{s.costs.clear();if(s.tab==="history")s.tab="home";act.refresh();},"",{"aria-label":"Обновить финансы"}))),
    sectionTabs(s.page,Object.entries(TABS),s.tab,act.go),
    s.tab==="legacy"&&balanceChart({data:s.data,code:s.code,finance,onChange:(resp,newCode)=>{
      s.data.balances=resp;s.code=newCode;act.draw();
    }}),
    s.sourceError&&s.tab!=="review"&&div("warning",s.sourceError),
    PANELS[s.tab](s,act)
  ].filter(Boolean));
}
