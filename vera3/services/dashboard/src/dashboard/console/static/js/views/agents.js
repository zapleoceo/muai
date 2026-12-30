import { acceptedHistory } from "./prompt-history.js";
import { fullPersona } from "./agent-fields.js";
/** Агенты: шаблоны, форма сотрудника (версии в штатной базе Веры) и разовое задание Брокеру. */
import {h,sub,box,span,button,dialogSheet,hide,form,label,input,select,toast,api} from "../kit.js";

const presets=[
  ["atlas","Атлас","Координация","Разбери входящие задачи. Расставь приоритеты, укажи зависимости и предложи следующий шаг по каждой задаче."],
  ["iris","Ирис","Аналитика","Сравни показатели за указанные периоды. Выдели отклонения, укажи источники и сформулируй выводы."],
  ["pixel","Пиксель","Разработка","Проведи ревью предложенных изменений. Покажи ошибки и приведи примеры проверок."],
  ["luna","Луна","Редактура","Отредактируй текст для указанной аудитории. Сохрани смысл, факты и тон автора."],
  ["prism","Призма","Расходы AI","Сопоставь присланные расходы Брокера с лимитами. Предложи способы снизить стоимость."],
];
export const templates=presets.map(([agent_def_id,name,zone,persona])=>({agent_def_id,name,zone,persona}));
const slug=s=>s.toLowerCase().replace(/[а-яё]/g,c=>("a b v g d e e zh z i y k l m n o p r s t u f h ts ch sh sch _ y _ e yu ya".split(" "))["абвгдеёжзийклмнопрстуфхцчшщъыьэюя".indexOf(c)]).replace(/[^a-z0-9]+/g,"-").replace(/^[^a-z]+|[-]+$/g,"").slice(0,56);
let editorVersion=0;
function closeOnRoute(editor){
  const dialog=editor.closest("dialog"), close=()=>dialog.close();
  window.addEventListener("hashchange",close,{once:true});
  dialog.addEventListener("close",()=>window.removeEventListener("hashchange",close),{once:true});
}
export function editAgent(ctx,a={}, {stayInList=false}={}){
  const editing=!!a.version, name=input("Например, Ирис",{value:a.name||"",required:true,maxLength:128});
  const owner=ctx.windows.get(ctx.focus()), section=owner?.section, route=location.hash, version=++editorVersion;
  const panel=owner?.panel, profileBody=panel?.querySelector(".body");
  const id=input("iris",{required:true,readOnly:editing,pattern:"[a-z][a-z0-9_\\-]{1,63}",value:a.agent_def_id||"",maxLength:64});
  let manual=editing;id.oninput=()=>manual=true;name.oninput=()=>{if(!manual)id.value=slug(name.value);};
  const persona=h("textarea",{rows:editing?9:5,required:true,value:fullPersona(a),
    placeholder:"Что нужно делать, как проверить результат и в каком виде его вернуть"});
  const model=select([["","Загрузка каталога…"]],"");
  const free=input("ID модели Брокера",{maxLength:64,value:a.model||"",hidden:true});
  // флажок меняет только владелец: ни сбой каталога, ни выбор модели его не снимают
  const active=h("input",{type:"checkbox",checked:!!a.active,disabled:true});
  const hint=sub("Проверяем доступность…");
  let catalog=[],loading=true,failed=false;
  const check=()=>{
    free.hidden=model.value!=="_";free.required=!free.hidden;
    if(failed){active.disabled=true;return;}
    const m=catalog.find(x=>x.id===model.value);
    active.disabled=!m?.eligible&&!active.checked;
    hint.textContent=m?.eligible?"Модель доступна по подписке. Источники и правила настраиваются в карточке."
      :active.checked?"Модель недоступна по подписке: активного агента с ней не сохранить. Выберите другую модель или снимите флажок."
      :"Можно сохранить черновик. Для активации нужна доступная подписочная модель.";
  };
  model.onchange=active.onchange=check;
  const save=async close=>{
    if(loading)throw Error("Дождитесь загрузки каталога");
    if(!name.value.trim()||!persona.value.trim())throw Error("Заполните все поля");
    const row=await api("studio/agents/"+id.value,{name:name.value.trim(),persona:persona.value.trim(),
      model:free.hidden?model.value:free.value.trim(),active:active.checked,expected_version:a.version||0});
    if(!close())return;ctx.filter="all";ctx.query="";toast("Сохранена версия "+row.version);
    const reload=ctx.reload({keepInput:stayInList}), viewVersion=owner?.version;
    await reload;
    const saved=ctx.agents?.find(x=>x.agent_def_id===id.value);
    const canOpenProfile=()=>version===editorVersion&&ctx.focus()==="team"&&ctx.windows.get("team")===owner
      &&owner?.section===section&&owner?.version===viewVersion&&location.hash===route
      &&panel?.querySelector(".body")===profileBody&&!document.querySelector("dialog.sheet[open]");
    if(saved&&!stayInList&&canOpenProfile()){
      ctx.profile(saved,editing?"card":"settings",()=>{
        if(!canOpenProfile())return false;
        if(profileBody?.isConnected)hide();
        return true;
      });
    }
  };
  const template=select([["","С нуля"],...templates.map((v,i)=>[i,v.name+" · "+v.zone])],"");
  template.onchange=()=>{
    const item=templates[template.value];if(!item)return;
    name.value=item.name;id.value=item.agent_def_id;manual=false;
    persona.value=fullPersona(item);
  };
  const editor=dialogSheet(editing?"Настройки агента":"Новый агент",form(editing?"Сохранить версию":"Создать агента",save,
    !editing&&label("Шаблон",template),box("cols",label("Имя",name),label("ID агента",id,"От 2 символов, латиница")),
    label("Промпт агента",persona),editing&&acceptedHistory(["persona:"+a.agent_def_id]),
    label("Модель Брокера",model),free,h("label",{class:"row check"},active,"Активировать агента"),hint,
    editing&&sub("Процессы этого агента со следующего этапа возьмут новую версию.")));
  closeOnRoute(editor);
  function fill(){
    const options=catalog.filter(m=>m.eligible&&m.offered!==false).map(m=>[m.id,m.id]);
    const kept=catalog.some(m=>m.id===a.model&&m.eligible);
    if(a.model&&!options.some(([v])=>v===a.model))options.unshift([a.model,
      a.model+(failed?"":kept?" · аккаунт сейчас не предлагает":" · черновик")]);
    options.push(["_","Ввести ID модели для черновика"]);
    const current=model.value||a.model;
    model.replaceChildren(...options.map(([value,t])=>h("option",{value},t)));
    model.value=options.some(([v])=>v===current)?current:options[0][0];loading=false;check();
  }
  function loadCatalog(){
    hint.textContent="Проверяем доступность…";
    ctx.load("studio/models").then(ms=>{catalog=ms;failed=false;fill();}).catch(err=>{
      failed=true;fill();
      // без каталога состояние агента сохраняется как есть: активность здесь не меняется
      hint.replaceChildren(span("Каталог моделей не загрузился: "+err.message+" Активность агента останется прежней. ","danger"),
        button("Повторить",loadCatalog,"text","refresh"));
    });
  }
  loadCatalog();
  name.focus();
}
export function run(ctx,a){
  const prompt=h("textarea",{rows:6,required:true,autofocus:true,placeholder:"Опишите задание и добавьте входные данные"});
  const priority=select([["interactive","Сразу"],["batch","В общей очереди"]],"interactive");
  const owner=ctx.windows.get(ctx.focus()), section=owner?.section, route=location.hash;
  let request_id=crypto.randomUUID();
  prompt.oninput=priority.onchange=()=>request_id=crypto.randomUUID();
  const editor=dialogSheet("Задание для "+a.name,form("Запустить",async close=>{
    const event=await api("department/manual",{agent:a.agent_def_id,prompt:prompt.value,version:a.version,priority:priority.value,request_id});
    const current=ctx.windows.get(ctx.focus())===owner&&owner?.section===section&&location.hash===route;
    if(!close()||!current)return;
    ctx.dispatchFilter="";ctx.dispatchSource="";ctx.dispatchOpen=event.id;ctx.open("team","dispatch");
  },label("Задание",prompt),label("Приоритет",priority),sub(a.model+" · версия "+a.version),
    box("note",ctx.inputSummary(a)+" Агент сможет вызвать назначенные инструменты. Ход работы и результат появятся в «Событиях».")));
  closeOnRoute(editor);
}
