/** Общие кирпичи окон Vera OS (из Vera Studio): значки, кнопки, карточка в окне, формы, запросы. */
import { exchange, foreignBuild, sessionError } from "./api.js";
import { fill, h } from "../js/dom.js";
import { usd } from "../js/format.js";
import { picture } from "../js/library.js";
import { installControls } from "../js/controls/index.js";
import { sheet } from "../js/controls/sheet.js";
export { fill, h };
const glyphs = {
  wallet:"M20 8V5H5a2 2 0 0 0 0 4h16v11H5a2 2 0 0 1-2-2V7m18 5h-5a2 2 0 0 0 0 4h5",
  team:"M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2M13 7a4 4 0 1 1-8 0 4 4 0 0 1 8 0M17 4a3.5 3.5 0 0 1 0 7m1 4q4 1 4 5",
  zones:"M12 3 1.8 8.5 12 14l10.2-5.5ZM2 13l10 5 10-5M2 17l10 5 10-5",
  overview:"M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z",
  tasks:"M8 4H5a2 2 0 0 0-2 2v14q0 2 2 2h14q2 0 2-2V6q0-2-2-2h-3 M8 2h8v5H8zM7 14l3 3 7-7",
  broker:"M2 12h5l3-9 4 18 3-9h5",
  vera:"M12 2Q11 11 2 12q9 1 10 10 1-9 10-10Q13 11 12 2ZM19 2v5m-2.5-2.5h5M5 18v4m-2-2h4",
  exec:"M4 4h16q2 0 2 2v10q0 2-2 2H4q-2 0-2-2V6q0-2 2-2M8 22h8m-4-4v4M6 8l3 3-3 3m6 0h5",
  jobs:"M4 5h16M4 12h9M4 19h8M17 10l6 5-6 5Z",
  lock:"M5 10h14v11H5zM8 10V7a4 4 0 0 1 8 0v3m-4 4v3",
  help:"M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0M9 9q1-4 5-2 3 3-1.5 5.5L12 14M12 17h.01",
  moon:"M20.5 14.5A9.5 9.5 0 0 1 9.5 3a9.5 9.5 0 1 0 11 11.5Z",
  plus:"M5 12h14M12 5v14",close:"M5 5l14 14M19 5 5 19",min:"M5 12h14",
  max:"M5 11V5h6m2 14h6v-6M5 5l14 14",next:"m9 5 7 7-7 7",down:"m6 9 6 6 6-6",
  external:"M10 5H4v15h15v-6m-9 0L21 3m-8 0h8v8",
  refresh:"M20 10a8.5 8.5 0 1 0-.5 6M20 4v6h-6",
  search:"M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0m-2 5 6 6",
  play:"M6 3l14 9-14 9Z",pause:"M8 4v16m8-16v16",
  edit:"m4 15 12-12 5 5-12 12-6 1ZM13 6l5 5",
  clock:"M22 12a10 10 0 1 1-20 0 10 10 0 0 1 20 0 M12 6v6l4 2",
  settings:"M3 6h10m4 0h4M3 12h4m4 0h10M3 18h9m4 0h5M13 4h4v4h-4zM7 10h4v4H7zM12 16h4v4h-4z",
  exit:"M10 3H4v18h6m-1-9h12m-5-5 5 5-5 5",check:"M4 12l5 5L20 6",
  windows:"M3 5h13v12H3zM17 8h4v12H8v-2",
  links:"M10 14a5 5 0 0 0 7 0l4-4a5 5 0 0 0-7-7l-2 2m2 5a5 5 0 0 0-7 0l-4 4a5 5 0 0 0 7 7l2-2",
  globe:"M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18",
  gauge:"M12 14l4-4M3.3 17a9 9 0 1 1 17.4 0",
  cloud:"M7 18a5 5 0 1 1 1-9.9A6 6 0 0 1 19 10a4 4 0 0 1 0 8Z",
  send:"M22 2 11 13M22 2l-7 20-4-9-9-4Z",
  calendar:"M5 5h14q2 0 2 2v12q0 2-2 2H5q-2 0-2-2V7q0-2 2-2M3 10h18M8 3v4M16 3v4",
  mail:"M4 4h16q2 0 2 2v12q0 2-2 2H4q-2 0-2-2V6q0-2 2-2M22 7l-10 6L2 7",
  hash:"M4 9h16M4 15h16M10 3 8 21M16 3l-2 18",
  camera:"M14.5 4h-5L7 7H4a2 2 0 0 0-2 2v9a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2V9a2 2 0 0 0-2-2h-3ZM9 13a3 3 0 1 0 6 0 3 3 0 1 0-6 0",
  mic:"M12 2a3 3 0 0 0-3 3v6a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3M5 10a7 7 0 0 0 14 0M12 17v5",
  chat:"M21 11.5a8.4 8.4 0 0 1-9 8.4 8.5 8.5 0 0 1-3.8-.9L3 21l1.9-5.2A8.4 8.4 0 1 1 21 11.5Z",
  phone:"M22 17v3a2 2 0 0 1-2.2 2A19.8 19.8 0 0 1 2.1 4.2 2 2 0 0 1 4.1 2h3a2 2 0 0 1 2 1.7l.7 2.8a2 2 0 0 1-.5 2.1L8 9.9a16 16 0 0 0 6 6l1.3-1.3a2 2 0 0 1 2.1-.4l2.8.7A2 2 0 0 1 22 17Z",
  at:"M16 8v5a3 3 0 0 0 6 0v-1a10 10 0 1 0-4 8M16 12a4 4 0 1 1-8 0 4 4 0 0 1 8 0"
};
export const $=s=>document.querySelector(s);
export const box=(cls,...kids)=>h("div",{class:cls},...kids);
export const span=(str,cls="")=>h("span",{class:cls},str);
export const sub=str=>h("small",{},str);
export function svg(tag,attrs,...kids){
  const el=document.createElementNS("http://www.w3.org/2000/svg",tag);
  for(const [k,v] of Object.entries(attrs)) el.setAttribute(k,v);
  el.append(...kids);return el;
}
/** art — ключ значка в `library.js`; без него или без файла рисуется name. */
export function icon(name,size=18,art=""){
  if(art) return picture(art,size,()=>icon(name,size));
  return svg("svg",{width:size,height:size,viewBox:"0 0 24 24",fill:"none",stroke:"currentColor",
    "stroke-linecap":"round","stroke-linejoin":"round","stroke-width":size<=13?2.5:1.8,"aria-hidden":"true"},svg("path",{d:glyphs[name]||glyphs.vera}));
}
export const button=(text,fn,cls="",symbol="",art="")=>h("button",{type:"button",class:cls,onclick:fn},symbol&&icon(symbol,art?20:18,art),text);
export const tool=(label,symbol,fn)=>h("button",{type:"button","aria-label":label,title:label,class:"tool",onclick:fn},icon(symbol,17));
export const mark=()=>h("img",{src:new URL("../img/mark.svg",import.meta.url).href,alt:""});
export const empty=msg=>box("empty",msg);
const TONES=["neutral","accent","good","warning","serious","critical"];
export const tag=(text,tone="neutral")=>span(text,"tag tone-"+(TONES.includes(tone)?tone:"neutral"));
export const card=(title,...kids)=>box("tile",title&&h("h3",{},title),...kids);
/** Таблица со своей горизонтальной прокруткой. rows=null — ещё загружается, [] — пусто. */
export function table(name,heads,rows,emptyText="Нет данных"){
  const note=(text,cls="kit-note")=>h("tr",{},h("td",{class:cls,colSpan:heads.length},text));
  const body=rows==null?[note("Загрузка…")]:rows.length?rows.map(cells=>h("tr",{},...cells.map(c=>h("td",{},c))))
    :[note(emptyText,"kit-note kit-note-empty")];
  return box("kit-scroll",h("table",{class:"kit-table","aria-label":name},
    h("thead",{},h("tr",{},...heads.map(t=>h("th",{scope:"col"},t)))),h("tbody",{},...body)));
}
/** На время work кнопка заблокирована и подписана text; повторное нажатие ничего не запускает. */
export async function pending(el,work,text="Отправка…"){
  if(el.disabled)return;
  const kids=[...el.childNodes];
  el.disabled=true;el.setAttribute("aria-busy","true");el.replaceChildren(text);
  try{return await work();}
  finally{el.disabled=false;el.removeAttribute("aria-busy");el.replaceChildren(...kids);}
}
export const number=n=>n==null?"—":new Intl.NumberFormat("ru").format(n);
export { usd };
export const stamp=s=>s?new Date(/[zZ]|[+-]\d\d:\d\d$/.test(s)?s:s+"Z").toLocaleString("ru",{day:"2-digit",month:"short",hour:"2-digit",minute:"2-digit"}):"—";
export function face(id){
  const n=Array.from(id).reduce((v,c)=>v*31+c.charCodeAt(0)>>>0,0);
  const item=box("face f"+({atlas:0,pixel:4,pulse:1,luna:5,iris:3,prism:2}[id.replace(/^staff-/,"")]??n%6),box("bot",box("visor",span(""),span(""))));
  item.setAttribute("aria-hidden","true");return item;
}
export function tabs(items,active,onpick){
  return box("tabs",...items.map(([id,label])=>h("button",{type:"button","aria-pressed":String(active===id),
    onclick:()=>onpick(id)},label)));
}
export const label=(txt,control,help)=>h("label",{class:"field"},span(txt),control,help&&sub(help));
export const input=(placeholder,p={})=>h("input",{type:"text",placeholder,...p});
export function select(items,value){
  const el=h("select",{},...items.map(([id,txt])=>h("option",{value:id},txt)));
  if(value!=null) el.value=value;
  return el;
}
export function getStored(k,def){
  try{return JSON.parse(localStorage.getItem("vera-os."+k))??def;}catch{return def;}
}
export function remember(k,v){try{localStorage.setItem("vera-os."+k,JSON.stringify(v));}catch{/* private tab */}}
let timer;
/** tone: info, success или error; незнакомое значение считается info. */
export function toast(msg,tone="info"){
  const el=$("#toast");
  el.setAttribute("role",tone==="error"?"alert":"status");el.dataset.tone=tone==="error"||tone==="success"?tone:"info";
  delete el.dataset.stale;el.textContent=msg;el.hidden=false;clearTimeout(timer);
  timer=setTimeout(()=>el.hidden=true,3300);
}
/** Незаписанный ввод: обновление страницы его сотрёт. */
const typed=()=>[...document.querySelectorAll("textarea,input:not([type=checkbox],[type=radio],[type=hidden],[type=button],[type=submit])")].some(f=>f.value!==f.defaultValue);
/** Код или оформление действия не загрузились. «Пульт обновился» говорим, только когда это доказано:
 * код чужой сборки сервер не отдаёт (404). Без связи и при прочих сбоях сообщение нейтральное.
 * Браузер помнит неудачный импорт, поэтому в обоих случаях помогает новая страница; действие не повторяется.
 * Подсказка не исчезает сама, её сменит следующее сообщение или перезагрузка. */
