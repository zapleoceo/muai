/** «Журнал» и «Бюджет» ручного журнала: записи выбранной валюты с отборами, архив и лимиты месяца. */
import { h } from "../dom.js";
import { line, list } from "./finance-entries.js";
import { bookEntries, inCurrency } from "./finance-figures.js";
import { bar, bold, btn, card, choose, div, note, pair, title } from "./finance-ui.js";
import { kinds, money } from "./finance-words.js";

/** Ссылка на очередь предложений из пустого журнала; сама кнопка живёт в `s.reviewLink`. */
export function updateReviewLink(s){
  s.reviewLink.hidden=!s.drafts?.length;
  if(!s.reviewLink.hidden)s.reviewLink.textContent="Предложения ждут проверки · "+s.drafts.length+(s.next?" +":"");
}

export function book(s, act) {
  updateReviewLink(s);
  const rows=()=>s.data.items.filter(inCurrency(s.code));
  const result=div("results");
  const search=h("input",{type:"search",placeholder:"Название, счёт, категория","aria-label":"Найти запись"});
  const kind=choose({"":"Все операции",...Object.fromEntries(Object.entries(kinds).filter(([k])=>k!=="budget"))},"",{"aria-label":"Тип операции"});
  const categories=[...new Set(rows().map(r=>r.category).filter(Boolean))];
  const category=choose(Object.fromEntries([["","Все категории"],...categories.map(c=>[c,c])]),"",{"aria-label":"Фильтр категорий"});
  const personalOnly=choose({"":"Все записи",yes:"В балансе",no:"Вне баланса"},"",{"aria-label":"Учёт в балансе"});
  function find(){
    const items=bookEntries(rows(),{kind:kind.value,category:category.value,personalOnly:personalOnly.value,
      search:search.value,jump:s.jumpFilter,month:s.month});
    result.replaceChildren(list(s,act,items,"Нет подходящих записей."));
  }
  if(s.jumpFilter) {
    kind.value=s.jumpFilter.kind||"";
    personalOnly.value="yes";
  }
  search.oninput=kind.onchange=category.onchange=personalOnly.onchange=()=>{s.jumpFilter=null;find();};
  find();
  const past=s.data.archived.filter(inCurrency(s.code));
  return card(pair(title("Журнал"),btn("Указать остаток",()=>act.add("opening"),"ghost")),
    !s.data.items.length&&s.reviewLink,
    s.jumpFilter&&btn("Снять отбор · "+(s.jumpFilter.category||s.jumpFilter.origin||s.month),()=>act.go("book"),"ghost"),search,div("filters",kind,category,personalOnly),result,
    past.length>0&&h("details",{},h("summary",{},"Архив · "+past.length),list(s,act,past)));
}

export function budgets(s, act) {
  const limits=s.data.items.filter(inCurrency(s.code)).filter(r=>r.kind==="budget");
  return card(pair(title("Лимиты на месяц"),btn("Новый бюджет",()=>act.add("budget"),"ghost")),
    !limits.length&&note("Создайте общий бюджет или задайте лимиты по категориям."),
    ...limits.map(r=>{
      const left=Number(r.amount)-Number(r.spent);
      return div("block",line(s,act,r),pair(r.category||"Все расходы",bold(money(r.spent,s.code)+" из "+money(r.amount,s.code))),
        bar(Number(r.spent),Number(r.amount),r.title),div(left<0?"warning":"note",
          (left<0?"Сверх бюджета ":"Осталось ")+money(Math.abs(left),s.code)));
    }),note("В лимит входят расходы и оплаченные счета. Переводы и погашение основного долга исключены."));
}
