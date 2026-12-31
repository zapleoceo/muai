/**
 * Книга владельца. Все числа приходят из API. Данные источников остаются предложениями.
 * Состояние экрана живёт в одном объекте `s`, действия экрана — в `act`; разделы получают оба аргументами.
 */
import { h } from "../dom.js";
import { preserve } from "../preserve.js";
import { rowActions } from "./finance-actions.js";
import { ASKED, questionsView } from "./finance-asked.js";
import { firstPage, sourcesPage } from "./finance-balance.js";
import { updateReviewLink } from "./finance-book.js";
import { nameAccounts } from "./finance-chart-kit.js";
import { editor } from "./finance-entry.js";
import { feedState } from "./finance-feed.js";
import { emptyBook } from "./finance-figures.js";
import { drawLegacy } from "./finance-legacy.js";
import { watchCounts } from "./finance-menu.js";
import { loadBroker } from "./finance-overview.js";
import { calendarPage } from "./finance-plans.js";
import { loadQueue, queueView } from "./finance-queue.js";
import { finance } from "./finance-request.js";
import { loadSources } from "./finance-review.js";
import { history } from "./finance-rules.js";
import { countsChanged, menuBar } from "./finance-tabs.js";
import { btn, div, note, title, visible } from "./finance-ui.js";
import { now, plans } from "./finance-words.js";
import { readShown } from "../visible.js";

// Прежние вкладки: переходы на них открывают новое место тех же данных.
const MOVED={plan:"calendar",obligations:"calendar",calendar:"calendar",sources:"sources",feed:"history"};
const noFilters=()=>({account:"",direction:"",status:"",search:"",open:"",failed:false,visible:50});