export async function loadFailed(){
  const foreign=await foreignBuild();
  const el=$("#toast");
  el.setAttribute("role","alert");el.dataset.tone=foreign?"info":"error";el.dataset.stale="";
  el.replaceChildren(h("span",{},foreign?"Пульт обновился. Обновите страницу":"Не удалось загрузить. Обновите страницу"),
    button("Обновить страницу",()=>{if(!typed()||confirm("Незаписанный ввод пропадёт. Обновить страницу?"))location.reload();},"plain"));
  el.hidden=false;clearTimeout(timer);
}
const activePanel=()=>$(".win.front:not([hidden]) .inspector");
export function back(){
  const dlg=activePanel();
  if(!dlg?.open)return;
  const old=dlg.trail?.pop();
  if(!old){hide();return;}
  dlg.replaceChildren(...old.nodes);
  dlg.setAttribute("aria-label",dlg.querySelector("h2").textContent);
  dlg.querySelector(".expand-detail").setAttribute("aria-pressed",String(dlg.classList.contains("expanded")));
  dlg.scrollTop=old.scroll;
  dlg.querySelector('.body')?.dispatchEvent(new Event('resume'));
  (dlg.contains(old.focus) ? old.focus : dlg.querySelector(".return"))?.focus({preventScroll:true});
}
export function modal(title,...kids){
  const dlg=activePanel();
  const body=box("body",...kids);
  if(!dlg)return body;
  if(!dlg.open){
    dlg.trail=[];
    dlg.classList.remove("expanded");
  }
  else {clearTimeout(dlg.querySelector('.body')?.timer);dlg.trail.push({nodes:[...dlg.childNodes],scroll:dlg.scrollTop,focus:document.activeElement});}
  const prev=button("Назад",back,"text return","next");
  const expand=tool("Развернуть карточку","max",()=>{
    expand.setAttribute("aria-pressed",String(dlg.classList.toggle("expanded")));
  });
  expand.classList.add("expand-detail");
  expand.setAttribute("aria-pressed",String(dlg.classList.contains("expanded")));
  dlg.replaceChildren(h("header",{},prev,h("h2",{},title),expand,tool("Закрыть карточку","close",hide)),body);
  dlg.setAttribute("aria-label",title);
  if(!dlg.open)dlg.show();
  prev.focus({preventScroll:true});
  dlg.scrollTop=0;return body;
}
/** Форма в отдельном окне поверх Пульта; `modal` остаётся боковой карточкой для просмотра. */
export const dialogSheet=(title,...kids)=>sheet(title,icon("close",16),...kids);
installControls();
export function hide(){
  const d=activePanel();if(!d?.open)return;
  d.close();d.trail=[];d.replaceChildren();
}
/** Закрыть карточку, в которой стоит эта форма, — только если форма всё ещё в ней показана.
 * true — форма была на виду у владельца: можно показывать итог (тост, следующую карточку).
 * Ответ, пришедший после ухода в другое окно или после новой формы в той же карточке,
 * не трогает то, что владелец набирает сейчас. */
