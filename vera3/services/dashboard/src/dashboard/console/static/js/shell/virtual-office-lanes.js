/** Печатная плата. Разводка и полёты используют одни и те же порты и узлы. */
import { svg } from "../kit.js";
import { localRect, sceneBox } from "./virtual-office-geometry.js";

const trace=(points,attrs)=>svg("path",{d:"M"+points.map(p=>p.join(" ")).join("L"),...attrs});
const via=([cx,cy],r,attrs)=>svg("circle",{cx,cy,r,...attrs});
const length=points=>points.reduce((sum,[x,y],i)=>i?sum+Math.abs(x-points[i-1][0])+Math.abs(y-points[i-1][1]):0,0);

// Путь между двумя ответвлениями. Пересечение дорожки не означает смену стадии.
export function betweenPins(a,b,bridges) {
  let best=null;
  for(const [start,p] of a)for(const [end,q] of b) {
    for(const y of p[0]===q[0]?[p[1]]:bridges) {
      const dots=[start,p,[p[0],y],[q[0],y],q,end];
      const points=dots.filter(([x,v],i)=>!i||x!==dots[i-1][0]||v!==dots[i-1][1]);
      const distance=length(points);
      if(!best||distance<best.distance)best={points,distance};
    }
  }
  return best;
}

export function officeLanes(scene) {
  const layer=svg("svg",{class:"vo-lanes","aria-hidden":"true"});
  const pins=new Map(),bridges=[];
  function draw() {
    const box=sceneBox(scene);
    pins.clear();bridges.length=0;
    if(!box.width||!box.height)return;
    const zones=[...scene.querySelectorAll("[data-zone]")];
    const rect=n=>localRect(n,box);
    const paths=[],pads=[],joints=new Map();
    const rail=(a,b,key)=>{
      const vertical=a[0]===b[0];
      paths.push(trace([a,b],{"data-rail":key}));
      // Две более тонкие дорожки обрываются у площадок, не закрывая основные линии.
      if(length([a,b])<45)return;
      for(const d of [-6,6]) {
        const inset=(p,k)=>vertical?[p[0]+d,p[1]+k]:[p[0]+k,p[1]+d];
        const first=inset(a,11),last=inset(b,-11);
        paths.push(trace([first,last],{class:"vo-filament"}));
        pads.push(via(first,1.65,{class:"vo-pad"}),via(last,1.65,{class:"vo-pad"}));
      }
    };
    const joint=p=>joints.set(p.join(","),p);
    const tap=(node,point,end)=>{
      const id=node.dataset.zone;
      if(!pins.has(node))pins.set(node,[]);
      pins.get(node).push([point,end]);
      paths.push(trace([point,end],{"data-lane":id}));
      joint(end);
      pads.push(via(point,4,{"data-port":id}),via(point,1.6,{class:"vo-pin-core"}));
    };
    const cols=["top","left","mid","right"].map(name=>scene.querySelector(".vo-"+name));
    if(cols.every(n=>n&&n.getBoundingClientRect().width>0)) {
      const [top,left,mid,right]=cols.map(rect);
      const y=(top.bottom+Math.min(left.top,mid.top,right.top))/2;
      const L=(left.right+mid.left)/2,R=(mid.right+right.left)/2;
      const roots=zones.filter(n=>cols[0].contains(n));
      const ends=roots.map(n=>{const r=rect(n);return r.left+r.width/2;});
      rail([Math.min(L,...ends),y],[Math.max(R,...ends),y],"top");
      bridges.push(y);
      let previous=null;
      for(const n of zones) {
        const r=rect(n);
        if(cols[0].contains(n)) {
          const x=r.left+r.width/2;
          tap(n,[x,r.bottom],[x,y]);continue;
        }
        const at=r.top+Math.min(25,r.height/2);
        if(cols[1].contains(n))tap(n,[r.right,at],[L,at]);
        else if(cols[3].contains(n))tap(n,[r.left,at],[R,at]);
        else {
          tap(n,[r.left,at],[L,at]);tap(n,[r.right,at],[R,at]);
          if(previous!==null&&r.top-previous>=16) {
            const through=(previous+r.top)/2;
            bridges.push(through);
            paths.push(trace([[L,through],[R,through]],{"data-rail":"cross"}));
          }
          previous=r.bottom;
        }
      }
      for(const x of [L,R]) {
        bridges.forEach(h=>joint([x,h]));
        const bottom=Math.max(...[...joints.values()].filter(p=>p[0]===x).map(p=>p[1]));
        rail([x,y],[x,bottom],x===L?"left":"right");
      }
    } else if(zones.length) {
      const sorted=zones.map(n=>({n,r:rect(n)})).sort((a,b)=>a.r.top-b.r.top);
      const x=Math.max(5,Math.min(...sorted.map(({r})=>r.left))/2);
      const ys=sorted.map(({r})=>r.top+Math.min(24,r.height/2));
      rail([x,ys[0]],[x,ys.at(-1)],"mobile");
      sorted.forEach(({n,r},i)=>tap(n,[r.left,ys[i]],[x,ys[i]]));
    }
    for(const p of joints.values())pads.push(via(p,3.3,{class:"vo-junction"}));
    layer.replaceChildren(...paths,...pads);
  }
  const observer=new ResizeObserver(draw);
  observer.observe(scene);
  return {layer,draw,destroy(){observer.disconnect();},route(from,to) {
    // У столов и служб есть собственная геометрия внутри зоны.
    const a=pins.get(from.closest(".vo-place")),b=pins.get(to.closest(".vo-place"));
    if(!a||!b||a===b)return null;
    return betweenPins(a[0][0][1]>b[0][0][1]?[...a].reverse():a,b,bridges);
  }};
}
