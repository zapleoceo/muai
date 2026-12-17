/** Брокер → Назначения: модели профилей Vera Studio и сводка моделей, о которых сообщили сессии Офиса. */
import {h,sub,box,span,icon,button,modal,form,api,empty,select,toast} from "./ui.js";
import {overviewData} from "../js/store.js";
import {ARCHIVE_DAYS,archived,details,utc} from "./agent-data.js";
import {editAgent} from "./agents.js";

function assign(ctx,a,eligible){
  const model=select([["","Выберите модель"],...eligible.map(m=>[m.id,m.id])],eligible.some(m=>m.id===a.model)?a.model:"");
  model.required=true;
  modal("Назначение модели · "+a.name,form("Сохранить версию",async close=>{
    if(model.value===a.model)throw Error("Выберите другую модель");
    await api("studio/agents/"+a.agent_def_id,{name:a.name,zone:a.zone,persona:a.persona,model:model.value,active:a.active,expected_version:a.version});
    if(!close())return;ctx.reload();toast("Модель изменена. Проверьте процессы агента.");
  },sub("Сейчас · "+a.model),h("label",{class:"field"},"Новая модель",model),
    box("note","Сохранится новая версия сотрудника. Процессы с его участием нужно будет проверить и пересохранить.")));
}

// Сессии Офиса выбирают модель в своём клиенте. Здесь только их самоотчёт, без права изменить.
async function officeModels(){
  const office=await overviewData().catch(()=>null);
  if(!office)return null;
  const now=utc(office.generated_at), counts=new Map();
  for(const r of office.registrations||[]){
    if(archived(r.label,r.last_seen_at,now))continue;
    const model=details(r).model||"Модель не сообщена";
    counts.set(model,(counts.get(model)||0)+1);
  }
  return [...counts].sort((a,b)=>b[1]-a[1]);
}

function officeTile(ctx,rows){
  if(!rows?.length)return null;
  return box("tile stack",h("h3",{},"Сессии Офиса · за "+ARCHIVE_DAYS+" дней"),
    sub("Модель выбирается в клиенте сессии (Claude Code, Codex и другие), пульт её только показывает."),
    ...rows.map(([model,n])=>box("row between wrap",span(model),h("b",{},String(n)))),
    button("Открыть команду",()=>ctx.open("team","department"),"text","team"));
}

export async function assignments(ctx){
  const [data,models,office]=await Promise.all([ctx.teamData(),ctx.load("studio/models"),officeModels()]);
  const eligible=models.filter(m=>m.eligible);
  const agents=data.agents;
  return box("pad",h("h1",{},"Модели сотрудников"),
    sub("Профили Vera Studio · "+eligible.length+" доступных моделей по подписке"),
    box("",...agents.map(a=>{
      const ok=eligible.some(m=>m.id===a.model);
      return h("button",{class:"record",onclick:()=>a.zone&&a.persona?assign(ctx,a,eligible):ctx.open("people")},
        box("copy",h("b",{},a.name),sub(a.model)),span(!a.active?"Черновик":ok?"Доступна":"Недоступна","tag "+(!a.active?"":ok?"ok":"warn")),icon("edit",16));
    }),!agents.length&&box("stack",
      empty("Профилей Vera Studio пока нет. Здесь назначаются модели агентам, которых пульт сам запускает через Брокер."),
      button("Создать профиль",()=>{ctx.open("team","people");editAgent(ctx);},"plain","plus"))),
    officeTile(ctx,office),
    button("Открыть каталог",()=>ctx.open("models"),"text","zones"));
}
