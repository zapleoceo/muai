/** «Новая задача» в общей очереди Офиса (`POST api/studio/tasks`); после создания — наша карточка задачи. */
import {h,box,sub,dialogSheet,api,form,label,input,select,toast} from "../kit.js";

/** Коды проектов, под которыми задачи уже заводятся; остальные добавляет каталог Офиса. */
const KNOWN=["Office","Vera","AIbroker","SIM","SnifferBot","Veranda"];
const PROJECT_CODE="[A-Za-z0-9_.\\-]{1,64}";
/** Эти задачи ведутся только в Jira: сервер их не примет, поэтому и не предлагаем. */
const JIRA_ONLY=["itstep","it step","it-step","sinos","sintos","sintegrum","sinhrm"];

/** Подписи из каталога Офиса и его проекты. Без каталога остаётся список выше. */
async function fillProjects(field){
  let catalog;
  try{catalog=(await api("office-projects")).projects;}catch{field.parentElement?.append(sub("Список проектов не загрузился, показаны основные."));return;}
  const key=value=>String(value).toLowerCase();
  for(const item of catalog||[]){
    const names=[item.key,...item.aliases||[]].map(key);
    if(names.some(name=>JIRA_ONLY.includes(name)))continue;
    const same=[...field.options].find(option=>names.includes(key(option.value)));
    if(same)same.text=item.label;
    else if(new RegExp("^"+PROJECT_CODE+"$").test(item.key))field.append(h("option",{value:item.key},item.label));
  }
}

export function newTask(ctx,draft={}){
  const titleField=input("Что нужно сделать?",{required:true,maxLength:300,value:draft.title||""});
  const goal=h("textarea",{placeholder:"Как понять, что задача выполнена?",required:true,maxLength:1800,rows:5,value:(draft.text||"").slice(0,1800)});
  const codes=draft.project&&!KNOWN.includes(draft.project)?[...KNOWN,draft.project]:KNOWN;
  const project=select(codes.map(code=>[code,code]),draft.project||"Office");
  project.dataset.custom=PROJECT_CODE;
  project.setAttribute("aria-label","Проект");
  const priority=select([[0,"Срочно"],[1,"Высокий"],[2,"Обычный"],[3,"Низкий"]],2);
  priority.setAttribute("aria-label","Приоритет");
  const client_id=crypto.randomUUID().replaceAll("-","");
  dialogSheet("Новая задача",form("Добавить в очередь",async close=>{
    const result=await api("studio/tasks",{title:titleField.value.trim(),goal:goal.value.trim(),project:project.value,priority:Number(priority.value),client_id});
    if(!close({returnToPrevious:true}))return;
    if(result.preparing){
      toast("Задание готовится. Следить за подготовкой можно во «Входящих».");
      ctx.reload();return;
    }
    ctx.reload();ctx.task(result.room,result.task_id);
  },label("Название",titleField),box("cols",label("Проект",project),label("Приоритет",priority)),
    label("Что считать готовым",goal),draft.text?.length>1800&&sub("Вставлены первые 1 800 знаков ответа. Проверьте текст перед отправкой."),
    sub("Перед началом работы менеджер проекта уточнит задание. Ход подготовки виден во «Входящих».")));
  titleField.focus();
  fillProjects(project);
}
