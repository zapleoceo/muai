/** «Разобрать историю»: предпросмотр месяца, применение и забывание правил групп, отмена последней группы. */
import { historyView } from "./finance-history.js";
import { finance } from "./finance-request.js";
import { btn, div, note } from "./finance-ui.js";

export async function history(s, act){
  const seq=s.generation;
  s.tab="history";s.report=null;s.editing=false;act.draw();
  try {
    const answer=await finance("/history?"+new URLSearchParams({month:s.month}));
    if(seq===s.generation&&s.tab==="history"){s.report=answer;act.draw();}
  } catch(err) {
    if(seq===s.generation&&s.tab==="history")s.page.replaceChildren(div("warning",err.message),btn("Назад",()=>act.go("home")));
  }
}

/** Решение по истории меняет журнал: экран перечитывается и снова показывает разбор. */
async function reviewAgain(s, act, path, payload){
  await finance(path,payload);
  s.tab="home";
  await act.refresh();
  if(s.data)await history(s,act);
}

export function historyPanel(s, act){
  if(!s.report)return note("Сверяем историю и доступность источников…");
  return historyView(s.report,{
    coverage:s.data.coverage||[],back:()=>act.go("legacy"),
    apply:payload=>reviewAgain(s,act,"/history/apply",payload),
    forget:(id,m,rev)=>reviewAgain(s,act,"/history/forget/"+encodeURIComponent(id)+"?"+new URLSearchParams({month:m}),{rev}),
    undo:(m,rev)=>reviewAgain(s,act,"/history/undo?"+new URLSearchParams({month:m}),{rev}),
    open:item=>{
      const result=item.posted?s.data.items:s.drafts;
      const r=result?.find(row=>row.id===item.id);
      if(r)act.edit(r,!item.posted);else act.go(item.posted?"book":"review");
    },
  });
}
