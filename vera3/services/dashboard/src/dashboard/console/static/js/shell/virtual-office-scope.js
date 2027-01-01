/** Последние адресные события. Снимок маршрута по наведению, клавиатуре или касанию. */
import { h } from "../dom.js";
import { svg } from "../kit.js";
import { utcMs } from "../format.js";
import { localRect, sceneBox } from "./virtual-office-geometry.js";
import { seatOf } from "./virtual-office-model.js";
import { sayEvent } from "./virtual-office-words.js";
import { signalLine, signalRoute } from "./virtual-office-signal.js";

const calls=new Set(["request","question"]);
const packets=new Set(["handoff_offer","offer_sent","handoff_accept","offer_accepted","done"]);
const stamp=new Intl.DateTimeFormat("ru",{hour:"2-digit",minute:"2-digit",second:"2-digit"});
const mark=kind=>svg("svg",{viewBox:"0 0 24 24",width:21,height:21,"aria-hidden":"true"},
  svg("path",{d:kind==="call"?"M1 12H6L9 4L13 20L16 12H23":
    kind==="done"?"M3 12L9 18L21 5":"M3 6H14V18H3ZM17 8L21 12L17 16"}));

export function eventScope(floor,lanes,nameOf) {
  const root=h("div",{class:"vo-scope",role:"group","aria-label":"Последние связи в журнале"});
  const layer=h("div",{class:"vo-inspect","aria-hidden":"true"});
  const hint=h("span",{class:"vo-readout"});
  const seat=id=>floor.querySelector('[data-seat="'+CSS.escape(id)+'"]');
  const plot=h("div",{class:"vo-plot",hidden:true});
  const axis=h("div",{class:"vo-axis"});
  const bars=h("div",{class:"vo-bars"});
  const caption=h("div",{class:"vo-range"});
  plot.append(caption,axis,bars);
  const buttons=new Map();
  let selected=null,lit=[];
  function clear() {
    for(const n of lit)n.removeAttribute("data-probe");
    lit=[];
    selected?.setAttribute("aria-pressed","false");
    selected=null;layer.replaceChildren();hint.remove();
  }
  function show(button) {
    clear();
    const {from,to,label,kind}=button.trace;
    if(!from.isConnected||!to.isConnected)return;
    selected=button;
    button.setAttribute("aria-pressed","true");
    lit=[from,to];
    from.dataset.probe="source";to.dataset.probe="target";
    const route=signalRoute(floor,lanes,from,to);
    if(route?.distance)layer.append(signalLine(route.points,kind));
    hint.textContent=label;
    (plot.hidden?root:plot).append(hint);
  }
  function make() {
    const b=h("button",{type:"button","aria-pressed":"false"});
    b.onpointerenter=e=>{if(e.pointerType==="mouse")show(b);};
    b.onpointerleave=e=>{if(e.pointerType==="mouse"&&document.activeElement!==b)clear();};
    b.onfocus=()=>show(b);
    b.onblur=()=>{if(selected===b)clear();};
    b.onclick=()=>{b.focus({preventScroll:true});show(b);};
    b.onkeydown=e=>{if(e.key==="Escape")clear();};
    return b;
  }
  // Свободное место под правой колонкой. На телефоне остаётся короткая лента.
  function layout() {
    const box=sceneBox(floor),right=floor.querySelector(".vo-right");
    if(!right||!box.width)return;
    const r=localRect(right,box), height=box.height-r.bottom-48;
    const rows=new Map(),visible=[];
    const capacity=Math.min(9,Math.floor((height-68)/28));
    const expanded=r.width>=310&&capacity>=3;
    for(const b of buttons.values()) {
      const {from,to}=b.trace;
      if(expanded&&rows.size+Number(!rows.has(from))+Number(!rows.has(to))>capacity)break;
      for(const seat of [from,to])if(!rows.has(seat))rows.set(seat,rows.size);
      visible.push(b);
    }
    root.hidden=expanded||!visible.length;
    plot.hidden=!expanded||!visible.length;
    if(selected&&!visible.includes(selected))clear();
    if(expanded&&visible.length) {
      plot.style.left=r.left+"px";plot.style.width=r.width+"px";plot.style.top=(r.bottom+22)+"px";
      const step=Math.min(38,Math.floor((height-68)/rows.size));
      plot.style.setProperty("--vo-step",step+"px");
      const names=[...rows.keys()].map(n=>n.querySelector(".vo-plaque b,.vo-person-text b")?.textContent??n.getAttribute("aria-label"));
      axis.replaceChildren(...names.map(n=>h("span",{title:n},n)));
      caption.replaceChildren(h("b",{},"Связи"),h("span",{},visible.at(-1).trace.time+"  →  "+visible[0].trace.time));
      for(const b of visible) {
        const {from,to}=b.trace;
        const y=(rows.get(from)+.5)*step,end=(rows.get(to)+.5)*step;
        const dir=Math.sign(end-y);
        const glyph=svg("svg",{width:22,height:step*rows.size,"aria-hidden":"true"},
          svg("line",{x1:11,x2:11,y1:y,y2:end}),
          svg("circle",{cx:11,cy:y,r:4}),
          svg("polygon",{points:"5,"+(end-5*dir)+" 17,"+(end-5*dir)+" 11,"+(end+4*dir)}));
        b.replaceChildren(glyph);
      }
    } else for(const b of visible)b.replaceChildren(mark(b.trace.kind));
    const host=expanded?bars:root;
    for(const [i,b] of visible.reverse().entries()) {
      if(host.children[i]!==b)host.insertBefore(b,host.children[i]??null);
    }
    for(const b of buttons.values())if(!visible.includes(b))b.remove();
    if(selected)show(selected);
  }
  function update(events,now) {
    const seen=new Map();
    const newest=[...(events??[])].sort((a,b)=>utcMs(b.at)-utcMs(a.at));
    for(const e of newest) {
      if(seen.size>=10)break;
      const at=utcMs(e.at);
      if(typeof e.id!=="string"||!e.id||seen.has(e.id)||at===null||at>now||!e.source||(!calls.has(e.kind)&&!packets.has(e.kind)))continue;
      const from=seat(seatOf(e.source)),to=e.kind==="done"?seat("done"):e.target&&seat(seatOf(e.target));
      if(!from||!to||from===to)continue;
      const kind=calls.has(e.kind)?"call":e.kind==="done"?"done":"card";
      const label=stamp.format(at)+" · "+sayEvent(e,nameOf);
      const b=buttons.get(e.id)??make();

      b.dataset.signal=kind;b.setAttribute("aria-label",label);
      b.trace={from,to,kind,label,time:stamp.format(at)};
      seen.set(e.id,b);
    }
    for(const [id,b] of buttons)if(!seen.has(id)) {
      if(selected===b)clear();
      b.remove();buttons.delete(id);
    }
    buttons.clear();
    for(const [id,b] of seen)buttons.set(id,b);
    layout();
  }
  const observer=new ResizeObserver(layout);
  observer.observe(floor);
  return {root,layer,plot,update,clear};
}
