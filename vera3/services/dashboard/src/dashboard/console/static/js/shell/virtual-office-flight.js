/** Движение по сцене: лист летит между столами только после записи журнала или новой доски. */
import { h } from "../dom.js";
import { signalHead, signalLine, signalRoute, ignite } from "./virtual-office-signal.js";

const GAP = 320, AT_ONCE = 4, GLOW = 2200;

/** WAAPI requires offsets in [0,1]. Float conversions from a scaled DOM can
 * differ by an ulp from the Dijkstra distance; derive both from the same points. */
export function flightOffsets(points) {
  const lengths=points.map(([x,y],i)=>i?Math.abs(x-points[i-1][0])+Math.abs(y-points[i-1][1]):0);
  const total=lengths.reduce((a,b)=>a+b,0);
  let travelled=0;
  return points.map(([x,y],i)=>{travelled+=lengths[i];return {x,y,
    offset:i===points.length-1?1:total?Math.max(0,Math.min(1,travelled/total)):0};});
}

/** @param {HTMLElement} scene @param {() => boolean} still анимация отключена в системе */
export function flights(scene, still, lanes) {
  const layer = h("div", {class:"vo-flights", "aria-hidden":"true"});
  const glows = new Map();

  function arrive(node) {
    clearTimeout(glows.get(node));
    node.dataset.arrived = "";
    glows.set(node, setTimeout(() => { delete node.dataset.arrived; glows.delete(node); }, GLOW));
  }

  function fly(step, delay) {
    const {from,to,talk,back}=step;
    const target = to ?? from;
    if (!from || !to || from === to || still()) { if (target) arrive(target); return; }
    const path=signalRoute(scene,lanes,from,to);
    if(!path || !path.distance || path.points.length<2) { arrive(to); return; }
    const sheet=signalHead(step),kind=talk?"call":back?"return":"card";
    const rail=signalLine(path.points,kind);
    const packet=h("div",{class:"vo-transit"},rail,sheet);
    layer.append(packet);
    const duration=Math.min(2520,(talk?840:1210)+path.distance*1.25);
    const timing={duration,delay,easing:"linear",fill:"both"};
    const positions=flightOffsets(path.points);
    const fade=ignite(rail,positions,path.distance,timing);
    const frames=positions.map(({x,y,offset})=>({
      transform:"translate("+x+"px,"+y+"px) translate(-50%,-50%)",offset}));
    sheet.animate([{opacity:0},{opacity:1,offset:.08},{opacity:1,offset:.9},{opacity:0}],timing);
    const run=sheet.animate(frames,timing);
    run.onfinish=()=>{sheet.remove();if(to.isConnected)arrive(to);};
    run.oncancel=()=>packet.remove();
    fade.onfinish=()=>packet.remove();
  }

  return {
    layer,
    /** Больше четырёх сразу не разглядеть: остальные только отмечаются на месте прибытия. */
    play(list) {
      const room=Math.max(0,AT_ONCE-layer.querySelectorAll(".vo-sheet").length);
      list.slice(0,room).forEach((move,i)=>fly(move,i*GAP));
      list.slice(room).forEach(({to}) => to && arrive(to));
    },
    /** Перерисовка сцены снимает чужие атрибуты: отметка прибытия должна дожить свой срок. */
    keep() {
      for (const node of glows.keys()) node.dataset.arrived = "";
    },
    stop() {
      for (const run of layer.getAnimations({subtree:true})) run.cancel();
      layer.replaceChildren();
      for(const [node,timeout] of glows){clearTimeout(timeout);delete node.dataset.arrived;}
      glows.clear();
    },
  };
}
