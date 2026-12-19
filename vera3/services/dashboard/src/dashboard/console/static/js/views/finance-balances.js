/** Daily closing balances. The server computes the totals, including missing days. */
import { h } from "../dom.js";

const palette = ["#209d8b","#6791e6","#eba44d","#9e7bd4","#d57390","#64b7cc","#879a46","#ae816c"];
const amount = new Intl.NumberFormat("ru-RU",{maximumFractionDigits:8});
const short = new Intl.NumberFormat("ru-RU",{notation:"compact",maximumFractionDigits:1});
const date = iso => new Date(iso+"T12:00:00Z").toLocaleDateString("ru-RU",{day:"numeric",month:"short",year:"numeric",timeZone:"UTC"});
const selected = new WeakMap();
let mode = "currency";
const rate = new Intl.NumberFormat("ru-RU",{maximumSignificantDigits:6});
const colorOf = (a,i) => a.color || palette[i%palette.length];
const box = (cls,...children) => h("div",{class:"fin-centres-"+cls},...children);
const note = text => h("small",{},text);
function svg(tag,props) {
  const el=document.createElementNS("http://www.w3.org/2000/svg",tag);
  for(const [k,v] of Object.entries(props)) el.setAttribute(k,String(v));
  return el;
}

export function plot(days,accounts,totals,initial,show) {
  // One column per day. Never interpolate before the first known closing balance.
  const n=days.length, width=1000, height=180;
  const pos=days.map(()=>0),neg=pos.slice();
  const bands=[];
  accounts.forEach(({excluded,values},i)=>{
    if(excluded)return;
    values.forEach((v,d)=>{
      if(v==null)return;
      const stack=Number(v)>=0?pos:neg;
      const start=stack[d];
      stack[d]+=Number(v);
      bands.push([d,i,start,stack[d]]);
    });
  });
  const known=totals.filter(v=>v!=null).map(Number);
  const high=Math.max(0,...pos,...known),low=Math.min(0,...neg,...known);
  const y=v=>8+(height-16)*(high-v)/(high-low||1);
  const x=d=>width*(d+.5)/n;
  const graph=svg("svg",{viewBox:"0 0 1000 180",preserveAspectRatio:"none","aria-hidden":"true"});
  for (const value of [low,(low+high)/2,high]) {
    graph.append(svg("line",{x1:0,x2:width,y1:y(value),y2:y(value),stroke:"var(--line)","stroke-dasharray":"6 6"}));
  }
  const stride=Math.ceil(n/450);
  for(const [d,i,a,b] of bands){
    if (d%stride && d!==n-1) continue;
    graph.append(svg("rect",{x:d*width/n,width:Math.max(.6,stride*width/n-.2),y:y(Math.max(a,b)),height:Math.abs(y(a)-y(b)),
      fill:colorOf(accounts[i],i),opacity:accounts[i].estimated?.[d] ? .35 : .8}));
  }
  graph.append(svg("line",{x1:0,x2:width,y1:y(0),y2:y(0),stroke:"var(--line-strong)"}));
  let path="";
  totals.forEach((v,d)=>{
    if(v==null)return;
    path+=(totals[d-1]!=null?" L":" M")+x(d)+" "+y(Number(v));
    if(totals[d-1]==null&&totals[d+1]==null)path+=" h.1";
  });
  graph.append(svg("path",{d:path,fill:"none",stroke:"currentColor","stroke-width":2,
    "stroke-linejoin":"round","stroke-linecap":"round","vector-effect":"non-scaling-stroke"}));
  const focus=svg("rect",{y:0,height,width:width/n,fill:"currentColor",opacity:.08});
  const cursor=svg("line",{y1:0,y2:height,stroke:"currentColor","stroke-dasharray":"3 3"});
  graph.append(focus,cursor);
  const dot=box("dot");
  const pad=box("plot",graph,dot);
  pad.setAttribute("role","slider");
  pad.setAttribute("aria-label","Баланс по дням");
  pad.setAttribute("aria-valuemin","1");
  pad.setAttribute("aria-valuemax",String(n));
  pad.tabIndex=0;
  let current=-1;
  function move(d) {
    d=Math.max(0,Math.min(n-1,d));
    if(d===current)return;
    current=d;
    focus.setAttribute("x",d*width/n);
    cursor.setAttribute("x1",x(d));cursor.setAttribute("x2",x(d));
    dot.hidden=totals[d]==null;
    dot.style.left=x(d)/width*100+"%";
    dot.style.top=y(Number(totals[d]))/height*100+"%";
    pad.setAttribute("aria-valuenow",String(d+1));
    pad.setAttribute("aria-valuetext",show(d));
  }
  function point(e){
    const r=pad.getBoundingClientRect();
    if(r.width)move(Math.floor(n*(e.clientX-r.left)/r.width));
  }
  pad.onpointerdown=e=>{pad.setPointerCapture(e.pointerId);point(e);};
  pad.onpointermove=e=>{if(e.pointerType==="mouse"||pad.hasPointerCapture(e.pointerId))point(e);};
  pad.onkeydown=e=>{
    const target={Home:0,End:n-1,ArrowLeft:current-1,ArrowRight:current+1,ArrowDown:current-1,ArrowUp:current+1}[e.key];
    if(target!=null){e.preventDefault();move(target);}
  };
  move(initial);
  const labels=box("ticks");
  days.forEach((iso,i)=>{
    if(i===0||i===n-1||(i%Math.ceil(n/5)===0&&n-1-i>=Math.ceil(n/8))){
      const tick=note(n>45?iso.slice(0,7):String(Number(iso.slice(-2))));
      tick.style.left=x(i)/width*100+"%";
      labels.append(tick);
    }
  });
  return box("chart",box("scale",note(short.format(high)),note(short.format(low))),pad,labels);
}

