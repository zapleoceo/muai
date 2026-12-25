/** Книга владельца. Все числа приходят из API. Данные источников остаются предложениями. */
import { narrowed, nested, unifiedHistory } from "./finance-unified.js";
import { CURRENCY_FIELD, nameAccounts } from "./finance-chart-kit.js";
import { accountsPanel } from "./finance-accounts.js";
import { financeCalendar } from "./finance-calendar.js";
import { obligationsPanel } from "./finance-obligations.js";
import { balanceChart } from "./finance-balances.js";
import { balanceLines } from "./finance-lines.js";
import { classify, feedState, presets } from "./finance-feed.js";
import { questionsPanel } from "./finance-questions.js";
import { paintCount, watchCounts } from "./finance-menu.js";
import { exchange, LONG_MS } from "../api.js";
import { h } from "../dom.js";
import { preserve } from "../preserve.js";
import { historyView, sourceCoverage } from "./finance-history.js";
import { icon } from "../kit.js";

const kinds = {expense:"Расход", refund:"Возврат", income:"Доход", transfer:"Перевод", bill:"Платёж по плану",
  payable:"Я должен", receivable:"Мне должны", budget:"Бюджет", opening:"Начальный остаток"};
const plans = ["bill","payable","receivable"];
const digits = new Intl.NumberFormat("ru-RU", {maximumFractionDigits:8});
const money = (v, code) => digits.format(v) + " " + code;
const date = value => value.split("-").reverse().join(".");
const now = () => new Date(Date.now() + 7*3600000).toISOString().slice(0,10);
const parties = {unknown:"Неизвестно",self:"Я",other:"Другой"};
const personal = r => (!r.payer || r.payer==="self") && (!r.account_owner || r.account_owner==="self");
const stopped = r => !r.leftover&&["declined","hold","offer"].includes(r.classification);
const div = (cls, ...children) => h("div", {class:"fin-" + cls}, ...children);
const title = text => h("h2", {}, text);
const note = text => h("p", {class:"fin-note"}, text);
const bold = text => h("strong", {}, text);
const btn = (label, onclick, cls="", props={}) => h("button",{type:"button",class:cls,onclick,...props},label);
const option = (value, name, selected) => h("option",{value, selected},name);
const choose = (values, selected, props) => h("select",props,...Object.entries(values).map(
  ([id, label]) => option(id, label, id === selected)));
const bar = (value, max, label) => h("progress", {max:Math.max(max,1e-8),value,"aria-label":label});
const card = (...children) => div("card", ...children);
const pair = (left,right) => div("pair",left,right);

// Биржа и банк отвечают до минуты, пересчёт истории ждёт очередь записей. Чтения месяца тоже бывают долгими.
const SLOW = /^\/(bybit|mono|history)\//;

async function finance(path, payload) {
  const {response:res, body:data} = await exchange("api/finance" + path, {cache:"no-store",
    ...(payload ? {method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(payload)} : {})},
  payload && !SLOW.test(path) ? {} : {ms:LONG_MS});
  if (res.status === 401) throw new Error("Сессия завершена. Войдите в пульт заново.");
  if (!res.ok || !data) {
    const detail = data?.detail;
    throw new Error(typeof detail === "string" ? detail :
      detail?.[0]?.msg?.replace(/^Value error, /, "") || "Не удалось загрузить данные");
  }
  return data;
}

function trend(summary, code, month) {
  const graph = div("bars");
  const rows = summary.days;
  const max = Math.max(...rows.flatMap(x=>[Math.abs(Number(x.income)), Math.abs(Number(x.expense))]), 0.01);
  const [y,m] = month.split("-").map(Number);
  const count = new Date(y,m,0).getDate();
  for (let i=1; i<=count; i++) {
    const row = rows.find(x=>Number(x.day.slice(-2))===i);
    const hint = row ? date(row.day)+" · Доход "+money(row.income, code)+" · Расход "+money(row.expense,code) : "";
    const bars = div("bar",...["income","expense"].map(k=>{
      const el = h("i",{class:"fin-"+k});
      if (row && Number(row[k])) el.style.height = Math.max(4,100*Math.abs(Number(row[k]))/max)+"%";
      return el;
    }));
    bars.title = hint;
    graph.append(bars);
  }
  return card(pair(title("Движение за месяц"),div("legend",h("span",{},"Доход"),h("span",{},"Расход"))),
    rows.length ? graph : note("Подтверждённых доходов и расходов пока нет."),
    rows.length > 0 && div("axis",...[1,8,15,22,count].map(d=>h("span",{},String(d)))),
    rows.length > 0 && h("details",{},h("summary",{},"По дням"),
      ...rows.map(r=>pair(date(r.day),money(r.income,code)+" / "+money(r.expense,code)))));
}

function monthly(summary, code, jump) {
  const months=summary.months;
  const peak=Math.max(0.01,...months.flatMap(r=>[Math.abs(Number(r.income)),Math.abs(Number(r.expense))]));
  const chart=div("months",...months.map(row=>{
    const stamp=new Date(row.month+"-01T12:00:00Z").toLocaleDateString("ru-RU",{month:"short"}).replace(".","");
    const label=row.month+" · доход "+money(row.income,code)+" · расходы "+money(row.expense,code);
    const bars=div("bar",...["income","expense"].map(k=>{
      const el=h("i",{class:"fin-"+k});
      if (Number(row[k])) el.style.height=Math.max(3,100*Math.abs(Number(row[k]))/peak)+"%";
      if (Number(row[k])<0) el.classList.add("negative");
      return el;
    }));
    return h("button",{type:"button",class:"fin-month-col",title:label,"aria-label":label,onclick:()=>jump(row.month)},bars,h("small",{},stamp));
  }));
  return card(pair(title("За полгода"),div("legend",h("span",{},"Доход"),h("span",{},"Расход"))),chart,
    months.some(r=>Number(r.expense)<0) && note("Штриховка — возвраты превысили расходы."),
    h("details",{},h("summary",{},"Суммы по месяцам"),...months.map(r=>pair(r.month,money(r.income,code)+" / "+money(r.expense,code)))));
}

