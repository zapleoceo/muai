/** Меню разделов Финансов: вкладки с прокруткой к выбранной, числа у пунктов и догон списка за новым числом. */
import { h } from "../dom.js";
import { ASKED } from "./finance-asked.js";
import { paintCount } from "./finance-menu.js";
import { loadQueue } from "./finance-queue.js";
import { btn } from "./finance-ui.js";

/** Ряд вкладок; прежняя прокрутка ряда сохраняется, выбранная вкладка остаётся на виду. */
export function sectionTabs(page, items, selected, select) {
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

/** Вопросы и предложения есть в меню, пока они есть, неизвестны или открыты. */
const sections=s=>[["history","Баланс"],["calendar","Календарь"],["unresolved","На разбор"],
  ...(s.feedOn?.enabled?[["questions","Вопросы"],["proposals","Предложения"]].filter(([key])=>s.primary===key||s.menu?.[key]!==0):[]),["sources","Источники"]];

export function menuBar(s, act){
  const nav=sectionTabs(s.page,sections(s),s.primary,key=>{s.primary=key;s.filters.visible=s.queueFilters.visible=50;act.draw();});
  paintMenu(s,nav);
  return nav;
}

function paintMenu(s, nav){
  for(const [key,count,more] of [["unresolved",s.menu?.review],...ASKED.map(k=>[k,s.menu?.[k],s.menu?.more])]) {
    const item=nav.querySelector(`[data-tab="${key}"]`);
    if(item) paintCount(item,count,more);
  }
}

const shownMenu=s=>s.tab==="home"&&!s.editing&&s.data&&s.unified&&s.page.querySelector(":scope > .fin-tabs");

/** Новые числа меню из `watchCounts`; открытый список догоняет своё число один раз. */
export function countsChanged(s, act, counts){
  if(counts===s.menu||counts.month!==s.month) return; // a failed read repeats the numbers we already have
  s.menu=counts;
  const nav=shownMenu(s);
  if(!nav) return;
  if([...nav.children].map(b=>b.dataset.tab).join()===sections(s).map(([key])=>key).join()) paintMenu(s,nav);
  else nav.replaceWith(menuBar(s,act));
  // The open list follows its number: the same change on the server moved both.
  // Each new number is followed once: a list that still differs does not start a circle of requests.
  const [late,now]=s.primary==="unresolved" ? [s.queue&&s.queue.cursor!==s.menu.cursor,s.menu.cursor]
    : [ASKED.includes(s.primary)&&s.menu[s.primary]!=null&&s.shown!=null&&s.menu[s.primary]!==s.shown,s.menu[s.primary]];
  if(!late) s.followed=null;
  else if(s.followed!==now) {
    if(s.primary==="unresolved") {s.followed=now;loadQueue(s,act);}
    else if(!s.panel.contains(document.activeElement)) {s.followed=now;s.panel.reload();}
  }
}