export function balanceChart({data,code,finance,onChange}){
  const root=h("section",{class:"fin-card fin-centres","aria-label":"Баланс по счетам"});
  const title=h("h2",{},"Баланс по счетам");
  const report=data.balances;
  if(!report){
    root.append(title,note("Не удалось получить остатки. Обновите финансы."));
    return root;
  }
  const {month,days,currencies}=report;
  const {accounts=[],totals=[],rev=0}=currencies[code]||{};
  const total=box("total"),stamp=note(""),hint=note("");
  const active=accounts.filter(a=>!a.excluded);
  const previous=selected.get(data);
  let day=previous>=0?previous:Math.max(0,days.length-1);
  const error=h("div",{class:"fin-warning",role:"alert"});
  const switcher=h("div",{class:"fin-centres-mode",role:"group","aria-label":"Вид графика"});
  for(const [id,label] of [["currency","По валютам"],["usd","Общий вид, USD"]]){
    const b=h("button",{type:"button","aria-pressed":String(mode===id)},label);
    b.onclick=()=>{mode=id;onChange(data.balances,code);};
    switcher.append(b);
  }
  root.append(box("top",title,stamp),switcher,total);
  if(mode==="usd")return usdView(root,{data,finance,month,days,total,stamp,title});
  async function save(path,body){
    const controls=root.querySelectorAll("input,button");
    root.setAttribute("aria-busy","true");
    error.textContent="";
    for(const node of controls)node.disabled=true;
    try{
      const fresh=await finance("/balances/"+path,{month,...body});
      if(root.isConnected)onChange(fresh,body.currency);
      return true;
    }catch(err){
      error.textContent=err.message;
      return false;
    }finally{
      root.removeAttribute("aria-busy");
      for(const node of controls)node.disabled=false;
    }
  }
  const outputs=[];
  const rows=box("rows");
  const names=h("datalist",{id:"fin-centres-names"});
  accounts.forEach((a,i)=>{
    const check=h("input",{type:"checkbox",checked:!a.excluded,"aria-label":"Включить "+a.account});
    const value=h("strong",{});
    outputs.push(value);
    const pick=h("input",{type:"color",value:colorOf(a,i),"aria-label":"Цвет счёта "+a.account,class:"fin-centres-color"});
    pick.onchange=async()=>{if(!await save("color",{currency:code,rev,account:a.account,color:pick.value}))pick.value=colorOf(a,i);};
    const line=h("label",{class:"fin-centres-row"},check,pick,h("span",{},a.account),value);
    rows.append(line);
    names.append(h("option",{value:a.account}));
    check.onchange=async()=>{
      const excluded=accounts.filter((item,j)=>i===j?!check.checked:item.excluded).map(item=>item.account);
      if(!await save("selection",{currency:code,rev,excluded}))check.checked=!a.excluded;
    };
  });
  function show(d){
    day=d;
    selected.set(data,d);
    const times=[...new Set(active.map(a=>a.observed_at?.[days[d]]?.slice(11,16)).filter(Boolean))];
    stamp.textContent=date(days[d])+(times.length===1?" · "+times[0]:"");
    total.textContent=(totals[d]==null?"—":amount.format(totals[d]))+" "+code;
    hint.textContent=!active.length?"Выберите счета для расчёта.":totals[d]==null?
      active.some(a=>a.estimated?.[d])?"Нет точного итога. Для mono не подтверждён лимит или остаток на эту дату. Оценки отмечены ≈.":
      "Итог неизвестен. Для счетов с прочерком нужен остаток на эту дату или раньше.":
      "Линия показывает сумму выбранных счетов. Галочки сохраняются.";
    outputs.forEach((el,i)=>{
      const v=accounts[i].values[d];
      el.textContent=v==null?"—":(accounts[i].estimated?.[d]?"≈ ":"")+amount.format(v);
      el.classList.toggle("negative",Number(v)<0);
      el.title=accounts[i].anchors.includes(days[d])?"Остаток на дату":"";
    });
    return stamp.textContent+" · "+(totals[d]==null?"Нет итога":total.textContent);
  }
  if(!days.length){
    root.append(note("Для будущего периода ещё нет остатков."));
    return root;
  }
  if(accounts.length){
    if(active.some(a=>a.values.some(v=>v!=null)))root.append(plot(days,accounts,totals,day,show));
    else show(day);
    root.append(hint,rows);
  }else{
    total.hidden=true;
    root.append(note("Пока нет остатков в "+code+". Добавьте счёт и укажите сумму на конец дня по выписке."));
  }
  const account=h("input",{required:true,maxLength:100,placeholder:"Название без номера"});
  account.setAttribute("list",names.id);
  const iso=h("input",{type:"date",required:true,min:days[0],max:days.at(-1),value:days[day]});
  const currency=h("input",{value:code,required:true,pattern:"[A-Za-z]{3}",maxLength:3});
  const value=h("input",{inputMode:"text",required:true,placeholder:"Например, −1500"});
  const field=(text,el)=>h("label",{},text,el);
  const form=h("form",{class:"fin-centres-form",autocomplete:"off"},
    field("Счёт или карта",account),names,field("Дата остатка",iso),
    field("Остаток",value),field("Валюта остатка",currency),
    note("Остаток на конец дня заменит прежнее значение на эту дату. Доходы и расходы не изменятся."),
    h("button",{type:"submit",class:"primary"},"Сохранить остаток"));
  const editor=h("details",{},h("summary",{},"Указать остаток на дату"),form);
  editor.ontoggle=()=>{if(editor.open)iso.value=days[day];};
  form.onsubmit=async e=>{
    e.preventDefault();
    const cur=currency.value.toUpperCase();
    const balance=value.value.replace(/\s/g,"").replace(",",".").replace("−","-");
    if(!account.value.trim()||!/^[-+]?\d+(\.\d+)?$/.test(balance)){
      error.textContent="Введите название счёта и остаток числом.";
      return;
    }
    selected.set(data,days.includes(iso.value)?days.indexOf(iso.value):days.length-1);
    await save("snapshot",{currency:cur,rev:currencies[cur]?.rev||0,account:account.value.trim(),day:iso.value,balance});
  };
  root.append(editor,error);
  return root;
}

