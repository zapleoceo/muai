/** История Studio с прямой ссылкой на запуск и штатным решением о передаче. */
import { api, errorPanel } from "../kit.js";
import { flowView, showRun } from "./flows.js";

export function studioRuns(root,ctx){
  const studio=ctx.studio;
  let sequence=0;
  async function refresh(){
    const mine=++sequence;
    try{
      const data=await studio.teamData();
      if(mine===sequence)root.replaceChildren(flowView(studio,"log",data));
    }catch(err){if(mine===sequence)root.replaceChildren(errorPanel(err,refresh));}
  }
  async function aim(params){
    if(!params?.run)return;
    try{
      await studio.teamData();
      const row=await api("studio/runs/"+encodeURIComponent(params.run));
      if(root.isConnected && !root.hidden)showRun(studio,row);
    }catch(err){root.replaceChildren(errorPanel(err,()=>aim(params)));}
  }
  void refresh().then(()=>aim(ctx.params));
  return {refresh,aim};
}
