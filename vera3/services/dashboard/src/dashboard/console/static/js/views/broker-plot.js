import {box,h,sub,svg} from "../kit.js";

export function spark(line,color) {
  const peak=Math.max(1e-12,...line);
  return svg("svg",{class:"bm-mini",viewBox:"0 0 68 20","aria-hidden":true},
    svg("polyline",{fill:"none",stroke:color,"stroke-width":1.6,"stroke-linejoin":"round",
      points:line.map((v,i)=>[1+i*66/Math.max(1,line.length-1),18-v*16/peak].join(",")).join(" ")}));
}

export function chartGroup() {
  const listeners=new Map();
  return {listen:(key,fn)=>listeners.set(key,fn), show:i=>listeners.forEach(fn=>fn(i))};
}

const fmt = (ts, hourly) => hourly ? ts.slice(11,16) : ts.slice(8,10)+"."+ts.slice(5,7);
const axis=new Intl.NumberFormat("ru",{notation:"compact",maximumSignificantDigits:3});

export function plot(data,name,lines,palette,format,group,legend=[],errors=null) {
  const hourly=data.bucket==="hour", points=data.series, n=points.length, step=600/n;
  const totals=points.map((_,i)=>lines[0][i]==null?null:lines.reduce((v,line)=>v+line[i],0));
  const peak=Math.max(0,...totals.filter(Number.isFinite));
  const graph=svg("svg",{viewBox:"0 0 600 100",preserveAspectRatio:"none","aria-hidden":true},
    svg("path",{d:"M0 4H600M0 50H600M0 96H600",stroke:"var(--line)","stroke-dasharray":"5 4"}));
  const y=v=>96-(peak?92*v/peak:0);
  if (legend.length) {
    totals.forEach((_,i)=>{
      let acc=0;
      lines.forEach((line,j)=>{
        const top=y(acc+line[i]), height=y(acc)-top;
        acc+=line[i];
        if(height>0) graph.append(svg("rect",{x:(i+.13)*step,width:step*.74,y:top,height,fill:palette[j]}));
      });
    });
  } else {
    let part=[];
    function finish(){
      if(!part.length) return;
      const d="M"+part.map(i=>[(i+.5)*step,y(totals[i])].join(",")).join("L");
      graph.append(svg("path",{d:d+"V96H"+(part[0]+.5)*step+"Z",fill:palette[0],opacity:.14}),
        svg("path",{d:part.length===1?d+"h1":d,fill:"none",stroke:palette[0],"stroke-linejoin":"round",
          "stroke-linecap":"round","stroke-width":2,"vector-effect":"non-scaling-stroke"}));
      part=[];
    }
    totals.forEach((v,i)=>v==null?finish():part.push(i));
    finish();
  }
  errors?.forEach((v,i)=>{
    if(!v) return;
    const height=Math.max(4,92*v/peak);
    graph.append(svg("rect",{x:(i+.2)*step,width:step*.6,y:96-height,height,rx:1,fill:"var(--red)"}));
  });
  const marker=svg("rect",{width:step,height:100,fill:"var(--ink)",opacity:0});
  graph.append(marker);
  const caption=i=>(hourly?fmt(points[i].ts,false)+" ":"")+fmt(points[i].ts,hourly)+" UTC · "+format(totals[i])+(errors?" · ошибок "+format(errors[i]):"");
  const initial=(legend.length?"За период · "+format(totals.reduce((a,b)=>a+b,0)):
    "Пик · "+(totals.every(v=>v==null)?"—":format(peak)));
  const current=sub(initial);
  let cursor=0;
  function pointAt(e){
    const bounds=graph.getBoundingClientRect();
    group.show(Math.max(0,Math.min(n-1,Math.floor((e.clientX-bounds.left)*n/bounds.width))));
  }
  const wrap=h("div",{class:"bm-plot",role:"slider",tabIndex:0,"aria-label":name,
    "aria-valuemin":0,"aria-valuemax":n-1,"aria-valuenow":0,"aria-valuetext":caption(0),
    onfocus:()=>group.show(cursor),onblur:()=>group.show(null),
    onkeydown:e=>{
      const move={ArrowRight:cursor+1,ArrowUp:cursor+1,ArrowDown:cursor-1,ArrowLeft:cursor-1,Home:0,End:n-1};
      if(Object.hasOwn(move,e.key)){e.preventDefault();group.show(Math.max(0,Math.min(n-1,move[e.key])));}
    },onpointerdown:pointAt,onpointermove:pointAt,
    onpointerleave:e=>{if(e.pointerType==="mouse" && !document.activeElement?.matches(".bm-plot,.bm-micro")) group.show(null);}},graph);
  group.listen(name,i=>{
    marker.setAttribute("opacity",i==null?0:.13);
    current.textContent=i==null?initial:caption(i);
    legend.forEach((b,j)=>{b.textContent=format(i==null?lines[j].reduce((a,b)=>a+b,0):lines[j][i]);});
    if(i==null) return;
    cursor=i;
    marker.setAttribute("x",i*step);
    wrap.setAttribute("aria-valuenow",i);
    wrap.setAttribute("aria-valuetext",caption(i));
  });
  const ticks=Array.from({length:Math.min(n,5)},(_,i)=>sub(fmt(points[Math.round((n-1)*i/Math.min(4,n-1)||0)].ts,hourly)));
  return box("bm-track",box("bm-grid",box("bm-y",sub(peak?axis.format(peak):""),sub(peak?axis.format(peak/2):""),sub("0")),
    wrap,box("bm-x",...ticks)),current);
}