const iso16=v=>v?v.slice(0,10).split("-").reverse().join(".")+" "+v.slice(11,16)+" UTC":"";

/** Combined view: selected accounts of all currencies in USD at today's rate; a missing rate leaves a gap. */
function usdView(root,{data,finance,month,days,total,stamp}){
  const body=h("div",{});
  root.append(body);
  const view=data.usd&&data.usd.month===month?Promise.resolve(data.usd):finance("/balances/usd?month="+month).then(r=>(data.usd={...r,month}));
  view.then(r=>{
    if(!root.isConnected)return;
    const prev=selected.get(data);
    let day=prev>=0&&prev<days.length?prev:days.length-1;
    const show=d=>{
      selected.set(data,d);
      stamp.textContent=date(days[d]);
      total.textContent=(r.totals[d]==null?"—":amount.format(r.totals[d]))+" USD";
      return stamp.textContent+" · "+total.textContent;
    };
    if(r.totals.some(v=>v!=null))body.append(plot(days,[],r.totals,day,show));else show(day);
    const lines=Object.entries(r.rates).map(([c,v])=>v.gap?c+": "+v.reason:
      c+" → USD "+rate.format(v.rate)+" · "+v.source+" · "+iso16(v.quoted_at)+(v.stale?" · не обновился":"")+(v.approximate?" · приблизительно":""));
    body.append(note("Счета выбираются и красятся на вкладке «По валютам». Все дни пересчитаны по сегодняшнему курсу, истории курсов нет."),
      ...lines.map(t=>h("div",{class:"fin-centres-rate"},note(t))));
    if(r.gaps.length)body.append(h("div",{class:"fin-warning",role:"alert"},"Нет курса: "+r.gaps.map(g=>g.currency).join(", ")+". Линия разорвана, суммы не подставлены."));
    else if(!r.totals.some(v=>v!=null))body.append(note("Выберите счета для расчёта."));
  }).catch(err=>body.append(h("div",{class:"fin-warning",role:"alert"},err.message)));
  return root;
}
