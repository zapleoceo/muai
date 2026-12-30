/**
 * Действия строк истории и очереди: правка, сверка, решение «моё или нет», объяснение с правилом на будущее,
 * автоправило, пара «та же покупка» и дочитывание ранних страниц. Объект создаётся один раз на экран.
 */
import { preserve } from "../preserve.js";
import { classify } from "./finance-feed.js";
import { finance } from "./finance-request.js";
import { narrowed } from "./finance-unified.js";

export function rowActions(s, act) {
  return {
    edit:row=>act.edit(row),review:row=>act.edit({...s.drafts?.find(item=>item.id===row.id),...row,
      kind:row.classification==="unverified"?"unknown":row.kind},true),redraw:()=>preserve(s.page,act.draw),
    async decide(row,mine) {
      if(row.asks==="account" || row.owner_answer) {
        await finance("/accounts/answer",{id:row.id,rev:row.rev,mine});
        s.queue=null;act.recount(s.month);
        return act.reload();
      }
      const saved=await finance("/poster/review",{id:row.id,seen:row.seen,mine});
      s.unified={...s.unified,items:s.unified.items.map(r=>r.id===saved.id?{...r,...saved}:r)};
      if(s.primary==="unresolved") await act.loadQueue();else {s.queue=null;act.recount(s.month);preserve(s.page,act.draw);}
    },
    async classify(row,text,future) {
      const closed=await classify(finance,row,text,future);
      if(s.feedOn?.enabled) s.feedOn.review=Math.max(0,s.feedOn.review-closed);
      s.filters.open=s.queueFilters.open="";
      s.queue=null;act.recount(s.month);
      await act.reload();
    },
    async auto(path,body) {
      await finance(path,body);
      s.queue=null;act.recount(s.month);
      await act.reload();
    },
    async pair(row,two,same) {
      await finance("/pairs",{pairs:[{one:row.ref,two,same}]});
      s.filters.open=s.queueFilters.open="";
      s.queue=null;act.recount(s.month);
      await act.reload();
    },
    async loadOlder() {
      const prev=s.unified, wide=!narrowed(s.filters);
      s.filters.failed=false;
      try {
        const more=await finance("/overview?"+new URLSearchParams(prev.next));
        if (s.unified!==prev) return;
        const known=new Set(prev.items.map(r=>r.id));
        s.unified={...prev,next:more.next,items:[...prev.items,...more.items.filter(r=>!known.has(r.id))]};
        if(wide) s.filters.visible+=50;
      } catch {
        if (s.unified!==prev) return;
        s.filters.failed=true;
      }
      if(s.tab==="home"&&s.primary==="history"&&!s.editing) preserve(s.page,act.draw);
    },
  };
}
