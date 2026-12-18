/** Брокер: расходы Веры, каталог моделей, назначения сотрудников, запуски и пул ключей. */
import {h,sub,box,span,icon,button,modal,hide,form,api,number,usd,stamp,empty,errorPanel,svg,input,select,toast,tabs} from "./ui.js";
import {usageView} from "./broker-usage.js";
import {editAgent} from "./agents.js";

export function chart(values,color="var(--accent)"){
  const max=Math.max(...values)||1;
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
const billing = {api:"API", local:"Локальная", subscription:"Подписка"};
function price(m) {
  const p = m.price || {};
  if (m.billing_type === "subscription") return "Входит в подписку";
  if (m.billing_type === "local") return "Локальный запуск";
  if (p.usd_per_minute != null) return number(p.usd_per_minute)+" $ за минуту";
  if (p.input_usd_per_mtok == null && p.output_usd_per_mtok == null) return "Цена не указана";
  return number(p.input_usd_per_mtok)+" / "+number(p.output_usd_per_mtok)+" $ за 1 млн · вход / выход";
}

function showModel(ctx,m) {
  async function copy() {
    try { await navigator.clipboard.writeText(m.id); toast("ID скопирован"); }
    catch { toast("Выделите ID и скопируйте вручную"); }
  }
  const line = (name,value) => box("row between wrap",sub(name),h("b",{},value));
  modal(m.name||m.id, box("stack br",box("tile stack",h("code",{},m.id),button("Копировать ID",copy,"plain","links")),
    line("Провайдер", m.owned_by), line("Стоимость",price(m)),
    m.available != null && line("Подписка",m.available ? "Доступна" : "Недоступна"),
    m.intelligence_index != null && line("Intelligence Index",number(m.intelligence_index)),
    m.supports_tools != null && line("Инструменты",m.supports_tools ? "Да" : "Нет"),
    m.modalities?.length > 0 && line("Вход",m.modalities.join(", ")),
    m.output_modalities?.length > 0 && line("Выход",m.output_modalities.join(", ")),
    box("row wrap",...(m.capabilities||[]).map(c=>span(c,"tag"))),
    m.also_served_by?.length > 0 && box("tile stack",sub("Другие маршруты"),...m.also_served_by.map(id=>h("code",{},id))),
    m.eligible ? button("Создать агента",()=>{hide();ctx.open("team","people");editAgent(ctx,{model:m.id});},"primary","plus") :
      sub("Для ручного запуска нужна доступная подписочная модель чата.")));
}

function menu(name,entries,value="") {
  const control = select(entries,value);
  control.setAttribute("aria-label",name);
  return control;
}

let selectedOperation = "";
function modelList(ctx,models) {
  const q = input("Название или ID",{type:"search","aria-label":"Поиск моделей"});
  const options = (label,values) => [["",label], ...[...new Set(values.filter(Boolean))].sort().map(v=>[v,v])];
  const provider = menu("Провайдер",options("Все провайдеры",models.map(m=>m.owned_by)));
  const capability = menu("Возможность",options("Все возможности",[selectedOperation,...models.flatMap(m=>m.capabilities||[])]),selectedOperation);
  const filter = menu("Тип модели",[["","Все модели"],["yes","Для агентов"],["subscription","Подписка"],["api","API"],["local","Локальные"]]);
  const list = box(""), count = sub(""), switcher = box("");
  let view = "models";
  const controls = [q,provider,capability,filter];
  function refresh() {
    const matches = models.filter(m=>
      (!provider.value || m.owned_by===provider.value) &&
      (!capability.value || m.capabilities?.includes(capability.value)) &&
      (!filter.value || (filter.value==="yes" ? m.eligible : m.billing_type===filter.value)) &&
      [m.id,m.name,m.owned_by].join(" ").toLowerCase().includes(q.value.trim().toLowerCase()))
      .sort((a,b)=>Number(b.eligible)-Number(a.eligible));
    switcher.replaceChildren(tabs([["models","Модели"],["providers","Провайдеры"]],view,v=>{view=v;refresh();}));
    const groups = new Map();
    for (const m of matches) {
      if (!groups.has(m.owned_by)) groups.set(m.owned_by,[]);
      groups.get(m.owned_by).push(m);
    }
    count.textContent = "Модели · "+matches.length+" из "+models.length+"   /   Провайдеры · "+groups.size;
    if (view === "providers" && matches.length) {
      list.replaceChildren(...Array.from(groups,([name,rows])=>{
        const caps = new Set(rows.flatMap(m=>m.capabilities||[]));
        const types = [...new Set(rows.map(m=>billing[m.billing_type]).filter(Boolean))];
        const ready = rows.filter(m=>m.eligible).length;
        return h("button",{class:"record",onclick:()=>{provider.value=name;view="models";refresh();}},
          box("copy",h("b",{},name),sub(types.join(" · ")+" · возможностей "+caps.size),
            ready>0 && sub("Для агентов · "+ready)),span("Модели · "+rows.length,"tag"),icon("next",14));
      }));
      return;
    }
    list.replaceChildren(...matches.map(m=>h("button",{class:"record",onclick:()=>showModel(ctx,m)},
      box("copy",h("b",{},m.name||m.id),sub(m.owned_by+" · "+price(m))),
      span(m.eligible ? "Для агентов" : m.available===false ? "Недоступна" : billing[m.billing_type]||"—","tag "+(m.eligible?"ok":"")),
      icon("next",14))));
    if (!matches.length) list.append(empty("Нет моделей по этим условиям"));
  }
  controls.forEach(c=>c.oninput=()=>{selectedOperation=capability.value;refresh();});
  refresh();
  return box("stack",box("row between wrap",switcher,
    button("Ключи и лимиты",()=>ctx.open("broker","pool"),"text","settings")),
    box("br-tools",...controls),box("row between wrap",count,
    button("Сбросить",()=>{controls.forEach(c=>c.value="");selectedOperation="";refresh();},"text","refresh")),
    sub("Каталог показывает возможности моделей. Доступность проверяется только для подписок."),list);
}

function jobInfo(j,row) {
  const facts = [
    ["Провайдер", j.provider],["Модель ответа", j.model],["Режим",billing[j.billing_type]],
    ["Время ответа, мс",number(j.latency_ms)],["Стоимость",usd(j.cost_usd)],
    ["Вход / выход",j.tokens_in!=null || j.tokens_out!=null ? number(j.tokens_in)+" / "+number(j.tokens_out) : null],
    ["Кэш · чтение / запись",j.cache_read_tokens!=null || j.cache_write_tokens!=null ?
      number(j.cache_read_tokens)+" / "+number(j.cache_write_tokens) : null],
    ["Рассуждение, токены",number(j.reasoning_tokens)],
    ["Операция",row?.capability],["Поставлен",row && stamp(row.created_at)],
    ["Ожидание",elapsed(row?.created_at,row?.started_at)],["Выполнение",elapsed(row?.started_at,row?.completed_at)],
    ["Повторы",number(row?.retry_count)]
  ].filter(([,v])=>v!=null && v!=="—");
  return box("stack br",facts.length > 0 && box("tile stack",
    ...facts.map(([k,v])=>box("row between wrap",sub(k),h("b",{},v)))));
}

function elapsed(start,end) {
  if (!start || !end) return null;
  const ms = Date.parse(end) - Date.parse(start);
  return ms>=0 ? number(Math.round(ms/100)/10)+" с" : null;
}
const statuses={done:"Готово",pending:"В очереди",running:"В работе",cancelled:"Отменён",error:"Ошибка"};
const jobStatus=j=>j.cancel_requested&&["pending","running"].includes(j.status)?"Отмена запрошена":statuses[j.status]||j.status;
export async function jobCard(ctx,id,attempt,row){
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
        jobInfo(j,row),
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

let status = "", cursors = [""], term = "";
async function jobList(ctx) {
  const params = new URLSearchParams();
  if (status) params.set("status",status);
  if (cursors.at(-1)) params.set("cursor",cursors.at(-1));
  const path = "studio/jobs"+(params.size ? "?"+params : "");
  const data = params.size ? await api(path) : await ctx.load(path);
  if (!status && !term.trim() && cursors.length === 1 && !data.next_cursor && !data.more && !data.jobs.length) {
    return box("stack", box("tile stack",
      h("h2",{},"В Vera Studio ещё нет запусков"),
      sub("Здесь появятся задания, которые профили Vera Studio отправят в AIbroker. Запросы всех проектов — в «Управлении», вкладка «Запросы»."),
      sub("Сводка по проектам доступна в разделе «Расходы» после входа в AIbroker."),
      box("row wrap",button("Открыть расходы",()=>ctx.open("broker","usage"),"plain","broker"),
        button("Запросы всех проектов",()=>ctx.open("broker","broker-admin",{key:"runs"}),"plain","jobs"),
        button("Обновить",()=>ctx.reload(),"text","refresh"))));
  }
  const q = input("№, агент или модель",{type:"search","aria-label":"Поиск запусков на странице",value:term});
  const filter = menu("Статус запуска",[["","Все статусы"], ...Object.entries(statuses)],status);
  function change(value) {
    status = value;
    cursors = [""];
    term = "";
    ctx.refresh("broker");
  }
  filter.onchange = () => change(filter.value);
  const list = box(""), total = sub(""), summary = box("br-stats");
  function render() {
    term = q.value;
    const jobs = data.jobs.filter(j=>[j.job_id,j.agent,j.requested_model,j.model,j.capability].join(" ")
      .toLowerCase().includes(term.trim().toLowerCase()));
    const finished = jobs.filter(j=>["done","error"].includes(j.status));
    const success = finished.filter(j=>j.status==="done").length;
    total.textContent = "На странице · "+jobs.length+(finished.length ? "   /   Успех · "+Math.round(100*success/finished.length)+"%" : "");
    summary.replaceChildren(...["pending","running","done","error"].map(key=>h("button",{
      "aria-pressed":String(status===key), onclick:()=>change(status===key ? "" : key)},
      sub(statuses[key]), h("strong",{},number(jobs.filter(j=>j.status===key).length)))));
    list.replaceChildren(...jobs.map(j=>h("button",{class:"record",onclick:()=>jobCard(ctx,j.job_id,null,j)},
      box("copy",h("b",{},"№"+j.job_id+" · "+(j.agent||"Агент")),sub(j.model||j.requested_model||j.capability||"—"),
        sub([stamp(j.created_at),elapsed(j.started_at,j.completed_at),j.retry_count ? "повторы · "+j.retry_count : null].filter(Boolean).join(" · "))),
      span(jobStatus(j),"tag "+(j.status==="done"?"ok":j.status==="error"?"warn":"")),icon("next",15))));
    if (!jobs.length) list.append(empty("Нет запусков по этим условиям"));
  }
  q.oninput = render;
  render();
  return box("stack",box("row between wrap",sub("Только Vera Studio"),
    button("Запросы всех проектов",()=>ctx.open("broker","broker-admin",{key:"runs"}),"text","jobs")),
    box("cols",q,filter), box("row between wrap",total,button("Сбросить",()=>change(""),"text","refresh")),summary,list,
    box("row between wrap",cursors.length>1 && button("Назад",()=>{cursors.pop();ctx.refresh("broker");},"plain"),
      sub("Страница "+cursors.length),data.next_cursor && button("Дальше",()=>{cursors.push(data.next_cursor);ctx.refresh("broker");},"plain","next")));
}

function poolCard(ctx,pool) {
  const items = [["alive","Доступны"],["cooldown","На паузе"],["dead","Отключены"]];
  const limits = () => ctx.open("broker","broker-admin",{key:"projects"});
  return box("dual",box("stack",box("tile stack",h("h3",{},"Пул ключей · "+number(pool.total)),
    ...items.map(([k,title])=>box("br-limit "+k,box("row between",span(title),h("b",{},number(pool[k]))),
      h("progress",{value:pool[k],max:pool.total||1,"aria-label":title}))),
    h("a",{href:"https://aib.zapleo.com/v1/health",class:"text",target:"_blank",rel:"noopener noreferrer"},
      "Статус AIbroker",icon("external",15))),button("Настроить нагрузку Веры",()=>ctx.open("vera","processing"),"plain","settings")),
    box("tile stack",h("h3",{},"Проекты и лимиты"),
      sub("Дневной и месячный бюджет, число запросов и ограничение на проект."),
      button("Управление в пульте",limits,"plain","settings")),
    box("tile stack",h("h3",{},"Ключи провайдеров"),
      sub("Добавить, заменить, выключить или проверить ключ провайдера. Секрет после сохранения не показывается."),
      button("Ключи провайдеров",()=>ctx.open("broker","broker-admin",{key:"keys"}),"plain","settings")));
}

export async function brokerView(ctx,current) {
  if (current==="assignment") return assignments(ctx);
  if (current==="usage") return usageView(ctx,chart,operation=>{
    selectedOperation = operation;
    ctx.open("broker","models");
  });
  const titles = {models:"Каталог моделей",jobs:"Запуски агентов",pool:"Ключи и лимиты"};
  const root = box("pad br", h("h1",{},titles[current]));
  if (current==="jobs") root.append(await jobList(ctx));
  if (current==="models") root.append(modelList(ctx,await ctx.load("studio/models")));
  if (current==="pool") {
    try { root.append(poolCard(ctx,await ctx.load("studio/pool"))); }
    catch(err) { root.append(errorPanel(err,()=>ctx.reload()),button("Управление в пульте",()=>ctx.open("broker","broker-admin",{key:"projects"}),"plain","settings")); }
  }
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
  if (!agents.length) {
    return box("pad",h("h1",{},"Назначения моделей"),
      box("tile stack",h("h2",{},"Нет профилей Vera Studio"),
        sub("Модель назначается профилю Vera Studio. Действующие исполнители Офиса видны в разделе «Участники» и не получают профиль автоматически."),
        box("row wrap",button("Создать профиль",()=>editAgent(ctx),"primary","plus"),
          button("Участники",()=>ctx.open("team","people"),"plain","team"))));
  }
  return box("pad",h("h1",{},"Модели сотрудников"),
    sub("Назначения Веры · "+eligible.length+" доступных моделей по подписке"),
    box("",...agents.map(a=>{
      const ok=eligible.some(m=>m.id===a.model);
      return h("button",{class:"record",onclick:()=>a.zone&&a.persona?assign(a):ctx.open("team","people")},
        box("copy",h("b",{},a.name),sub(a.model)),span(!a.active?"Черновик":ok?"Доступна":"Недоступна","tag "+(!a.active?"":ok?"ok":"warn")),icon("edit",16));
    })),
    button("Открыть каталог",()=>ctx.open("broker","models"),"text","zones"));
}