function closer(el){
  return ({returnToPrevious=false}={})=>{
    const dlg=el.closest("dialog");
    if(!dlg?.open)return false;
    if(dlg.classList.contains("sheet")){dlg.close();return true;}
    const visible=dlg===activePanel();
    if(visible && returnToPrevious)back();
    else {dlg.close();dlg.trail=[];dlg.replaceChildren();}
    return visible;
  };
}
const cancel=event=>{
  const dialog=event.currentTarget.closest("dialog.sheet");
  if(dialog)dialog.close();else back();
};
export function form(submitText,save,...kids){
  const error=box("error"), send=h("button",{type:"submit",class:"primary"},submitText);
  const el=h("form",{class:"stack",onsubmit:async e=>{
    e.preventDefault();if(send.disabled)return;
    error.textContent="";send.disabled=true;send.textContent="Отправка…";
    try{await save(closer(el));}catch(err){error.textContent=err.message;error.scrollIntoView({block:"nearest"});}
    finally{send.disabled=false;send.textContent=submitText;}
  }},...kids,error,box("row end",button("Отмена",cancel,"plain"),send));
  return el;
}
export function errorPanel(err,fn){
  return box("empty",h("p",{},err.message),button("Повторить",fn,"plain","refresh"));
}
/** `limits`: свой срок `ms` долгому действию, `write:false` чтению через POST. */
export async function api(path,data,limits){
  const options={cache:"no-store"};
  if(data!==undefined)Object.assign(options,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(data)});
  const {response:resp,body}=await exchange("api/"+path,options,limits);
  if(resp.status===401)throw sessionError();
  if(!resp.ok||body===null)throw Object.assign(new Error(typeof body?.detail==="string"?body.detail:
    resp.status===422?"Проверьте формат полей.":"Не удалось получить данные ("+resp.status+")"),{status:resp.status});
  return body;
}