function evidence(record) {
  const result=div("block");
  const sources=record.evidence || [record.id];
  const show=btn(sources.length>1 ? "Сверить источники · "+sources.length : "Сверить первоисточник",async ()=>{
    show.disabled=true;
    result.replaceChildren();
    for(const id of sources) {
      try {
        const r=await finance("/evidence/"+encodeURIComponent(id));
        result.append(note(r.source+" · "+r.preview),h("p",{},r.excerpt));
      } catch(err) { result.append(note(err.message)); }
    }
    show.disabled=false;
  },"ghost");
  return div("block",show,result);
}

function editor(record, draft, data, save, back, undo) {
  const input = (value, attrs={}) => h("input", {type:"text", value:value||"",maxLength:100,...attrs});
  const amount = input(record.amount, {required:true,inputMode:"decimal",placeholder:"0,00"});
  const targetAmount = input(record.target_amount,{inputMode:"decimal",placeholder:"Сумма зачисления"});
  const currency = val => input(val, {...CURRENCY_FIELD,placeholder:"USD"});
  const cur = currency(record.currency), toCur = currency(record.target_currency);
  cur.required = true;
  const unclear = record.kind==="unknown";
  const kind = choose(unclear ? {"":"Выберите направление",...kinds} : kinds,
    unclear ? "" : record.kind,{"aria-label":"Тип",required:true});
  const name = input(record.title,{required:true,maxLength:160,placeholder:"На что или от кого"});
  if (unclear) kind.addEventListener("change",()=>{
    if (name.value===record.title) name.value="";
  });
  const day = input(record.day,{type:"date",required:true});
  const account = input(record.account,{placeholder:"Название без номера карты"});
  const target = input(record.target);
  const category = input(record.category,{placeholder:"Например, дом"});
  const settled = input(record.settled,{type:"date",max:data.today});
  const payer=choose(parties,record.payer||(draft?"unknown":"self"),{"aria-label":"Плательщик"});
  const owner=choose(parties,record.account_owner||(draft?"unknown":"self"),{"aria-label":"Владелец счёта"});
  const repeat=choose({once:"Один раз",monthly:"Ежемесячно"},record.repeat||"once",{"aria-label":"Повтор"});
  const separate=h("input",{type:"checkbox"});
  const recipient=input("",{minLength:4,maxLength:64,placeholder:"Ваш условный код, без реквизитов"});
  const removeLink=h("input",{type:"checkbox"});
  const field = (label, el) => h("label",{},h("span",{},label),el);
  const destination = div("fields",field("На счёт",target),field("Валюта зачисления",toCur),
    field("Зачислено при обмене",targetAmount));
  const people=div("fields",field("Плательщик",payer),field("Владелец счёта",owner));
  const repeatField=field("Повтор",repeat);
  const excluded=div("warning","Запись с другим или неизвестным участником не изменит личный баланс.");
  const paid = field("Дата погашения · пусто, если ожидается",settled);
  const categoryField = field("Категория",category), accountField=field("Счёт",account);
  const dateField = field("Дата",day);
  const status = div("warning");
  status.setAttribute("role","alert");
  function mode() {
    if(record.rule && category.value===record.rule.category &&
        (kind.value!==record.kind||owner.value!=="self"||payer.value!=="self")) category.value="";
    people.hidden=kind.value==="budget";
    excluded.hidden=people.hidden || (payer.value==="self" && owner.value==="self");
    repeatField.hidden=kind.value!=="bill";
    if(record.series_start){
      day.readOnly=true;
      repeat.disabled=kind.disabled=true;
    }
    destination.hidden = kind.value !== "transfer";
    paid.hidden = !plans.includes(kind.value);
    accountField.hidden = kind.value === "budget";
    categoryField.hidden = ["opening","transfer"].includes(kind.value);
    categoryField.firstChild.textContent = kind.value === "budget" ? "Категория · пусто для общего лимита" : "Категория";
    dateField.firstChild.textContent = !paid.hidden ? "Срок" : "Дата";
    day.max = !paid.hidden || kind.value==="budget" ? "" : data.today;
    account.required = ["opening","transfer"].includes(kind.value);
    target.required = !destination.hidden;
  }
  kind.onchange=payer.onchange=owner.onchange=mode;
  mode();
  const sourceDetail = [record.source || record.account_source, record.preview].filter(Boolean).join(" · ");
  const movementFields = [field("Тип",kind),dateField,field("Сумма",amount),field("Валюта",cur),accountField,categoryField];
  const knownFields = draft ? movementFields.filter((_,i)=>[
    !unclear, Boolean(record.day && record.account_source==="Bybit"), Boolean(record.amount), Boolean(record.currency),
    Boolean(record.account && record.account_id), Boolean(record.category),
  ][i]) : [];
  const knownPeople = draft && [record.payer,record.account_owner].every(value=>value && value!=="unknown");
  const knownDetail = draft && (knownFields.length || knownPeople) ? h("details",{},
    h("summary",{},"Данные из источника"),div("fields",...knownFields),knownPeople?people:null) : null;
  const submit = h("button",{type:"submit",class:"primary"},draft ? "Подтвердить запись" :
    record.archived ? "Вернуть из архива" : "Сохранить");
  const archive = btn(draft ? "Не учитывать" : "В архив", () => send(true,true), "ghost");
  const form = h("form",{class:"fin-form",autocomplete:"off"},
    pair(title(draft ? "Проверить запись" : record.rev ? "Изменить запись" : "Новая запись"),btn("Отмена",back,"ghost")),
    draft && sourceDetail && note(sourceDetail),
    draft && record.reason && div("warning",record.reason),
    record.rule && note("Подсказка правила · "+record.rule.name+" → "+record.rule.category),
    record.applied_rule && note("Применено правило · "+record.applied_rule),
    (record.id.startsWith("evt-") || record.id.startsWith("bybit-")) && evidence(record),
    record.id.startsWith("evt-") && h("details",{},h("summary",{},"Уточнить получателя"),
      note("Если в источнике нет кода магазина, укажите один и тот же условный код для его операций на этом счёте. Не вводите номера карт или личные данные."),
      field("Подтверждённый код получателя",recipient),
      record.verified_recipient && field("Отвязать условный код",removeLink)),
    record.series_start && note("Серия с "+date(record.series_start)+". Дата погашения относится к выбранному сроку. Остальные изменения затронут всю серию."),
    record.monthly_hint && note("Похоже на ежемесячный платёж. Проверьте периодичность."),
    draft && note("Дата сообщения может отличаться от даты операции. Проверьте сумму и направление."),
    draft && record.possible_duplicate && div("warning","Есть такая же сумма в этот день. Проверьте возможный повтор."),
    field("Название",name),div("fields",...movementFields.filter(field=>!knownFields.includes(field))),
    knownPeople?null:people,knownDetail,excluded,destination,repeatField,paid,
    draft && record.possible_duplicate && field("Подтверждаю отдельную операцию", separate),status,
    div("actions",!stopped(record) && submit,(record.rev || draft) && !record.archived ? archive : null),
    record.can_undo && btn("Отменить последнее изменение",async ()=>{
      try { await undo(record); } catch(err) { status.textContent=err.message; }
    },"ghost"),
    note("Изменится только журнал Веры. Перевод денег или оплата не выполняются."));
  const num = el => el.value.trim().replace(/\s/g,"").replace(",",".");
  async function send(archived,original=false) {
    if(draft&&!archived&&record.possible_duplicate&&!separate.checked){
      status.textContent="Сверьте совпадение и отметьте отдельную операцию либо выберите «Не учитывать».";
      return;
    }
    const transfer = kind.value==="transfer";
    const data = {kind:kind.value,title:name.value.trim(),amount:num(amount),currency:cur.value.toUpperCase(),
      day:day.value,account:accountField.hidden ? "" : account.value.trim(),
      category:categoryField.hidden ? "" : category.value.trim(),settled:paid.hidden ? null : settled.value || null,
      target:transfer ? target.value.trim() : "",target_currency:transfer ? toCur.value.toUpperCase() || null : null,
      target_amount:transfer ? num(targetAmount) || null : null};
    if (original) for (const k in data) data[k]=record[k]??(["target_amount","target_currency","settled"].includes(k)?null:"");
    const recurring=original ? record.repeat==="monthly" : kind.value==="bill" && repeat.value==="monthly";
    Object.assign(data, {
      payer:original ? record.payer||"self" : people.hidden ? "self" : payer.value,
      account_owner:original ? record.account_owner||"self" : people.hidden ? "self" : owner.value,
      repeat:recurring?"monthly":"once",separate:separate.checked,payments:{},
      recipient_code:original?"":recipient.value.trim(),remove_link:!original&&removeLink.checked
    });
    if(recurring){
      const key=data.day.slice(0,7);
      data.payments={...record.payments};
      if(data.settled) data.payments[key]=data.settled;
      else delete data.payments[key];
      data.settled=null;
      data.day=record.series_start||data.day;
    }
    submit.disabled=archive.disabled=true;
    status.textContent="";
    try {
      await save(record.id,{...data,archived,rev:record.rev||0});
    } catch(err) { status.textContent=err.message; }
    finally { submit.disabled=archive.disabled=false; }
  }
  form.onsubmit = ev=>{ev.preventDefault();send(false);};
  return form;
}