export function financeView(root) {
  const page = div("page");
  const s = {page, month:now().slice(0,7), code:"", tab:"home", day:"", data:null, broker:null, drafts:null, attached:{}, next:null,
    generation:0, brokerRun:0, editing:false, checked:0, sourceError:"", busy:false,
    report:null, jumpFilter:null, unified:null, staleOverview:false, calendar:null,
    // У очереди «На разбор» свои отборы: выбранное в истории не должно прятать ждущие решения операции.
    filters:noFilters(), queueFilters:{...noFilters(),unresolved:true}, accountState:{balance:""},
    primary:"history", feedOn:null, menu:null, queue:null, queueError:"", queueRun:0, queueBusy:false,
    panel:null, shown:null, followed:null, restRun:null, reviewLink:null,
    costs:new Map(), seen:new Set(), signatures:new Set()};
  const act = {draw, go, jump, add, edit, refresh, reload, repaint, recount:null,
    history:()=>history(s,act), loadQueue:()=>loadQueue(s,act)};
  act.rowActions = rowActions(s, act);
  root.replaceChildren(page);
  function jump(m,filter={}) {
    s.jumpFilter=filter;
    s.tab="book";
    if(m!==s.month){s.month=m;refresh();}else draw();
  }
  function go(name){
    if(MOVED[name]){s.primary=MOVED[name];name="home";}
    s.jumpFilter=null;s.tab=name;s.day="";s.editing=false;
    if (name==="legacy" && s.drafts?.length && emptyBook(s.data)) s.code=s.drafts[0].currency;
    draw();
    loadBroker(s,act,s.generation);
  }
  function add(kind) {
    edit({id:crypto.randomUUID(),kind,day:s.day||(s.month===s.data.today.slice(0,7) ?
      s.data.today : s.month+"-01"),currency:s.code||"VND"});
  }
  function edit(r,draft=false) {
    s.editing=true;
    const form = editor(r,draft,s.data,async (id,payload)=>{
      const saved=await finance("/"+encodeURIComponent(id),payload);
      s.editing=false;
      if (s.tab==="history" && saved.archived) s.tab="review";
      if (s.tab!=="home" && (!draft || !saved.archived)) {
        s.code=saved.currency; s.month=(r.series_start ? r.day : saved.settled||saved.day).slice(0,7);
        if(plans.includes(saved.kind)) s.primary="calendar";
        s.tab=plans.includes(saved.kind) ? "home" : saved.kind==="budget" ? "budget" : "book";
        s.day="";
      }
      await refresh();
    },()=>{s.editing=false;draw();loadSources(s,act,s.generation);},async row=>{
      const result=await finance("/"+encodeURIComponent(row.id)+"/undo",{rev:row.rev});
      s.editing=false;
      if(s.tab!=="home") s.tab=result.reopened?"review":"book";
      await refresh();
    });
    page.replaceChildren(form);
    form.querySelector("input").focus({preventScroll:true});
    page.closest(".body")?.scrollTo(0,0);
  }
  s.reviewLink=btn("",()=>go("review"),"ghost");
  function drawUnified(){
    if (!s.unified) {
      page.replaceChildren(title("Финансы"),note("Не удалось загрузить баланс и историю. Данные не считаются нулевыми."),
        btn("Повторить",()=>refresh(),"ghost"),btn("Ручной журнал и исключения",()=>go("legacy"),"ghost"));
      return;
    }
    nameAccounts([...s.unified.connections.map(c=>c.account),...s.unified.account_options.map(a=>a.name)]);
    s.filters.feed=Boolean(s.feedOn?.enabled);
    s.filters.waiting=s.feedOn?.review||0;
    page.replaceChildren(...[h("header",{class:"fin-head fin-head-unified"},h("h1",{},"Финансы")),
      menuBar(s,act),s.staleOverview?note("Обновление недоступно. Показаны ранее прочитанные данные."):null,
      ...(s.primary==="history"?firstPage(s,act):s.primary==="calendar"?calendarPage(s,act):s.primary==="sources"?sourcesPage(s,act):[ASKED.includes(s.primary)?questionsView(s,act):queueView(s,act)]),
      h("footer",{class:"fin-footer"},btn("Ручной журнал и исключения",()=>go("legacy"),"ghost"))].filter(Boolean));
  }
  async function reload(){
    s.unified=await finance("/overview");
    s.filters.failed=false;
    if(s.tab==="home"&&!s.editing) preserve(page,draw);
    await s.centered?.reload();
  }
  function draw(){
    if (s.editing || !s.data) return;
    if (s.tab==="home") {drawUnified();return;}
    drawLegacy(s,act);
  }
  function repaint() {
    if (s.editing || ["budget","history"].includes(s.tab)) return;
    if (s.tab==="book") {updateReviewLink(s);return;}
    if (page.querySelector("details[open],.fin-centres[aria-busy=true],.fin-centres-plot:focus,.fin-lines-plot:focus")) return;
    preserve(page,draw);
  }
  async function refresh({keepInput=false}={}){
    if (s.editing || (keepInput&&(page.querySelector("details[open]")||!visible(page)||s.busy||Date.now()-s.checked<120000||!["home","legacy"].includes(s.tab)))) return;
    const seq=++s.generation, asked=s.month;
    // Фоновое чтение рисует поверх нынешнего экрана: без заставки и без сброса прокрутки.
    const background=keepInput&&Boolean(s.data);
    s.checked=Date.now();
    if(!background){s.data=null;page.replaceChildren(note("Загружаем финансы…"));}
    try {
      const [result,balances,bybit,overview]=await Promise.all([
        finance("?month="+s.month),finance("/balances?month="+s.month).catch(()=>null),
        finance("/bybit/status").catch(()=>null),finance("/overview").catch(()=>null)
      ]);
      if(seq!==s.generation)return;
      s.staleOverview=!overview&&background&&Boolean(s.unified);
      s.unified=overview || (background ? s.unified : null);
      s.filters.failed=false;
      // The same centered chart belongs to both tabs; a calendar reload already refreshes it.
      if(s.calendar) s.calendar.view.reload(); else s.centered?.reload();
      s.data={...result,balances,bybit};s.month=result.month;s.broker=null;s.sourceError="";s.drafts=null;s.attached={};s.next=null;
      s.busy=false;s.seen.clear();s.signatures.clear();
      if(background&&s.primary==="unresolved") loadQueue(s,act);
      else {s.queue=null;s.queueRun+=1;s.queueBusy=false;s.queueError="";}
      if(seq>1||s.month!==asked) act.recount(s.month);  // при открытии числа уже запросила подписка меню
      if(!s.code) s.code=Object.keys(s.data.balances?.currencies||{})[0]||Object.keys(s.data.summaries)[0]||"VND";
      if(background)preserve(page,draw);else draw();
      loadSources(s,act,seq);
      loadBroker(s,act,seq);
    } catch(err) {
      if(seq!==s.generation)return;
      // Фоновая ошибка не стирает последние данные: предупреждение ложится сверху до следующего чтения.
      if(background){s.staleOverview=Boolean(s.unified);repaint();page.querySelector(":scope > .fin-warning.fin-background")?.remove();page.prepend(div("warning fin-background",err.message));}
      else page.replaceChildren(div("warning",err.message),btn("Повторить",()=>refresh()));
    }
  }
  const resume=()=>{
    if(!page.isConnected) {
      document.removeEventListener("visibilitychange",resume);
      observer.disconnect();
    } else if(visible(page)) loadSources(s,act,s.generation);
  };
  const observer=new ResizeObserver(resume);
  observer.observe(page);
  document.addEventListener("visibilitychange",resume);
  act.recount=watchCounts(page,finance,s.month,counts=>countsChanged(s,act,counts));
  feedState(finance).then(state=>{s.feedOn=state;if(state.enabled&&s.tab==="home"&&!s.editing&&s.data)draw();});
  const ready=refresh();
  readShown(page,()=>refresh({keepInput:true}),{every:120_000,fresh:true});
  return {ready, refresh};
}
