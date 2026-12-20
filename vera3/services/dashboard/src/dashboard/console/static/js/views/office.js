/** «Новая задача» в общей очереди Офиса (`POST api/studio/tasks`); после создания — наша карточка задачи. */
import {h,box,sub,modal,api,form,label,input,select,toast} from "../kit.js";

export function newTask(ctx,draft={}){
  const titleField=input("Что нужно сделать?",{required:true,maxLength:300,value:draft.title||""});
  const goal=h("textarea",{placeholder:"Как понять, что задача выполнена?",required:true,maxLength:1800,rows:5,value:(draft.text||"").slice(0,1800)});
  const project=input("Код проекта",{required:true,maxLength:64,value:draft.project||"Office",
    pattern:"[A-Za-z0-9_.\\-]{1,64}",title:"Латинские буквы, цифры, точка, дефис и подчёркивание"});
  const choices=h("datalist",{id:"task-projects"},
    ...["Office","Vera","AIbroker","SIM","SnifferBot","Veranda"].map(value=>h("option",{value})));
  project.setAttribute("list",choices.id);
  const priority=select([[3,"Низкий"],[2,"Обычный"],[1,"Высокий"],[0,"Срочно"]],2);
  const client_id=crypto.randomUUID().replaceAll("-","");
  modal("Новая задача",form("Добавить в очередь",async close=>{
    const result=await api("studio/tasks",{title:titleField.value.trim(),goal:goal.value.trim(),project:project.value.trim(),priority:Number(priority.value),client_id});
    if(!close())return;
    if(result.preparing){
      toast("PM готовит ТЗ. Следить за подготовкой можно во Входящих.");
      ctx.reload();return;
    }
    ctx.open("office","tasks");ctx.reload();ctx.task(result.room,result.task_id);
  },label("Название",titleField),box("cols",label("Проект",project,choices),label("Приоритет",priority)),
    label("Ожидаемый результат",goal),draft.text?.length>1800&&sub("Вставлены первые 1 800 знаков ответа. Проверьте текст перед отправкой."),sub("Перед выдачей разработчику PM подготовит ТЗ. Ход подготовки виден во Входящих.")));
  titleField.focus();
}