export function financeView(root,ctx) {
  let month=now().slice(0,7),code="",tab="home",day="",data,broker,drafts=null,attached={},next=null;
  let generation=0,brokerRun=0,editing=false,checked=0,sourceError="",busy=false;
  let report=null,jumpFilter=null,unified=null,staleOverview=false,calendar=null;
  const noFilters=()=>({account:"",direction:"",status:"",search:"",open:"",failed:false,visible:50});
  // У очереди «На разбор» свои отборы: выбранное в истории не должно прятать ждущие решения операции.
  const filters=noFilters(), queueFilters={...noFilters(),unresolved:true}, accountState={balance:""};
  let primary="history",feedOn=null;
  let menu=null,queue=null,queueError="",queueRun=0,queueBusy=false,panel=null,shown=null,followed=null;
  async function history(){
    const seq=generation;
    tab="history";report=null;editing=false;draw();
    try {
      const answer=await finance("/history?"+new URLSearchParams({month}));
      if(seq===generation&&tab==="history"){report=answer;draw();}
    } catch(err) {
      if(seq===generation&&tab==="history")page.replaceChildren(div("warning",err.message),btn("Назад",()=>go("home")));
    }
  }
  async function reviewAgain(path,payload){
    await finance(path,payload);
    tab="home";
    await refresh();
    if(data)await history();
  }
  function historyPanel(){
    if(!report)return note("Сверяем историю и доступность источников…");
    return historyView(report,{
      coverage:data.coverage||[],back:()=>go("legacy"),
      apply:payload=>reviewAgain("/history/apply",payload),
      forget:(id,m,rev)=>reviewAgain("/history/forget/"+encodeURIComponent(id)+"?"+new URLSearchParams({month:m}),{rev}),
      undo:(m,rev)=>reviewAgain("/history/undo?"+new URLSearchParams({month:m}),{rev}),
      open:item=>{
        const result=item.posted?data.items:drafts;
        const r=result?.find(row=>row.id===item.id);
        if(r)edit(r,!item.posted);else go(item.posted?"book":"review");
      },
    });
  }
  function jump(m,filter={}) {
    jumpFilter=filter;
    tab="book";
    if(m!==month){month=m;refresh();}else draw();
  }
  const page = div("page");
  const costs = new Map();
  const seen=new Set(), signatures=new Set();
  const visible=()=>!document.hidden && page.isConnected && !!page.getClientRects().length;
  root.replaceChildren(page);
  // Прежние вкладки: переходы на них открывают новое место тех же данных.
  const MOVED={plan:"calendar",obligations:"calendar",calendar:"calendar",sources:"history",feed:"history"};
  const go = name=>{
    if(MOVED[name]){primary=MOVED[name];name="home";}
    jumpFilter=null;tab=name;day="";editing=false;
    if (name==="legacy" && drafts?.length && !Object.keys(data.summaries).length &&
      !Object.keys(data.balances?.currencies||{}).length) code=drafts[0].currency;
    draw();
    loadBroker(generation);
  };
  const add = kind => edit({id:crypto.randomUUID(),kind,day:day||(month===data.today.slice(0,7) ?
    data.today : month+"-01"),currency:code||"VND"});
  function edit(r,draft=false) {
    editing=true;
    const form = editor(r,draft,data,async (id,payload)=>{
      const saved=await finance("/"+encodeURIComponent(id),payload);
      editing=false;
      if (tab==="history" && saved.archived) tab="review";
      if (tab!=="home" && (!draft || !saved.archived)) {
        code=saved.currency; month=(r.series_start ? r.day : saved.settled||saved.day).slice(0,7);
        if(plans.includes(saved.kind)) primary="calendar";
        tab=plans.includes(saved.kind) ? "home" : saved.kind==="budget" ? "budget" : "book";
        day="";
      }
      await refresh();
    },()=>{editing=false;draw();loadSources(generation);},async row=>{
      const result=await finance("/"+encodeURIComponent(row.id)+"/undo",{rev:row.rev});
      editing=false;
      if(tab!=="home") tab=result.reopened?"review":"book";
      await refresh();
    });
    page.replaceChildren(form);
    form.querySelector("input").focus({preventScroll:true});
    page.closest(".body")?.scrollTo(0,0);
  }
  const matching = r => r.currency===code || r.target_currency===code;
  const rows = () => data.items.filter(matching);
  function line(r,draft=false) {
    const due = plans.includes(r.kind) && !r.settled;
    const late = due && r.day<data.today;
    const detail = [kinds[r.kind]||"Уточнить направление",r.category,r.account,r.source,date(r.day),
      r.repeat==="monthly" ? "Ежемесячно" : "",
      (due||r.settled||!personal(r)) ? "Владелец счёта · "+parties[r.account_owner||"self"]+" · Плательщик · "+parties[r.payer||"self"] : "",
      !personal(r) && !draft ? "Вне баланса" : "",
      r.settled ? "Исполнено "+date(r.settled) : late ? "Просрочено" : due ? "Ожидается" : ""].filter(Boolean).join(" · ");
    const label=div("line",div("label",bold(r.title),h("small",{},detail)),
      div("value",money(r.amount,r.currency),r.target_amount && h("small",{},"→ "+r.target+" · "+money(r.target_amount,r.target_currency))));
    return btn(label,()=>edit(r,draft),"fin-entry"+(late?" fin-late":""),{"data-kind":r.kind,"data-key":r.id==null?null:String(r.id)});
  }
  const list = (items,empty) => items.length ? div("entries",...items.map(r=>line(r))) : note(empty);
  function review() {
    if (!drafts) return note(sourceError || "Ищем операции в личных источниках…");
    const open=drafts.filter(r=>r.needs_review!==false), quiet=drafts.filter(r=>r.needs_review===false&&!r.confirmed).length;
    const repeats=open.filter(r=>r.possible_duplicate).length;
    return card(pair(title("На проверку"),bold(String(open.length)+(next?" +":""))),
      !data.coverage?.length && note("Бюджет ждёт списка разрешённых личных источников."),
      note("Предложения во всех валютах. В журнал они попадут только после подтверждения. До этого суммы не влияют на остатки."),
      repeats>0 && note("Из них возможных повторов · "+repeats+". Сверьте совпадения перед подтверждением."),
      sourceCoverage(data.coverage),
      !drafts.length && data.coverage?.length>0 && note(next?"Обработана часть месяца.":"Новых предложений за месяц нет."),
      quiet>0 && note("Отказы и предложения решения не требуют · "+quiet+". Они видны в «Истории»."),
      ...open.map(r=>div("draft",line(r,true),note(r.preview),r.reason&&note(r.reason),
        r.evidence?.length>1&&bold("Объединено подтверждений · "+r.evidence.length),
        r.monthly_hint&&note("Возможный ежемесячный платёж"),r.possible_duplicate&&div("warning","Возможный повтор"),
        btn("Проверить",()=>edit(r,true),"ghost"),...nested(r,o=>edit(o,true)))),
      sourceError && div("warning",sourceError),
      next && !sourceError && note("Проверяем более ранние сообщения…"),
      !data.coverage?.length && note("Доступен ручной журнал."),
      service());
  }
  function budgets() {
    const limits=rows().filter(r=>r.kind==="budget");
    return card(pair(title("Лимиты на месяц"),btn("Новый бюджет",()=>add("budget"),"ghost")),
      !limits.length&&note("Создайте общий бюджет или задайте лимиты по категориям."),
      ...limits.map(r=>{
        const left=Number(r.amount)-Number(r.spent);
        return div("block",line(r),pair(r.category||"Все расходы",bold(money(r.spent,code)+" из "+money(r.amount,code))),
          bar(Number(r.spent),Number(r.amount),r.title),div(left<0?"warning":"note",
            (left<0?"Сверх бюджета ":"Осталось ")+money(Math.abs(left),code)));
      }),note("В лимит входят расходы и оплаченные счета. Переводы и погашение основного долга исключены."));
  }
  const reviewLink=btn("",()=>go("review"),"ghost");
  function updateReviewLink(){
    reviewLink.hidden=!drafts?.length;
    if(!reviewLink.hidden)reviewLink.textContent="Предложения ждут проверки · "+drafts.length+(next?" +":"");
  }
  function book() {
    updateReviewLink();
    const result=div("results");
    const search=h("input",{type:"search",placeholder:"Название, счёт, категория","aria-label":"Найти запись"});
    const kind=choose({"":"Все операции",...Object.fromEntries(Object.entries(kinds).filter(([k])=>k!=="budget"))},"",{"aria-label":"Тип операции"});
    const categories=[...new Set(rows().map(r=>r.category).filter(Boolean))];
    const category=choose(Object.fromEntries([["","Все категории"],...categories.map(c=>[c,c])]),"",{"aria-label":"Фильтр категорий"});
    const personalOnly=choose({"":"Все записи",yes:"В балансе",no:"Вне баланса"},"",{"aria-label":"Учёт в балансе"});
    function find(){
      const q=search.value.toLocaleLowerCase().trim();
      const items=rows().filter(r=>r.kind!=="budget"&&(!kind.value||r.kind===kind.value)&&
        (!jumpFilter||(["expense","income","refund","bill"].includes(r.kind)&&(r.settled||r.day).startsWith(month)&&
          (!jumpFilter.category||(["expense","bill","refund"].includes(r.kind)&&(r.category||"Без категории").toLowerCase()===jumpFilter.category.toLowerCase()))&&
          (!jumpFilter.origin||(r.purpose||r.title)===jumpFilter.origin)))&&
        (!category.value||r.category===category.value)&&(!personalOnly.value||((personal(r)&&
        (!plans.includes(r.kind)||!!r.settled))===(personalOnly.value==="yes")))&&[r.title,r.account,r.target,r.category,r.source,kinds[r.kind]]
        .join(" ").toLocaleLowerCase().includes(q));
      result.replaceChildren(list(items,"Нет подходящих записей."));
    }
    if(jumpFilter) {
      kind.value=jumpFilter.kind||"";
      personalOnly.value="yes";
    }
    search.oninput=kind.onchange=category.onchange=personalOnly.onchange=()=>{jumpFilter=null;find();};
    find();
    const past=data.archived.filter(matching);
    return card(pair(title("Журнал"),btn("Указать остаток",()=>add("opening"),"ghost")),
      !data.items.length&&reviewLink,
      jumpFilter&&btn("Снять отбор · "+(jumpFilter.category||jumpFilter.origin||month),()=>go("book"),"ghost"),search,div("filters",kind,category,personalOnly),result,
      past.length>0&&h("details",{},h("summary",{},"Архив · "+past.length),list(past)));
  }
  function service() {
    if (!broker) return note("Загрузка расходов AIbroker…");
    if (!broker.available) return note(broker.reason);
    return div("block",pair(bold("AIbroker · Вера"),bold(money(broker.usd,"USD"))),
      note(date(broker.start)+" – "+date(broker.through)+" по UTC. Начисления сервиса показаны отдельно от списаний со счёта."));
  }
  function proposalRow(item) {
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
    return btn(div("line",div("label",bold(text),h("small",{},info)),
      div("value",sign+money(item.amount,item.currency)),h("span",{"aria-hidden":"true"},"›")),
      ()=>edit(item,true),"fin-proposal",{"data-direction":direction,
        "aria-label":"Сверить · "+text+" · "+money(item.amount,item.currency)+" · "+info});
  }
  function proposalPanel(coverage,firstPass) {
    // All currencies remain visible even if the ledger has no entries in the selected currency.
    return div("card fin-proposals",pair(title("Предложения за месяц"),coverage),
      note("До подтверждения не входят в баланс. Выберите операцию для сверки."),
      div("recent",...drafts.filter(r=>r.classification!=="offer").slice(0,4).map(proposalRow)),
      pair(note("Последние операции · все валюты"),firstPass));
  }
  function preview() {
    if(!drafts) return note(sourceError || "Ищем суммы и проверяем повторы…");
    const items=drafts.filter(r=>r.currency===code&&!r.possible_duplicate&&!stopped(r)&&r.classification!=="unverified"&&r.payer!=="other"&&r.account_owner!=="other");
    if(!items.length) return drafts.length?note("По выбранной валюте нет предложений для предварительного расчёта."):null;
    const bySource=new Map();
    for (const r of items) bySource.set(r.source,(bySource.get(r.source)||0)+1);
    function estimate(kind,label) {
      const selected=items.filter(r=>r.kind===kind);
      if(!selected.length)return null;
      const sum=selected.reduce((total,r)=>total+Number(r.amount),0);
      return div("metric fin-estimate",h("span",{},label),bold(money(sum,code)));
    }
    return div("block",bold("Предварительно · "+code+" · операций "+items.length+(next?"+":"")),
      estimate("income","Возможные доходы"),estimate("expense","Возможные расходы"),
      ...[...bySource].sort((a,b)=>b[1]-a[1]).map(([key,n])=>
        div("category",pair(key,bold(String(n))),bar(n,items.length,key))),
      note("Без возможных повторов. Подтвердите записи, чтобы учесть их в остатках."));
  }
  function home() {
    const s=data.summaries[code];
    const due=data.pending.filter(matching);
    const sum=(name,amount,cls="")=>div("metric "+cls,h("span",{},name),bold(money(amount,code)));
    const coverage=btn(sourceError?"Повторить проверку":drafts?
      "На проверку · "+drafts.length+(next?" +":""):"Ищем операции…",()=>sourceError?refresh():go("review"),"fin-check",{"aria-live":"polite"});
    const notice=(!sourceError&&drafts&&!data.coverage?.length&&!drafts.length)
      ? note("Бюджет · нет разрешённых источников. Доступен ручной журнал.") : null;
    const openCount=due.filter(r=>r.day<data.today).length;
    const firstPass=btn("Разобрать историю",history,"ghost");
    const proposals=drafts?.length?proposalPanel(coverage,firstPass):null;
    const layout=(metrics,...sections)=>div("overview",metrics,proposals,...sections);
    if (!s) return layout(null,div("split",card(title("Сверка по источникам"),
      note("Нет подтверждённых операций в "+code+". Остаток бюджета пока не рассчитан."),preview(),
      !proposals&&coverage,notice,!proposals&&firstPass,
      pair(btn("Начальный остаток",()=>add("opening")),btn("Добавить расход",()=>add("expense")))),
      card(title("Начисления сервиса"),service())));
    const budget=s.left!=null;
    const left=budget ? sum(Number(s.left)<0?"Сверх бюджета":"Остаток бюджета",Math.abs(Number(s.left)),"total") :
      sum("Разница",s.net,"total");
    return layout(div("metrics",sum("Потрачено",s.expense,"minus"),left,sum("Доходы",s.income,"plus")),
      !budget&&pair(note("Общий бюджет на месяц не задан."),btn("Задать лимит",()=>add("budget"),"ghost")),
      div("split",monthly(s,code,jump),card(pair(title("Ближайшие платежи"),btn("Календарь",()=>go("calendar"),"ghost")),
        openCount>0&&div("warning","Просрочено · "+openCount),
        list(due.slice(0,3),"Неисполненных платежей нет."),!proposals&&coverage,notice,!proposals&&firstPass)),
      div("split",card(pair(title("Счета"),btn("Перевод",()=>add("transfer"),"ghost")),
        ...s.accounts.map(a=>pair(a.account||"Без счёта",bold(money(a.balance,code)))),
        note("Остатки рассчитаны по записям по конец выбранного месяца, без будущих списаний."),
        btn("Указать остаток",()=>add("opening"),"ghost")),
        card(pair(title("Категории"),btn("Бюджеты",()=>go("budget"),"ghost")),
          !s.categories.length&&note("Пока нет расходов."),
          ...s.categories.map(r=>div("category",pair(btn(r.category,()=>jump(month,{category:r.category}),"ghost"),bold(money(r.amount,code))),
            bar(Math.abs(Number(r.amount)),Math.max(Math.abs(Number(s.expense)),Math.abs(Number(r.amount))),r.category))))),
      div("split",trend(s,code,month),card(title("Источники дохода"),
        ...s.origins.map(r=>pair(btn(r.name,()=>jump(month,{kind:"income",origin:r.name}),"ghost"),bold(money(r.amount,code)))),
        !s.origins.length&&note("За месяц нет подтверждённых доходов."),service())));
  }
  function sectionTabs(items, selected, select) {
    const previous = page.querySelector(".fin-tabs")?.scrollLeft ?? 0;
    const nav = h("nav", {class:"fin-tabs", "aria-label":"Разделы финансов", "data-key":"finance-tabs"},
      ...items.map(([key,label])=>btn(label,()=>select(key),"",{"aria-pressed":String(selected===key),"data-tab":key})));
    requestAnimationFrame(() => {
      if (!nav.isConnected) return;
      const active = nav.querySelector('[aria-pressed="true"]');
      if (!active) return;
      nav.scrollLeft = Math.min(active.offsetLeft, Math.max(previous, active.offsetLeft + active.offsetWidth - nav.clientWidth));
    });
    return nav;
  }
  const ASKED=["questions","proposals"];
  /** Вопросы и предложения есть в меню, пока они есть, неизвестны или открыты. */
  const sections=()=>[["history","Баланс"],["calendar","Календарь"],["unresolved","На разбор"],
    ...(feedOn?.enabled?[["questions","Вопросы"],["proposals","Предложения"]].filter(([key])=>primary===key||menu?.[key]!==0):[])];
  function menuBar(){
    const nav=sectionTabs(sections(),primary,key=>{primary=key;filters.visible=queueFilters.visible=50;draw();});
    paintMenu(nav);
    return nav;
  }
  function paintMenu(nav){
    for(const [key,count,more] of [["unresolved",menu?.review],...ASKED.map(k=>[k,menu?.[k],menu?.more])]) {
      const item=nav.querySelector(`[data-tab="${key}"]`);
      if(item) paintCount(item,count,more);
    }
  }
  const shownMenu=()=>tab==="home"&&!editing&&data&&unified&&page.querySelector(":scope > .fin-tabs");
  function countsChanged(next){
    if(next===menu||next.month!==month) return; // a failed read repeats the numbers we already have
    menu=next;
    const nav=shownMenu();
    if(!nav) return;
    if([...nav.children].map(b=>b.dataset.tab).join()===sections().map(([key])=>key).join()) paintMenu(nav);
    else nav.replaceWith(menuBar());
    // The open list follows its number: the same change on the server moved both.
    // Each new number is followed once: a list that still differs does not start a circle of requests.
    const [late,now]=primary==="unresolved" ? [queue&&queue.cursor!==menu.cursor,menu.cursor]
      : [ASKED.includes(primary)&&menu[primary]!=null&&shown!=null&&menu[primary]!==shown,menu[primary]];
    if(!late) followed=null;
    else if(followed!==now) {
      if(primary==="unresolved") {followed=now;loadQueue();}
      else if(!panel.contains(document.activeElement)) {followed=now;panel.reload();}
    }
  }
  async function loadQueue(){
    const run=++queueRun;
    queueBusy=true;queueError="";
    try {
      const answer=await finance("/queue?"+new URLSearchParams({month}));
      if(run!==queueRun) return;
      queue=answer;
      if(menu&&queue.cursor!==menu.cursor) recount(month);
    } catch(err) {
      if(run!==queueRun) return;
      queueError=err.message;followed=null;
    }
    queueBusy=false;
    if(primary==="unresolved"&&tab==="home"&&data&&!editing) preserve(page,draw);
  }
  function queueView(actions){
    if(!queue&&!queueBusy&&!queueError) loadQueue();
    const problem=queueError&&div("warning",queueError,btn("Повторить",()=>{loadQueue();draw();},"ghost"));
    if(queue) return div("block",problem,unifiedHistory({...unified,items:queue.items,next:null},queueFilters,actions));
    return h("section",{class:"fin-card fin-ledger","aria-label":"История транзакций"},title("Неразобранные"),problem||note("Собираем очередь…"));
  }
  function questionsView(){
    shown=null;
    panel=questionsPanel({finance,presets,proposals:primary==="proposals",
      onShown:count=>{shown=count;if(menu&&menu[primary]!=null&&menu[primary]!==count) recount(month);},
      onAnswered:()=>{
        recount(month);
        feedState(finance).then(s=>{feedOn=s;});
        // Экран не перерисовывается: под вопросом остаётся ответ «Записано». Историю покажет переход на неё.
        finance("/overview").then(answer=>{unified=answer;calendar?.view.reload();},()=>{staleOverview=true;});
      }});
    return panel;
  }
  function drawUnified(){
    if (!unified) {
      page.replaceChildren(title("Финансы"),note("Не удалось загрузить баланс и историю. Данные не считаются нулевыми."),
        btn("Повторить",()=>refresh(),"ghost"),btn("Ручной журнал и исключения",()=>go("legacy"),"ghost"));
      return;
    }
    nameAccounts([...unified.connections.map(c=>c.account),...unified.account_options.map(a=>a.name)]);
    filters.feed=Boolean(feedOn?.enabled);
    filters.waiting=feedOn?.review||0;
    page.replaceChildren(...[h("header",{class:"fin-head fin-head-unified"},h("h1",{},"Финансы")),
      menuBar(),staleOverview?note("Обновление недоступно. Показаны ранее прочитанные данные."):null,
      ...(primary==="history"?firstPage():primary==="calendar"?calendarPage():[ASKED.includes(primary)?questionsView():queueView(rowActions)]),
      h("footer",{class:"fin-footer"},btn("Ручной журнал и исключения",()=>go("legacy"),"ghost"))].filter(Boolean));
  }
  function firstPage(){
    const existing=new Set(unified.items.map(item=>item.id));
    const additions=(drafts||[]).filter(r=>!existing.has(r.id)).map(row=>({...row,origin:"candidate",movement_day:row.day}));
    const combined={...unified,items:[...unified.items.map(r=>({...r,...attached[r.id]})),...additions].sort((a,b)=>b.movement_day.localeCompare(a.movement_day))};
    if(unified.next&&narrowed(filters)&&!filters.failed) loadRest();
    const [now,accounts,links]=accountsPanel(unified,{finance,state:accountState,redraw:()=>preserve(page,draw),reload,refresh,month,
      today:data.today,bybit:data.bybit,coverage:data.coverage,sourceError,setMonth:value=>{month=value;refresh();}});
    return [balanceLines(unified,{finance,reload}),now,accounts,unifiedHistory(combined,filters,rowActions),links];
  }
  function calendarPage(){
    calendar??={view:financeCalendar({finance,today:data.today,rowActions,edit:row=>edit(row),add,
      plan:e=>edit({id:crypto.randomUUID(),kind:"bill",repeat:"monthly",day:e.day,title:e.title,account:e.account,
        amount:e.amount,currency:e.currency})}),debts:debtsPanel()};
    return [calendar.view,calendar.debts];
  }
  /** Долги и обязательства с правкой читаются, когда их открыли. */
  function debtsPanel(){
    const body=div("block"), panel=h("details",{class:"fin-card fin-debts"},h("summary",{},h("h2",{},"Долги и обязательства")),body);
    panel.ontoggle=()=>{if(panel.open&&!body.childElementCount)body.append(obligationsPanel({finance,onSaved:()=>calendar?.view.reload()}));};
    return panel;
  }
  async function reload(){
    unified=await finance("/overview");
    filters.failed=false;
    if(tab==="home"&&!editing) preserve(page,draw);
  }
  let restRun=null;
  /** Отбор и поиск смотрят во все операции: остальные страницы дочитываются сами. */
  function loadRest(){
    if(restRun===unified) return;
    restRun=unified;
    rowActions.loadOlder();
  }
  const rowActions={
    edit:row=>edit(row),review:row=>edit({...drafts?.find(item=>item.id===row.id),...row,
      kind:row.classification==="unverified"?"unknown":row.kind},true),redraw:()=>preserve(page,draw),
    async decide(row,mine) {
      const saved=await finance("/poster/review",{id:row.id,seen:row.seen,mine});
      unified={...unified,items:unified.items.map(r=>r.id===saved.id?{...r,...saved}:r)};
      if(primary==="unresolved") await loadQueue();else {queue=null;recount(month);preserve(page,draw);}
    },
    async classify(row,text,future) {
      const closed=await classify(finance,row,text,future);
      if(feedOn?.enabled) feedOn.review=Math.max(0,feedOn.review-closed);
      filters.open=queueFilters.open="";
      queue=null;recount(month);
      await reload();
    },
    async auto(path,body) {
      await finance(path,body);
      queue=null;recount(month);
      await reload();
    },
    async pair(row,two,same) {
      await finance("/pairs",{pairs:[{one:row.ref,two,same}]});
      filters.open=queueFilters.open="";
      await reload();
    },
    async loadOlder() {
      const prev=unified, wide=!narrowed(filters);
      filters.failed=false;
      try {
        const more=await finance("/overview?"+new URLSearchParams(prev.next));
        if (unified!==prev) return;
        const known=new Set(prev.items.map(r=>r.id));
        unified={...prev,next:more.next,items:[...prev.items,...more.items.filter(r=>!known.has(r.id))]};
        if(wide) filters.visible+=50;
      } catch {
        if (unified!==prev) return;
        filters.failed=true;
      }
      if(tab==="home"&&primary==="history"&&!editing) preserve(page,draw);
    },
  };
  function draw(){
    if (editing || !data) return;
    if (tab==="home") {drawUnified();return;}
    const available=[...new Set([...Object.keys(data.balances?.currencies||{}),...Object.keys(data.summaries),...data.archived.map(r=>r.currency),
      ...(drafts||[]).map(r=>r.currency),code])];
    const period=h("input",{type:"month",value:month,"aria-label":"Период",min:"0002-01",max:"9999-11",
      onchange:ev=>{if(ev.target.value){month=ev.target.value;day="";jumpFilter=null;if(tab==="history")tab="home";refresh();}}});
    const currency=choose(Object.fromEntries(available.map(k=>[k,k])),code,{"aria-label":"Валюта",
      onchange:ev=>{code=ev.target.value;jumpFilter=null;draw();}});
    const tabs={home:"Баланс и история",legacy:"Обзор",book:"Журнал",budget:"Бюджет",review:"Проверка"};
    const stamp = new Date(month+"-01T12:00:00Z").toLocaleDateString("ru-RU",
      {month:"long",year:"numeric",timeZone:"UTC"}).replace(/ г\.$/,"");
    const periodPicker = h("label",{class:"fin-month"},h("span",{},stamp),icon("down",14),period);
    period.onclick=()=>period.showPicker?.();
    page.replaceChildren(...[div("head",pair(h("h1",{},"Финансы"),btn("+ Запись",()=>add("expense"),"primary")),
      div("period",periodPicker,currency,btn(icon("refresh",15),()=>{costs.clear();if(tab==="history")tab="home";refresh();},"",{"aria-label":"Обновить финансы"}))),
      sectionTabs(Object.entries(tabs),tab,go),
      tab==="legacy"&&balanceChart({data,code,finance,onChange:(resp,newCode)=>{
        data.balances=resp;code=newCode;draw();
      }}),
      sourceError&&tab!=="review"&&div("warning",sourceError),
      ({home,legacy:home,book,budget:budgets,review,history:historyPanel})[tab]()
    ].filter(Boolean));
  }
  function repaint() {
    if (editing || ["budget","history"].includes(tab)) return;
    if (tab==="book") {updateReviewLink();return;}
    if (page.querySelector("details[open],.fin-centres[aria-busy=true],.fin-centres-plot:focus,.fin-lines-plot:focus")) return;
    preserve(page,draw);
  }
  /** Расходы AIbroker показывает только «Обзор», поэтому до него они не запрашиваются. */
  async function loadBroker(seq){
    if(tab!=="legacy"||!data||broker||brokerRun===seq) return;
    brokerRun=seq;
    const hit=costs.get(month);
    const b=hit && Date.now()-hit.at<120000 ? hit.value :
      await finance("/broker?month="+month).catch(()=>({available:false,reason:"Начисления AIbroker недоступны."}));
    if(seq!==generation) return;
    if(b.available && b!==hit?.value) costs.set(month,{value:b,at:Date.now()});
    broker=b;repaint();
  }
  async function loadSources(seq){
    if (busy || !visible() || !data || editing || sourceError || (drafts && !next)) return;
    busy=true;
    try {
      do {
        const before=next||"";
        const r=await finance("/suggestions?"+new URLSearchParams({month,before}));
        if (seq!==generation) return;
        drafts ??= [];
        for (const [id,found] of Object.entries(r.attached||{})) {
          const kept=attached[id]??={others:[],evidence:[id]};
          kept.others.push(...found.others);kept.evidence.push(...found.evidence.slice(1));
        }
        const first=drafts.length===0;
        for (const item of r.items) {
          if (seen.has(item.id)) continue;
          const merged=item.proof&&drafts.find(d=>d.proof===item.proof);
          if(merged){
            merged.evidence.push(...item.evidence);
            merged.others.push(...item.others.filter(o=>o.id.split("-")[1]!==item.id.split("-")[1])); // цитаты из других писем
            for(const field of ["payer","account_owner"]) {
              if(merged[field]!==item[field]){
                merged[field]="unknown";
                merged.reason="У источников разные сведения об участниках. Проверьте их перед подтверждением.";
              }
            }
            if (item.merchant?.mixed||merged.merchant?.id!==item.merchant?.id||
                merged.merchant?.category!==item.merchant?.category||merged.payer!=="self"||merged.account_owner!=="self") {
              if (merged.rule) {delete merged.rule;delete merged.category;}
              merged.reason="В подтверждениях есть расхождения. Проверьте их по отдельности.";
            }
            seen.add(item.id);continue;
          }
          const key=[item.day,item.currency,Number(item.amount)].join("/");
          drafts.push({...item,possible_duplicate:item.possible_duplicate||signatures.has(key)||Boolean(item.twin)&&signatures.has(item.twin)});
          signatures.add(key);if(item.twin)signatures.add(item.twin);seen.add(item.id);
        }
        if (before && before===r.next) throw new Error();
        next=r.next;
        if(!before) data.coverage=r.coverage||[];
        else for(const c of r.coverage||[]) {
          const prev=data.coverage.find(x=>x.source===c.source);
          if(prev) prev.latest ||= c.latest;
        }
        if (first && drafts.length && !Object.keys(data.summaries).length && !Object.keys(data.balances?.currencies||{}).length) code=drafts[0].currency;
        if (next && !before) repaint();
      } while (next && visible() && !editing);
    } catch {
      if (seq===generation) sourceError="Источники Веры недоступны. Повторите проверку.";
    } finally {
      if(seq===generation){busy=false;repaint();}
    }
  }
  async function refresh({keepInput=false}={}){
    if (editing || (keepInput&&(page.querySelector("details[open]")||!visible()||busy||Date.now()-checked<120000||!["home","legacy"].includes(tab)))) return;
    const seq=++generation, asked=month;
    // Фоновое чтение рисует поверх нынешнего экрана: без заставки и без сброса прокрутки.
    const background=keepInput&&Boolean(data);
    checked=Date.now();
    if(!background){data=null;page.replaceChildren(note("Загружаем финансы…"));}
    try {
      const [result,balances,bybit,overview]=await Promise.all([
        finance("?month="+month),finance("/balances?month="+month).catch(()=>null),
        finance("/bybit/status").catch(()=>null),finance("/overview").catch(()=>null)
      ]);
      if(seq!==generation)return;
      staleOverview=!overview&&background&&Boolean(unified);
      unified=overview || (background ? unified : null);
      filters.failed=false;
      calendar?.view.reload();
      data={...result,balances,bybit};month=result.month;broker=null;sourceError="";drafts=null;attached={};next=null;
      busy=false;seen.clear();signatures.clear();
      if(background&&primary==="unresolved") loadQueue();
      else {queue=null;queueRun+=1;queueBusy=false;queueError="";}
      if(seq>1||month!==asked) recount(month);  // при открытии числа уже запросила подписка меню
      if(!code) code=Object.keys(data.balances?.currencies||{})[0]||Object.keys(data.summaries)[0]||"VND";
      if(background)preserve(page,draw);else draw();
      loadSources(seq);
      loadBroker(seq);
    } catch(err) {
      if(seq!==generation)return;
      // Фоновая ошибка не стирает последние данные: предупреждение ложится сверху до следующего чтения.
      if(background){staleOverview=Boolean(unified);repaint();page.querySelector(":scope > .fin-warning.fin-background")?.remove();page.prepend(div("warning fin-background",err.message));}
      else page.replaceChildren(div("warning",err.message),btn("Повторить",()=>refresh()));
    }
  }
  const resume=()=>{
    if(!page.isConnected) {
      document.removeEventListener("visibilitychange",resume);
      observer.disconnect();
    } else if(visible()) loadSources(generation);
  };
  const observer=new ResizeObserver(resume);
  observer.observe(page);
  document.addEventListener("visibilitychange",resume);
  const recount=watchCounts(page,finance,month,countsChanged);
  feedState(finance).then(s=>{feedOn=s;if(s.enabled&&tab==="home"&&!editing&&data)draw();});
  refresh();
  return {refresh};
}
