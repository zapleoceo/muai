/** One scale for the scene, ports and packets. Fit measures the actual natural scene, not its width alone. */
import { h } from "../dom.js";
import { getStored, remember } from "../kit.js";

const usual=width=>width>=820?820:1550;
const HEIGHT="office-height-v7";
const MIN=.25, MAX=2;

export function officeViewport(map,{changed=()=>{}}={}) {
  const extent=h("div",{class:"vo-extent"},map);
  const root=h("div",{class:"vo-viewport",tabIndex:0,"aria-label":"Полотно Офиса: масштаб и прокрутка"},extent);
  const value=h("output",{"aria-label":"Масштаб полотна"});
  let zoom=null, fullFit=null, fitTop=null, width=0, scale=1, loading=true;
  const button=(label,action)=>h("button",{type:"button",class:"plain",onclick:action},label);
  const less=button("−",()=>set(scale/1.25)), more=button("+",()=>set(scale*1.25));
  less.setAttribute("aria-label","Уменьшить полотно");
  more.setAttribute("aria-label","Увеличить полотно");
  const fit=button("Вписать",()=>{
    changed();zoom=null;fullFit=true;
    root.closest?.(".vo-office")?.scrollIntoView?.({block:"start",behavior:"instant"});
    fitTop=root.getBoundingClientRect?.().top??null;
    update();root.scrollTo(0,0);
  });
  fit.title="Вся схема по ширине и высоте";
  const controls=h("div",{class:"vo-zoom",role:"group","aria-label":"Масштаб полотна"},less,value,more,fit);
  function set(next) {const value=Math.max(MIN,Math.min(MAX,next));if(value!==zoom)changed();zoom=value;update();}
  // Reserve the widget header, top chrome and dock independently of page scroll.
  // A data update must not shift the viewport budget or reset the event journal.
  function availableHeight() {
    const height=globalThis.visualViewport?.height??globalThis.innerHeight??840;
    const rect=root.getBoundingClientRect?.(), office=root.closest?.(".vo-office")?.getBoundingClientRect();
    const header=rect&&office?Math.max(0,rect.top-office.top):100;
    const visible=fullFit&&fitTop!==null&&fitTop>=0&&fitTop<height?height-fitTop-72:Infinity;
    return Math.max(240,Math.floor(Math.min(height-header-112,visible)));
  }
  function update() {
    const nextWidth=root.clientWidth;
    if(!nextWidth)return;
    // Use the outer width for layout; scrollbar appearance must not rearrange the scene.
    const outer=root.offsetWidth||nextWidth;
    const natural=outer<820?Math.max(300,outer):Math.max(1560,outer);
    map.style.width=natural+"px";
    const last=getStored(HEIGHT,null);
    map.style.setProperty("--vo-reserve",(!loading?0:last?.width===natural?last.height:usual(natural))+"px");
    const height=map.offsetHeight, budget=availableHeight();
    const nextScale=zoom??Math.min(1,nextWidth/natural,(fullFit??nextWidth>=820)&&height?budget/height:1);
    // Refit to new content without consuming a just-arrived move. Explicit zoom
    // and real width/layout changes still stop obsolete on-screen animations.
    if(width&&width!==natural)changed();
    width=natural;scale=nextScale;
    root.style.maxHeight=budget+"px";
    map.style.transform=`scale(${scale})`;
    extent.style.width=width*scale+"px";
    extent.style.height=height*scale+"px";
    value.textContent=Math.round(scale*100)+"%";
    less.disabled=scale<=MIN;more.disabled=scale>=MAX;
  }
  function hold(now,complete) {
    loading=now;
    update();
    const height=map.offsetHeight, last=getStored(HEIGHT,null);
    if(!loading&&complete&&width&&height&&(last?.width!==width||last.height!==height))remember(HEIGHT,{width,height});
  }
  const observer=new ResizeObserver(update);
  observer.observe(root);observer.observe(map);
  const resized=()=>{if(fullFit)fitTop=root.getBoundingClientRect?.().top??null;update();};
  globalThis.addEventListener?.("resize",resized);
  return {root,controls,update,hold,destroy(){observer.disconnect();globalThis.removeEventListener?.("resize",resized);}};
}
