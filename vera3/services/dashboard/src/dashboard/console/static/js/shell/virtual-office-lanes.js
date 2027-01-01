/** Reference V7 bus: orthogonal shared rails and a tap on every authoritative zone, no invented events. */
import { svg } from "../kit.js";
import { localRect, sceneBox } from "./virtual-office-geometry.js";

export function officeLanes(scene) {
  const layer=svg("svg",{class:"vo-lanes","aria-hidden":"true"});
  function draw() {
    const box=sceneBox(scene);
    if(!box.width||!box.height)return;
    const zoneEls=[...scene.querySelectorAll("[data-zone]")];
    const rect=n=>localRect(n,box), centre=r=>[r.left+r.width/2,r.top+r.height/2];
    const shapes=[];
    const line=(points,attrs={})=>shapes.push(svg("path",{d:"M"+points.map(p=>p.join(" ")).join("L"),...attrs}));
    const tap=(id,point,end)=>{line([point,end],{"data-lane":id});
      shapes.push(svg("circle",{cx:point[0],cy:point[1],r:3,"data-port":id}));};
    const cols=["top","left","mid","right"].map(name=>scene.querySelector(".vo-"+name));
    const desktop=cols.every(n=>n&&n.getBoundingClientRect().width>0);
    if(desktop) {
      const [top,left,mid,right]=cols.map(rect);
      const y=(top.bottom+Math.min(left.top,mid.top,right.top))/2;
      const L=(left.right+mid.left)/2,R=(mid.right+right.left)/2;
      const bottom=Math.min(box.height-8,Math.max(left.bottom,mid.bottom,right.bottom)+8);
      const roots=zoneEls.filter(n=>cols[0].contains(n));
      const ends=roots.map(n=>centre(rect(n))[0]);
      line([[Math.min(L,...ends),y],[Math.max(R,...ends),y]],{"data-rail":"top"});
      line([[L,y],[L,bottom]],{"data-rail":"left"});
      line([[R,y],[R,bottom]],{"data-rail":"right"});
      let previous=null;
      for(const n of zoneEls) {
        const r=rect(n),id=n.dataset.zone;
        if(cols[0].contains(n)) {const x=centre(r)[0];tap(id,[x,r.bottom],[x,y]);continue;}
        const at=r.top+Math.min(16,r.height/2);
        if(cols[1].contains(n))tap(id,[r.right,at],[L,at]);
        else if(cols[3].contains(n))tap(id,[r.left,at],[R,at]);
        else {
          tap(id,[r.left,at],[L,at]);tap(id,[r.right,at],[R,at]);
          if(previous!==null&&r.top-previous>=16) {
            const through=(previous+r.top)/2;
            line([[L,through],[R,through]],{"data-rail":"cross"});
          }
          previous=r.bottom;
        }
      }
    } else {
      const sorted=zoneEls.map(n=>({id:n.dataset.zone,r:rect(n)})).sort((a,b)=>a.r.top-b.r.top);
      if(sorted.length) {
        const x=Math.max(5,Math.min(...sorted.map(({r})=>r.left))/2);
        const positions=sorted.map(({r})=>r.top+Math.min(16,r.height/2));
        line([[x,positions[0]],[x,positions.at(-1)]],{"data-rail":"mobile"});
        sorted.forEach(({id,r},i)=>tap(id,[r.left,positions[i]],[x,positions[i]]));
      }
    }
    layer.replaceChildren(...shapes);
  }
  const observer=new ResizeObserver(draw);
  observer.observe(scene);
  return {layer,draw,destroy(){observer.disconnect();}};
}
