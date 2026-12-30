/** Решения владельца используют существующие редакторы предложений и запусков. */
import { arrive } from "../apps.js";
import { h } from "../kit.js";
import { store } from "../store.js";

export function inboxDecisions(ctx) {
  const proposals=h("div",{"data-view":"prompt-proposals"});
  const transfers=h("div");
  const issue=h("p",{role:"status"});
  const root=h("section",{class:"stack inbox-decisions",hidden:true,"aria-label":"Решения по правилам и передачам"},proposals,transfers,issue);
  let view, target, reading, sequence=0;
  const rows=new Map();
  function aim(params) {
    target=params;
    if(params?.proposal){
      root.hidden=proposals.hidden=false;
      view?.aim({proposal:params.proposal});
      proposals.querySelector("details")?.setAttribute("open","");
      if(!view)void refresh();
    }
    if(params?.transfers){void refresh();transfers.scrollIntoView({block:"center"});}
  }
  function refresh(){
    if(!reading)reading=read().finally(()=>{reading=null;});
    return reading;
  }
  async function read() {
    const mine=++sequence;
    const results=await Promise.allSettled([store.promptProposals(true),ctx.teamData()]);
    if(mine!==sequence)return;
    issue.textContent=results.some(r=>r.status==="rejected") ? "Не удалось обновить решения. Обновите Входящие." : "";
    if(results[0].status==="fulfilled"){
      const pending=results[0].value.items.filter(p=>p.status==="pending");
      proposals.hidden=!pending.length && !target?.proposal;
      if(pending.length || target?.proposal){
        if(!view){
          try{
            const mod=await arrive(import("./prompt-proposals.js"),"prompt-proposals");
            if(mine!==sequence)return;
            const detail=h("details",{},h("summary",{},"Предложения правил"));
            const body=h("div");detail.append(body);proposals.append(detail);
            view=mod.proposalsView(body,{params:target || {},embedded:true});
            if(target?.proposal)detail.open=true;
          }catch(err){issue.textContent="Не удалось открыть предложения. "+err.message;}
        }else await view.refresh();
      }else if(view)await view.refresh();
    }
    if(results[1].status==="fulfilled"){
      const pending=results[1].value.runs.filter(r=>r.state==="review");
      const ids=new Set(pending.map(r=>r.id));
      for(const [id,node] of rows)if(!ids.has(id)){node.remove();rows.delete(id);}
      for(const run of pending){
        const title=run.plan==="architect-review" ? "Решение через Telegram · "+run.title :
          "Подтвердить передачу · "+run.title+" · этап "+(run.index+1);
        if(rows.has(run.id)){
          const link=rows.get(run.id).firstElementChild;
          if(link.textContent!==title)link.textContent=title;
          continue;
        }
        const node=h("p",{},h("a",{href:"#studio-run:"+encodeURIComponent(run.id)},title));
        rows.set(run.id,node);transfers.append(node);
      }
    }
    root.hidden=!issue.textContent && !transfers.childElementCount && (!view || proposals.hidden);
  }
  void refresh();
  const timer=setInterval(()=>{
    if(!root.isConnected){clearInterval(timer);return;}
    if(!document.hidden && !root.parentElement?.closest("[hidden]"))void refresh();
  },15000);
  return {root,refresh,aim,destroy:()=>{sequence++;clearInterval(timer);}};
}
