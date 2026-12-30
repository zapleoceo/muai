import {box,button,h,number,sub,svg} from "../kit.js";
import {chainName,chainTitle} from "./broker-labels.js";

const sum=values=>values.reduce((a,b)=>a+b,0);
export const validActivity=(row,n)=>[row.calls,row.errors].every(a=>Array.isArray(a) && a.length===n &&
  a.every(v=>Number.isSafeInteger(v) && v>=0)) && row.errors.every((v,i)=>v<=row.calls[i]);

function micro(row,data,group,key) {
  const {name,calls,errors}=row, chain=key.startsWith("chains"), n=calls.length, step=240/n, peak=Math.max(1,...calls);
  const path=calls.map((v,i)=>[(i+.5)*step,37-33*v/peak].join(",")).join("L");
  const marker=svg("rect",{width:step,height:40,opacity:0,fill:"var(--ink)"});
  const graph=svg("svg",{viewBox:"0 0 240 40",preserveAspectRatio:"none","aria-hidden":true},
    svg("path",{d:"M0 37H240",stroke:"var(--line)"}),
    svg("path",{d:"M"+path+"V37H"+step/2+"Z",fill:"var(--accent)",opacity:.13}),
    svg("path",{d:"M"+path,stroke:"var(--accent)",fill:"none","stroke-width":1.6,
      "stroke-linejoin":"round","vector-effect":"non-scaling-stroke"}),marker);
  errors.forEach((v,i)=>{
    if(!v) return;
    const height=Math.max(3,33*v/peak);
    graph.append(svg("rect",{x:(i+.21)*step,y:37-height,width:.58*step,height,rx:1,fill:"var(--red)"}));
  });
  const total=sum(calls), bad=sum(errors);
  const value=h("b",{},number(total)), failures=h("b",{class:bad?"bm-failed":""},number(bad));
  const stamp=sub("За период");
  let cursor=0;
  const point=e=>{
    const rect=graph.getBoundingClientRect();
    group.show(Math.max(0,Math.min(n-1,Math.floor((e.clientX-rect.left)/rect.width*n))));
  };
  const at=i=>{
    const ts=data.series[i].ts;
    return ts.slice(8,10)+"."+ts.slice(5,7)+(data.bucket==="hour"?" "+ts.slice(11,16):"");
  };
  const description=i=>at(i)+" UTC · всего "+number(calls[i])+" · ошибок "+number(errors[i]);
  const track=h("div",{class:"bm-micro",tabIndex:0,role:"slider","aria-label":chain?chainTitle(name):name,
    "aria-valuemin":0,"aria-valuemax":n-1,"aria-valuenow":0,"aria-valuetext":description(0),
    onpointerdown:point,onpointermove:point,onfocus:()=>group.show(cursor),onblur:()=>group.show(null),
    onpointerleave:e=>{if(e.pointerType==="mouse" && !document.activeElement?.matches(".bm-plot,.bm-micro")) group.show(null);},
    onkeydown:e=>{
      const i={Home:0,End:n-1,ArrowLeft:cursor-1,ArrowRight:cursor+1,Escape:null}[e.key];
      if(i!==undefined){e.preventDefault(); group.show(i==null?null:Math.max(0,Math.min(n-1,i)));}
    }},graph);
  group.listen(key,i=>{
    value.textContent=number(i==null?total:calls[i]);
    failures.textContent=number(i==null?bad:errors[i]);
    stamp.textContent=i==null?"За период":at(i);
    marker.setAttribute("opacity",i==null?0:.16);
    if(i==null) return;
    cursor=i;
    marker.setAttribute("x",i*step);
    track.setAttribute("aria-valuenow",i);
    track.setAttribute("aria-valuetext",description(i));
  });
  return box("bm-activity-row",h("span",{title:name},chain?chainName(name):name,
    chain && chainName(name)!==name && sub(name)),track,box("bm-readout",box("row",value,failures),stamp));
}

export function activity(data,group,expanded) {
  if(!data.activity) return null;
  function list(key,title,hint){
    const rows=data.activity[key];
    const node=box("bm-series",box("row between wrap",h("h3",{},title),sub(hint)));
    if(!Array.isArray(rows)||rows.some(row=>!validActivity(row,data.series.length))) {
      node.append(sub("Данные недоступны"));
      return node;
    }
    if(!rows.length) node.append(sub("Нет активности за период"));
    const visible=box("bm-series-list");
    const more=button("",()=>{expanded[key]=!expanded[key];draw();},"text");
    const items=rows.map((row,i)=>micro(row,data,group,key+i));
    function draw(){
      visible.replaceChildren(...items.slice(0,expanded[key]?items.length:4));
      more.textContent=expanded[key]?"Свернуть":"Показать все · "+items.length;
      more.setAttribute("aria-expanded",String(!!expanded[key]));
    }
    draw();
    node.append(visible);
    if(items.length>4) node.append(more);
    return node;
  }
  return box("bm-columns bm-activity",list("chains","Цепочки","Запросы · итоговые ошибки"),
    list("models","Модели","Вызовы · ошибки попыток"));
}
