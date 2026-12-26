/** «На разбор»: вся очередь месяца с сервера (`/queue`) со своими отборами, не из «Истории транзакций». */
import { h } from "../dom.js";
import { preserve } from "../preserve.js";
import { finance } from "./finance-request.js";
import { btn, div, note, title } from "./finance-ui.js";
import { unifiedHistory } from "./finance-unified.js";

/** Новое чтение отменяет ответ прежнего; число меню перечитывается, если курсор очереди с ним разошёлся. */
export async function loadQueue(s, act){
  const run=++s.queueRun;
  s.queueBusy=true;s.queueError="";
  try {
    const answer=await finance("/queue?"+new URLSearchParams({month:s.month}));
    if(run!==s.queueRun) return;
    s.queue=answer;
    if(s.menu&&s.queue.cursor!==s.menu.cursor) act.recount(s.month);
  } catch(err) {
    if(run!==s.queueRun) return;
    s.queueError=err.message;s.followed=null;
  }
  s.queueBusy=false;
  if(s.primary==="unresolved"&&s.tab==="home"&&s.data&&!s.editing) preserve(s.page,act.draw);
}

export function queueView(s, act){
  if(!s.queue&&!s.queueBusy&&!s.queueError) loadQueue(s,act);
  const problem=s.queueError&&div("warning",s.queueError,btn("Повторить",()=>{loadQueue(s,act);act.draw();},"ghost"));
  if(s.queue) return div("block",problem,unifiedHistory({...s.unified,items:s.queue.items,next:null},s.queueFilters,act.rowActions));
  return h("section",{class:"fin-card fin-ledger","aria-label":"История транзакций"},title("Неразобранные"),problem||note("Собираем очередь…"));
}
