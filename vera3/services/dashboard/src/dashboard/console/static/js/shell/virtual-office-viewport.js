/** Один масштаб для сцены, линий и пакетов; источники данных и таймеры не добавляются. */
import { h } from "../dom.js";

export function officeViewport(map,{changed=()=>{}}={}) {
  const extent=h("div",{class:"vo-extent"},map);
  const root=h("div",{class:"vo-viewport",tabIndex:0,"aria-label":"Полотно Офиса: масштаб и прокрутка"},extent);
  const value=h("output",{"aria-label":"Масштаб полотна"});
  let zoom=null, width=0, scale=1;
  const button=(label,action)=>h("button",{type:"button",class:"plain",onclick:action},label);
  const less=button("−",()=>set(scale/1.25)), more=button("+",()=>set(scale*1.25));
  less.setAttribute("aria-label","Уменьшить полотно");
  more.setAttribute("aria-label","Увеличить полотно");
  const fit=button("Вписать",()=>{zoom=null;update();root.scrollTo(0,0);});
  const controls=h("div",{class:"vo-zoom",role:"group","aria-label":"Масштаб полотна"},less,value,more,fit);
  function set(next) {zoom=Math.max(.25,Math.min(2,next));update();}
  function update() {
    if(!root.clientWidth)return;
    const nextWidth=root.clientWidth;
    const natural=nextWidth<820 ? nextWidth : Math.max(1120,nextWidth);
    const nextScale=zoom??Math.min(1,nextWidth/natural);
    if(width!==natural||scale!==nextScale)changed();
    width=natural;scale=nextScale;
    // Вписанная карта листается вместе со страницей, своя прокрутка нужна только увеличенной.
    root.style.maxHeight=zoom===null ? "none" : "";
    map.style.width=width+"px";
    map.style.transform=`scale(${scale})`;
    extent.style.width=width*scale+"px";
    extent.style.height=map.offsetHeight*scale+"px";
    value.textContent=Math.round(scale*100)+"%";
    less.disabled=scale<=.25;more.disabled=scale>=2;
  }
  const observer=new ResizeObserver(update);
  observer.observe(root);observer.observe(map);
  return {root,controls,update,destroy(){observer.disconnect();}};
}
