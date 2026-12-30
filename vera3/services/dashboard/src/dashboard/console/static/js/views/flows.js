/** Агенты: процессы из этапов, расписание, согласования передач и журнал запусков. */
import {h,box,sub,span,button,tool,icon,dialogSheet,modal,form,api,label,input,select,stamp,empty,toast,face,errorPanel} from "../kit.js";
import {nextScheduleTime,scheduleFields,scheduleText,scheduleTime,TIMED_KINDS} from "../controls/schedule.js";
const states={queued:"В очереди",sending:"Отправка",running:"В работе",review:"На согласовании",cancelled:"Остановлен",failed:"Ошибка",done:"Готово"};
const person=(ctx,k)=>ctx.agents.find(a=>a.agent_def_id===k);
const name=(ctx,k)=>person(ctx,k)?.name||k;
const live=r=>["running","queued","sending"].includes(r.state);
const state=r=>span(states[r.state],"tag "+(r.state==="done"?"ok":r.state==="failed"||r.state==="review"?"warn":""));
const audiences=[["shared","Общие"],["dot","DOT"],["claude-duet","Дуэт"]];
const scheduleStates={...states,unmatched:"Без исполнителя",executing:"Выполняется"};
// общий планировщик сервера может быть выключен: тогда расписание хранится, но само не запускается
const planned=ctx=>ctx.team?.scheduler_enabled===true;
const PLANNER_OFF="Плановые запуски на этом сервере выключены: расписание сохранится, но само не запустится. Запуск вручную работает.";
const NO_SCHEDULE="Здесь появятся процессы и дежурства профилей Vera Studio с автозапуском: время следующего запуска и пауза.";
const stale=(ctx,p)=>p.steps.some(s=>{const a=person(ctx,s.agent);return !a?.active||a.version!==s.version||a.policy.rev!==s.policy;});
function route(ctx,p){
  return box("route",...p.steps.flatMap((s,i)=>[i>0&&span(p.steps[i-1].review?"✓ →":"→","edge"),
    button(box("row",face(s.agent),span(name(ctx,s.agent))),()=>ctx.profile(person(ctx,s.agent)),"path-node")]));
}
function closeOnRoute(editor){
  const dialog=editor.closest("dialog"), close=()=>dialog.close();
  window.addEventListener("hashchange",close,{once:true});
  dialog.addEventListener("close",()=>window.removeEventListener("hashchange",close),{once:true});
}
function changePlan(ctx,p,key,{parent,current}={}){
  const archive=key==="archive",title=archive?"Архивировать":"Отключить расписание";
  const confirm=parent?dialogSheet:modal;
  const editor=confirm(title+"?",form(title,async close=>{
    await api("studio/plans/"+p.id+"/"+key,{rev:p.rev});
    if(!close()||(parent&&(!parent.open||!current())))return;
    parent?.close();ctx.reload();toast(archive?"Процесс в архиве":"Автозапуск выключен");
  },box("note",p.title+". Следующие шаги уже запущенных цепочек этой версии будут остановлены. Журнал сохранится.")));
  if(parent){
    const dialog=editor.closest("dialog"), close=()=>dialog.close();
    parent.addEventListener("close",close,{once:true});
    dialog.addEventListener("close",()=>parent.removeEventListener("close",close),{once:true});
    closeOnRoute(editor);
  }
}
function launch(ctx,p){
  const request_id=crypto.randomUUID();
  modal("Запустить процесс?",form("Запустить сейчас",async close=>{
    const row=await api("studio/plans/"+p.id+"/run",{rev:p.rev,request_id});
    if(!close())return;ctx.reload();showRun(ctx,row);
  },h("h3",{},p.title),...p.steps.map((s,i)=>box("tile stack",h("b",{},(i+1)+". "+name(ctx,s.agent)),span(s.prompt),sub(ctx.inputSummary(person(ctx,s.agent))),
    i<p.steps.length-1&&span(s.review?"Дождаться вашего подтверждения":"Передать автоматически","tag"))),
    box("note","Каждый этап отправляет отдельный запрос Брокеру. Результат доступен в журнале.")));
}
export function flowLine(ctx,p){
  const invalid=stale(ctx,p);
  return box("tile stack",
    box("row between wrap",h("h3",{},p.title),span(invalid?"Проверьте настройки":!p.enabled?"Вручную":planned(ctx)?"По расписанию":"Планировщик выключен","tag "+(invalid?"warn":p.enabled&&planned(ctx)?"ok":""))),
    route(ctx,p),box("row between wrap",sub(p.enabled?scheduleText(p):p.trigger==="manual"?"Без расписания":"Автозапуск выключен · "+scheduleText(p)),
      box("row wrap",button("Изменить",()=>editFlow(ctx,p),"plain","edit"),!invalid&&button("Запустить",()=>launch(ctx,p),"primary","play"))));
}
const architectReview = {
  id: "architect-review",
  title: "Архитектурный обзор",
  trigger: "interval",
  interval_minutes: 360,
  prompt: "Проверь недавние изменения по модулям, метрики, CI и инциденты. Оцени SOLID/DRY, скорость, безопасность и логику. Читай только разрешённые матрицей личные проекты, кроме IT STEP. Сверь карточки, PR и паузы. Только для доказанного упрощения укажи факт, файл, эффект, критерий, минимальное ТЗ, оценку, тест и откат. Предложения ждут одобрения владельца в личном Telegram. Ничего не передавай PM самостоятельно. При отсутствии находок оставь результат в журнале. Не создавай дубли и пустые задачи. Не меняй код и не выкладывай.",
};
export function editFlow(ctx,p,first,preset){
  if(!ctx.agents.length){toast("Сначала добавьте агента");return;}
  const fresh=()=>({agent:"",prompt:preset?.prompt||"",review:true,read_only:!!preset});
  const steps=p?p.steps.map(({agent,prompt,review,models,read_only})=>({agent,prompt,review,models,read_only})):[{...fresh(),agent:first||""}];
  const title=input("Например, обзор за неделю",{value:p?.title||preset?.title||"",maxLength:80,required:true});
  const trigger=select([["manual","Вручную"],...TIMED_KINDS],p?.trigger||preset?.trigger||"manual");
  const timing=scheduleFields(p || preset);
  const enabled=h("input",{type:"checkbox",checked:!!p?.enabled&&!stale(ctx,p)});
  const priority=select([["batch","Общая очередь"],["interactive","Сразу"]],p?.priority||"batch");
  const id=p?.id||preset?.id||crypto.randomUUID(),stepsNode=box("stack");
  const scheduleNode=box("stack",timing.node,h("label",{class:"check"},enabled,"Включить автозапуск"),
    !planned(ctx)&&box("note",PLANNER_OFF));
  trigger.onchange=()=>{scheduleNode.hidden=trigger.value==="manual";timing.sync(trigger.value,!scheduleNode.hidden);};
  trigger.onchange();
  const add=button("Добавить этап",()=>{if(steps.length<8){steps.push(fresh());draw();}},"plain","plus");
  function draw(){
    add.disabled=id===architectReview.id||steps.length>=8||steps.length>=ctx.agents.length;
    stepsNode.replaceChildren(...steps.map((step,i)=>{
      const agent=select([["","Выберите сотрудника"],...ctx.agents.map(a=>[a.agent_def_id,a.name+" · "+a.policy.role+(a.active?"":" (черновик)")])],step.agent);
      agent.required=true;
      const prompt=h("textarea",{rows:2,required:true,value:step.prompt,maxLength:5000,placeholder:"Что сотрудник должен сделать и вернуть?"});
      const models=input("ID моделей через запятую",{value:(step.models||[]).join(", ")});
      models.oninput=()=>{step.models=[...new Set(models.value.split(",").map(id=>id.trim()).filter(Boolean))];};
      const readOnly=h("input",{type:"checkbox",checked:!!step.read_only});
      readOnly.disabled=id===architectReview.id;
      readOnly.onchange=()=>step.read_only=readOnly.checked;
      const gate=h("input",{type:"checkbox",checked:step.review});
      agent.onchange=()=>{step.agent=agent.value;draw();};prompt.oninput=()=>step.prompt=prompt.value;gate.onchange=()=>step.review=gate.checked;
      const allowed=i===0?null:person(ctx,steps[i-1].agent)?.policy.peers;
      const warning=allowed&&step.agent&&!allowed.includes(step.agent);
      function move(dir){steps.splice(i+dir,0,...steps.splice(i,1));draw();}
      return box("tile stack",box("row",h("b",{},"Этап "+(i+1)),span("","space"),i>0&&button("Выше",()=>move(-1),"text"),
        i<steps.length-1&&button("Ниже",()=>move(1),"text"),steps.length>1&&tool("Удалить этап","close",()=>{steps.splice(i,1);draw();})),
        agent,allowed&&sub("Могут принять · "+(allowed.map(k=>name(ctx,k)).join(", ")||"никто")),
        warning&&box("error","Передача не разрешена. Измените получателей у предыдущего сотрудника."),
        prompt,h("label",{class:"check"},readOnly,"Только чтение"),label("Модели",models,"Пусто — модель сотрудника. Несколько моделей чередуются по запускам."),i<steps.length-1&&h("label",{class:"check"},gate,"Согласовать передачу со мной"));
    }));
  }
  draw();
  const owner=ctx.windows.get(ctx.focus()), section=owner?.section, route=location.hash;
  const current=()=>ctx.windows.get(ctx.focus())===owner&&owner?.section===section&&location.hash===route;
  const archive=p&&button("В архив",()=>changePlan(ctx,p,"archive",{parent:editor.closest("dialog"),current}),"text danger");
  const editor=dialogSheet(p?"Настройка процесса":"Новый процесс",form("Сохранить процесс",async close=>{
    if(archive)archive.disabled=true;
    try {
      const timed=trigger.value!=="manual";
      const body={title:title.value.trim(),rev:p?.rev||0,steps,trigger:trigger.value,
        ...timing.values(trigger.value,timed),priority:priority.value,enabled:timed&&enabled.checked};
      await api("studio/plans/"+id,body);
      if(!close()||!current())return;
      ctx.reload();ctx.open("flows");toast("Процесс сохранён");
    } finally {
      if(archive)archive.disabled=false;
    }
  },label("Название",title),p&&stale(ctx,p)&&box("note","Проверьте состав и права. При сохранении будут использованы текущие версии сотрудников."),
    stepsNode,add,box("cols",label("Периодичность",trigger),label("Приоритет",priority)),scheduleNode,archive));
  closeOnRoute(editor);
  title.focus();
}
function runLine(ctx,r){
  return h("button",{class:"record",onclick:()=>showRun(ctx,r)},box("copy",h("b",{},r.title),
    sub(stamp(r.at)+" · "+(r.trigger==="schedule"?"По расписанию":"Вручную")+" · "+(r.index+1)+"/"+r.steps.length+" · "+name(ctx,r.steps[r.index].agent))),state(r),icon("next",15));
}
function showRun(ctx,row){
  const slot=modal(row.title);
  slot.addEventListener("resume",()=>refresh());
  const attached=()=>slot.isConnected&&slot.closest("dialog[open]");
  async function refresh(){
    if(!attached())return;
    try{
      const current=await api("studio/runs/"+row.id);
      if(attached())paint(current);
    }catch(err){slot.replaceChildren(errorPanel(err,refresh));}
  }
  function paint(r){
    const audit=r.plan===architectReview.id,review=r.state==="review",result=box("note","Получаем результат…"),err=box("error");
    async function decide(action){
      const controls=[...slot.querySelectorAll("button")];
      controls.forEach(b=>b.disabled=true);
      try{
        const current=await api("studio/runs/"+r.id,{index:r.index,action});
        ctx.reload();if(attached())paint(current);
      }catch(e){err.textContent=e.message;controls.forEach(b=>b.disabled=false);}
    }
    const yes=button("Подтвердить передачу",()=>decide("continue"),"primary","check");yes.disabled=true;
    const no=button("Остановить",()=>decide("stop"),"plain danger","pause");
    if(review||r.state==="done")(r.department?api("studio/runs/"+r.id).then(x=>({text:x.answer,status:x.state})):api("studio/jobs/"+r.jobs.at(-1))).then(j=>{
      result.textContent=j.text||"Результат пуст";if(!audit&&r.state==="done"&&j.text)result.after(button("Создать задачу в Офисе",()=>ctx.draft(r.title,j.text),"plain","tasks"));yes.disabled=!j.text||j.status!=="done";
    }).catch(e=>result.textContent=e.message);
    slot.replaceChildren(box("stack",box("row between",sub(stamp(r.at)+" · версия "+r.revision),state(r)),
      ...r.steps.map((s,i)=>box("row",face(s.agent),box("copy",h("b",{},(i+1)+". "+name(ctx,s.agent)),sub(s.prompt)),i===r.index&&state(r))),
      box("row wrap",...r.jobs.map(job=>button("№"+job,()=>ctx.job(job,ctx.team.attempts.find(x=>x.job_id===job)),"text"))),
      (review||r.state==="done")&&result,
      review&&audit&&box("note","Решение по каждой версии принимается в личном Telegram Веры."),
      review&&!audit&&box("note",name(ctx,r.steps[r.index].agent)+" → "+name(ctx,r.steps[r.index+1].agent)+" · будет передано до 24 000 символов."),
      box("row wrap",review&&!audit&&yes,["queued","running","review"].includes(r.state)&&no,tool("Обновить","refresh",refresh)),err,
      h("h3",{},"События"),...r.events.slice().reverse().map(e=>box("row wrap",sub(stamp(e.at)),h("b",{},name(ctx,r.steps[e.index].agent)),span(e.message)))));
    clearTimeout(slot.timer);if(live(r))slot.timer=setTimeout(refresh,4000);
  }
  paint(row);
}
export function attemptList(ctx,rows){
  return box("",...rows.map(x=>h("button",{class:"record",onclick:()=>x.job_id?ctx.job(x.job_id,x):modal("Попытка",box("note",x.error||"Нет подтверждения Брокера"))},
    face(x.agent),box("copy",h("b",{},name(ctx,x.agent)+" · "+(x.job_id?"№"+x.job_id:x.status==="error"?"Ошибка":"Отправка")),sub(stamp(x.at)+" · "+x.model),
      sub((x.run?"Этап "+(x.index+1):"Разовое задание")+" · источников "+x.sources.length+(x.previous?" · от №"+x.previous:""))),icon("next",14))),!rows.length&&empty("Запросов пока нет"));
}
export function flowView(ctx,k,data){
  const add=ctx.agents.length?button("Новый процесс",()=>editFlow(ctx),"primary","plus"):button("К агентам",()=>ctx.open("team","agents-live"),"plain","team");
  const reviewSetup=ctx.agents.length>0&&!data.plans.some(p=>p.id===architectReview.id)&&
    button("Настроить архитектурный обзор",()=>editFlow(ctx,null,null,architectReview),"plain");
  if(k==="flows")return box("pad",box("row wrap between",h("h1",{},"Процессы"),add,reviewSetup),data.plans.length>0&&box("row wrap",sub("→ Передать автоматически"),sub("✓ → Запросить согласование"),sub("Итог доступен в журнале")),
    ...data.plans.map(p=>flowLine(ctx,p)),!data.plans.length&&empty("Нет настроенных процессов."));
  if(k==="schedule"){
    const daily=data.schedules||[], rules=data.duty_rules||[];
    const dutyLine=d=>box("tile row between wrap",
      box("copy",h("b",{},d.title),sub(name(ctx,d.agent)+" · "+scheduleText(d)),
        sub(!d.enabled?"На паузе":!person(ctx,d.agent)?.active?"Агент выключен":planned(ctx)?"Следующий запуск · "+nextScheduleTime(d):"Планировщик выключен"),
        sub(d.last_run?"Последний запуск · "+scheduleTime(d.last_run.started_at)+" · "+(scheduleStates[d.last_run.state]||"Статус неизвестен"):"Запусков ещё не было")));
    const groups=audiences.map(([key,title])=>{
      const duties=daily.filter(d=>(d.audience||"shared")===key);
      const eventRules=rules.filter(d=>(d.audience||"shared")===key);
      return h("section",{class:"stack","aria-label":title},h("h2",{},title),...duties.map(dutyLine),
        ...eventRules.map(d=>box("tile row between wrap",box("copy",h("b",{},d.title),sub("Правило · "+name(ctx,d.agent))),
          span(d.enabled?"Включено":"На паузе","tag"))),
        !duties.length&&!eventRules.length&&sub("Нет настроенных расписаний и правил"));
    });
    const plans=data.plans;
    const last=new Map();
    for(const run of data.runs||[]){
      const first=run.events?.find(event=>event.state==="running");
      if(run.trigger==="schedule"&&first&&!last.has(run.plan))last.set(run.plan,{started_at:first.at,state:run.state});
    }
    return box("pad stack",box("row between wrap",h("h1",{},"Расписания и правила"),add,reviewSetup),
      sub("Следующие запуски показаны в поясах правил"),!planned(ctx)&&box("note",PLANNER_OFF),
      box("row wrap",button("Центр автоматизации",()=>ctx.open("team","automation"),"primary","settings"),
        button("Роли и дежурства",()=>ctx.open("duties"),"plain","links")),
      data.office_rules&&h("details",{class:"tile"},h("summary",{},"Общая памятка Офиса · версия "+data.office_rules.version),
        ...data.office_rules.text.split("\n").filter(Boolean).map(line=>h("p",{},line))),
      ...groups,plans.length>0&&h("section",{class:"stack","aria-label":"Процессы Studio"},h("h2",{},"Процессы Studio"),
        ...plans.slice().sort((a,b)=>(a.next||"z").localeCompare(b.next||"z")).map(p=>{
          const ran=last.get(p.id);
          return box("tile row wrap",icon("clock"),box("copy",h("b",{},p.title),sub(scheduleText(p)),
            sub(p.steps.map(step=>name(ctx,step.agent)).join(" → ")),
            sub(p.trigger==="manual"?"Ручной запуск":!p.enabled?"На паузе":planned(ctx)?"Следующий запуск · "+nextScheduleTime(p):"Планировщик выключен"),
            sub(ran?"Последний запуск · "+scheduleTime(ran.started_at)+" · "+(scheduleStates[ran.state]||"Статус неизвестен"):"Нет данных о запуске"),
            p.last_skip&&sub("Последний пропуск · "+scheduleTime(p.last_skip))),
          p.enabled&&button("Пауза",()=>changePlan(ctx,p,"pause"),"plain","pause"),
          button("Настроить",()=>editFlow(ctx,p),"plain","edit"));
        })),
      !daily.length&&!rules.length&&!plans.length&&empty(NO_SCHEDULE));
  }
  if(k==="approvals"){
    const rows=data.runs.filter(r=>r.state==="review");
    return box("pad",h("h1",{},"Согласования"),...rows.map(r=>runLine(ctx,r)),!rows.length&&empty("Здесь появятся передачи между этапами процессов Vera Studio, которые ждут вашего подтверждения. Сейчас таких нет."));
  }
  if(!data.runs.length&&!data.attempts.length)return box("pad",h("h1",{},"Журнал работы"),empty("Здесь появятся процессы и разовые задания профилей Vera Studio с номерами запусков Брокера. Запусков ещё не было."));
  const filter=select([["","Все сотрудники"],...ctx.agents.map(a=>[a.agent_def_id,a.name])],ctx.logFilter||"");
  const list=box("stack");
  filter.onchange=()=>{
    const id=ctx.logFilter=filter.value;
    const rows=data.runs.filter(r=>!id||r.steps.some(s=>s.agent===id));
    list.replaceChildren(h("h3",{},"Процессы"),box("",...rows.map(r=>runLine(ctx,r)),!rows.length&&empty("Нет запущенных процессов")),h("h3",{},"Запросы к Брокеру"),attemptList(ctx,data.attempts.filter(x=>!id||x.agent===id)));
  };
  filter.onchange();
  return box("pad",h("h1",{},"Журнал работы"),filter,list);
}
