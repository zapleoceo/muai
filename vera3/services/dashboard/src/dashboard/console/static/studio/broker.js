/** Брокер: расходы Веры, каталог моделей, назначения сотрудников, запуски и пул ключей. */
import {h,sub,box,span,icon,button,modal,hide,form,api,number,usd,stamp,empty,errorPanel,svg,input,select,toast} from "./ui.js";
import {editAgent} from "./agents.js";

export function chart(values,color="var(--accent)"){
  const max=Math.max(1,...values);
  const coords=values.map((v,i)=>[i*300/Math.max(values.length-1,1),76-70*v/max]);
  let d="M"+coords[0];
  for(let i=1;i<coords.length;i++){
    const [x,y]=coords[i-1], [u,v]=coords[i];
    d+="C"+[(x+u)/2,y,(x+u)/2,v,u,v].join(" ");
  }
  const id="gradient"+Math.random().toString(36).slice(2);
  return svg("svg",{class:"chart",viewBox:"0 0 300 80",preserveAspectRatio:"none","aria-hidden":"true"},
    svg("defs",{},svg("linearGradient",{id,x1:0,y1:0,x2:0,y2:1},svg("stop",{offset:"0%","stop-color":color,"stop-opacity":.32}),
      svg("stop",{offset:"100%","stop-color":color,"stop-opacity":.015}))),
    svg("path",{d:"M0 18H300M0 47H300M0 76H300",stroke:"var(--line)","stroke-dasharray":"3 4"}),
    svg("path",{d:d+"L300 80H0Z",fill:"url(#"+id+")"}),
    svg("path",{d,stroke:color,"stroke-width":2.5,fill:"none","vector-effect":"non-scaling-stroke"}));
}
function usageCard(data){
  const map=new Map(data.by_day.map(d=>[d.day,d.calls])),start=Date.parse(data.from),end=Date.parse(data.to);
  const days=[];
  const complete=map.size===data.by_day.length&&data.by_day.every(row=>Number.isFinite(row.calls))
    &&data.by_day.reduce((sum,row)=>sum+row.calls,0)===data.total.calls;
  for(let t=start;complete&&t<=Date.now()&&t<end&&days.length<32;t+=86400000){
    days.push([new Date(t).toISOString().slice(0,10),map.get(new Date(t).toISOString().slice(0,10))??0]);
  }
  const {limits:l,total}=data;
  const info=(k,v)=>box("row between",sub(k),h("b",{},v));
  return box("usage",box("row between",sub("Запросы за месяц"),span("Вера","tag ok")),
    box("big",number(total.calls)),days.length>1&&chart(days.map(x=>x[1]),"#7661ed"),
    days.length>1&&box("row between",sub(days[0][0]),sub(days.at(-1)[0])),
    box("stats",info("Сегодня",usd(l.today_usd)),info("За месяц",usd(l.month_usd)),info("Лимит в месяц",l.monthly_cap_usd===null?"Не задан":usd(l.monthly_cap_usd))),
    button("Разбивка расходов",()=>modal("Расходы Веры",box("stack",sub("С начала месяца по UTC, без стоимости подписок."),
      info("Дневной лимит",l.daily_cap_usd===null?"Не задан":usd(l.daily_cap_usd)),info("Входящие токены",number(total.tokens_in)),info("Исходящие токены",number(total.tokens_out)),
      h("h3",{},"По операциям"),!data.by_capability.length&&sub("Нет разбивки по операциям"),...data.by_capability.map(d=>info(d.capability,number(d.calls)+" · "+usd(d.cost_usd))),
      h("h3",{},"Запросы по дням"),!days.length&&sub("Нет полной разбивки по дням"),...[...days].reverse().map(([d,n])=>info(d,number(n))))),"text","next"));
}
function modelList(ctx,models){
  const q=input("Модель или провайдер",{type:"search","aria-label":"Поиск моделей"});
  const list=box(""),filter=select([["","Все модели · "+models.length],["yes","Для агентов · "+models.filter(m=>m.eligible).length],["api","API"],["local","Локальные"]],"");
  function refresh(){
    const matches=models.filter(m=>!filter.value||(filter.value==="yes"?m.eligible:m.billing_type===filter.value)).filter(m=>(m.id+" "+m.name+" "+m.owned_by).toLowerCase().includes(q.value.toLowerCase())).sort((a,b)=>Number(b.eligible)-Number(a.eligible));
    list.replaceChildren(...matches.map(m=>h("button",{class:"record",onclick:()=>modal(m.name||m.id,box("stack",
      sub(m.id),box("note",(m.capabilities||[]).join(", ")),m.eligible?button("Создать агента",()=>{hide();ctx.open("team","people");editAgent(ctx,{model:m.id});},"primary","plus"):sub("Для ручного запуска нужна доступная подписочная модель.")))},
      box("copy",h("b",{},m.name||m.id),sub(m.owned_by)),span(m.eligible?"Подписка":m.billing_type==="subscription"?"Недоступна":m.billing_type==="local"?"Локальная":m.billing_type==="api"?"API":"Тип неизвестен","tag "+(m.eligible?"ok":"")),icon("next",14))));
    if(!matches.length)list.append(empty("Нет моделей"));
  }
  filter.onchange=q.oninput=refresh;refresh();return box("stack",box("cols",q,filter),list);
}
const statuses={done:"Готово",pending:"В очереди",running:"В работе",cancelled:"Отменён",error:"Ошибка"};
const jobStatus=j=>j.cancel_requested&&["pending","running"].includes(j.status)?"Отмена запрошена":statuses[j.status]||j.status;
export async function jobCard(ctx,id,attempt){
  const slot=modal("Запуск №"+id,empty("Получаем статус…"));
  slot.addEventListener("resume",()=>poll());
  const poll=async()=>{
    if(!slot.isConnected||!slot.closest("dialog[open]"))return;
    try{
      const j=await api("studio/jobs/"+id);
      if(!slot.isConnected)return;
      const pending=["pending","running"].includes(j.status);
      slot.replaceChildren(box("stack",box("row between",h("b",{},j.agent+" · v"+j.version),span(jobStatus(j),"tag")),
        sub("Запрошена модель "+(j.requested_model||"—")),sub("Подтверждённая модель · "+(j.model_served||"нет данных")),
        attempt&&box("tile stack",h("b",{},attempt.run?"Этап "+(attempt.index+1):"Разовое задание"),
          sub(stamp(attempt.at)+" · "+(attempt.priority==="batch"?"Общая очередь":"Сразу")),
          span("Источники · "+(ctx.titles(attempt.sources)||"Нет")),attempt.previous&&button("Входящий результат №"+attempt.previous,()=>ctx.job(attempt.previous),"text","links")),
        j.text&&box("note",j.text),j.status==="done"&&j.text&&button("Создать задачу в Офисе",()=>ctx.draft("Результат запуска №"+id,j.text),"plain","tasks"),pending&&!j.cancel_requested&&button("Отменить запуск",()=>{
          modal("Отменить запуск №"+id+"?",form("Запросить отмену",async close=>{
            await api("studio/jobs/"+id+"/cancel",{});if(!close())return;ctx.reload("broker");jobCard(ctx,id);
          },sub("Брокер подтвердит итоговый статус после обработки запроса.")));
        },"plain danger"),!pending&&button("Закрыть",hide,"plain")));
      clearTimeout(slot.timer);if(pending)slot.timer=setTimeout(poll,4000);
    }catch(err){slot.replaceChildren(errorPanel(err,poll));}
  };
  await poll();
}
function jobList(ctx,data){
  return box("",sub("Последние запуски из Vera OS"),...data.jobs.map(j=>h("button",{class:"record",onclick:()=>ctx.job(j.job_id)},
    box("copy",h("b",{},j.agent+" · "+j.job_id),sub(stamp(j.created_at))),span(jobStatus(j),"tag"),icon("next",15))),
    !data.jobs.length&&empty("Нет запусков агентов Vera OS."),data.more&&sub("Показано запусков · "+data.jobs.length));
}
function poolCard(ctx,pool){
  const items=[["alive","Доступны"],["cooldown","На паузе"],["dead","Отключены"]];
  const links=[["providers","Провайдеры и ключи"],["subscriptions","Подписки"],["projects","Лимиты проектов"]];
  return box("stack",h("h3",{},"Пул ключей · "+number(pool.total)),
    ...items.map(([key,title])=>box("row between",span(title),h("b",{},number(pool[key])))),
    button("Настроить нагрузку Веры",()=>{ctx.open("vera","processing");},"plain","settings"),
    h("details",{},h("summary",{},"В админке Брокера"),
      ...links.map(([url,title])=>h("a",{class:"item",rel:"noopener noreferrer",href:"https://aib.zapleo.com/dashboard/"+url},title,icon("external",13)))));
}
export async function brokerView(ctx,current){
  if(current==="assignment")return assignments(ctx);
  const data=await ctx.load("studio/"+current);
  const titles={usage:"Расходы Веры",models:"Каталог моделей",jobs:"Запуски агентов",pool:"Ключи и лимиты"};
  const root=box("pad",h("h1",{},titles[current]));
  if(current==="usage"){
    const metric=(name,val)=>box("tile",sub(name),h("h2",{},number(val)));
    const {total:t,limits:l}=data;
    const cap=(label,v,max)=>box("stack",box("row between",h("b",{},label),sub(usd(v)+" / "+(max===null?"без лимита":usd(max)))),max>0&&v!=null?h("progress",{max,value:v}):null);
    root.append(box("metrics",metric("Запросы",t.calls),metric("Входящие токены",t.tokens_in),metric("Исходящие",t.tokens_out)),
      box("dual",box("tile",usageCard(data)),box("tile stack",h("h3",{},"Операции за месяц"),
        !data.by_capability.length&&sub("Нет разбивки по операциям"),
        ...data.by_capability.map(d=>box("row between",box("copy",h("b",{},d.capability),sub(number(d.calls)+" запросов")),span(usd(d.cost_usd)))),
        sub("Расходы без стоимости подписок · UTC"))),box("tile dual",cap("Сегодня",l.today_usd,l.daily_cap_usd),cap("Этот месяц",l.month_usd,l.monthly_cap_usd)));
  }else root.append(current==="models"?modelList(ctx,data):current==="pool"?box("tile",poolCard(ctx,data)):jobList(ctx,data));
  return root;
}


