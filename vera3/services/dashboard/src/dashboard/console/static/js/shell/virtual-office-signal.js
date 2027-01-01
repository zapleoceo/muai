/** Световой след, проход через контакты и направление реального события. */
import { svg } from "../kit.js";
import { h } from "../dom.js";
import { localRect, sceneBox } from "./virtual-office-geometry.js";
import { sceneCorridor } from "./virtual-office-routing.js";

export function signalRoute(scene,lanes,from,to) {
  const wired=lanes?.route(from,to);
  if(wired)return wired;
  const box=sceneBox(scene), centre=node=>{
    const r=localRect(node,box);
    return [r.left+r.width/2,r.top+Math.min(r.height/2,50)];
  };
  const path=sceneCorridor(scene,box,centre(from),centre(to),from,to);
  if(!path?.distance)return null;
  // Остановиться на краю места, не закрывая имя и номер дела.
  const points=path.points.map(p=>p.slice());
  function trim(node,i,j) {
    const a=points[i],b=points[j],r=localRect(node.closest(".vo-place")??node,box);
    if(a[0]===b[0])a[1]=b[1]>a[1]?Math.min(r.bottom,b[1]):Math.max(r.top,b[1]);
    else a[0]=b[0]>a[0]?Math.min(r.right,b[0]):Math.max(r.left,b[0]);
  }
  trim(from,0,1);trim(to,points.length-1,points.length-2);
  const list=points.filter(([x,y],i)=>!i||x!==points[i-1][0]||y!==points[i-1][1]);
  const distance=list.reduce((n,[x,y],i)=>n+(i?Math.abs(x-list[i-1][0])+Math.abs(y-list[i-1][1]):0),0);
  return {points:list,distance};
}

const pathOf=points=>"M"+points.map(p=>p.join(" ")).join("L");
const pad=([cx,cy],r,cls)=>svg("circle",{cx,cy,r,class:cls});

// Разные формы остаются различимыми при потере цвета.
function tip(points) {
  const [x,y]=points.at(-1), [px,py]=points.at(-2);
  const angle=Math.atan2(y-py,x-px)*180/Math.PI;
  return svg("path",{class:"vo-tip",d:"M-14 -5 L-5 0 L-14 5",
    transform:"translate("+x+" "+y+") rotate("+angle+")"});
}

export function signalLine(points,kind) {
  const d=pathOf(points);
  return svg("svg",{class:"vo-signal","data-signal":kind,"aria-hidden":"true"},
    svg("path",{d,class:"vo-signal-bed"}),svg("path",{d,class:"vo-signal-line"}),
    pad(points[0],4,"vo-origin"),pad(points.at(-1),5,"vo-destination"),tip(points));
}

export function ignite(line,positions,total,timing) {
  const d=line.querySelector(".vo-signal-line").getAttribute("d");
  const {duration,delay}=timing;
  const fade=line.animate([{opacity:0},{opacity:1,offset:.08},{opacity:1,offset:.8},{opacity:0}],
    {duration:duration+1250,delay,fill:"both"});
  for(const [size,width,opacity] of [[106,8,.17],[72,4,.6],[32,2.5,1]]) {
    const span=Math.min(size,total*.55);
    const trail=svg("path",{d,class:"vo-current-pulse","stroke-width":width,opacity,
      "stroke-dasharray":span+" "+(total+span+2)});
    line.append(trail);
    trail.animate([{strokeDashoffset:span+"px"},{strokeDashoffset:(span-total)+"px"}],timing);
  }
  positions.forEach(({x,y,offset},i)=>{
    const landing=i===positions.length-1;
    const ring=pad([x,y],4,"vo-ring");
    line.append(ring);
    ring.animate([{transform:"scale(.7)",opacity:1},{transform:landing?"scale(5)":"scale(2.6)",opacity:0}],
      {duration:landing?780:440,delay:delay+duration*offset,fill:"both",easing:"ease-out"});
  });
  return fade;
}

// На ленте нет текста задачи. Номер берём только из публичного маршрута.
export function signalHead({talk,back,demo,text,number}) {
  const label=demo?text:number?"№"+number:"";
  return h("span",{class:"vo-sheet","data-talk":talk?"":null,"data-back":back?"":null,
    "data-demo":demo?"":null,"data-signal":talk?"call":back?"return":"card"},
    h("i",{}),!talk&&label?h("b",{},label):null);
}