async function assignments(ctx){
  const [data,models]=await Promise.all([ctx.teamData(),ctx.load("studio/models")]);
  const eligible=models.filter(m=>m.eligible);
  function assign(a){
    const model=select([["","Выберите модель"],...eligible.map(m=>[m.id,m.id])],eligible.some(m=>m.id===a.model)?a.model:"");
    model.required=true;
    modal("Назначение модели · "+a.name,form("Сохранить версию",async close=>{
      if(model.value===a.model)throw Error("Выберите другую модель");
      await api("studio/agents/"+a.agent_def_id,{name:a.name,zone:a.zone,persona:a.persona,model:model.value,active:a.active,expected_version:a.version});
      if(!close())return;ctx.reload();toast("Модель изменена. Проверьте процессы агента.");
    },sub("Сейчас · "+a.model),h("label",{class:"field"},"Новая модель",model),
      box("note","Сохранится новая версия сотрудника. Процессы с его участием нужно будет проверить и пересохранить.")));
  }
  const agents=data.agents;
  return box("pad",h("h1",{},"Модели сотрудников"),
    sub("Назначения Веры · "+eligible.length+" доступных моделей по подписке"),
    box("",...agents.map(a=>{
      const ok=eligible.some(m=>m.id===a.model);
      return h("button",{class:"record",onclick:()=>a.zone&&a.persona?assign(a):ctx.open("people")},
        box("copy",h("b",{},a.name),sub(a.model)),span(!a.active?"Черновик":ok?"Доступна":"Недоступна","tag "+(!a.active?"":ok?"ok":"warn")),icon("edit",16));
    }),!agents.length&&empty("Сначала создайте сотрудников в приложении «Агенты».")),
    button("Открыть каталог",()=>ctx.open("models"),"text","zones"));
}
