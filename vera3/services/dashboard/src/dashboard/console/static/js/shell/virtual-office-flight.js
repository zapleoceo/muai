/** Движение по сцене: лист летит между столами только после записи журнала или новой доски. */
import { h } from "../dom.js";
import { icon } from "../kit.js";
import { localRect, sceneBox } from "./virtual-office-geometry.js";
import { sceneCorridor } from "./virtual-office-routing.js";

const LONG = 1700, GAP = 350, AT_ONCE = 4, GLOW = 2200;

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
export function flights(scene, still) {
  const layer = h("div", {class:"vo-flights", "aria-hidden":"true"});
  const glows = new Map();

  function arrive(node) {
    clearTimeout(glows.get(node));
    node.dataset.arrived = "";
    glows.set(node, setTimeout(() => { delete node.dataset.arrived; glows.delete(node); }, GLOW));
  }

  function fly({from, to, text, talk, back, demo}, delay) {
    const target = to ?? from;
    if (!from || !to || from === to || still()) { if (target) arrive(target); return; }
    const box = sceneBox(scene), centre = node => {
      const r = localRect(node,box);
      return [r.left + r.width / 2, r.top + Math.min(r.height / 2, 50)];
    };
    const path = sceneCorridor(scene, box, centre(from), centre(to), from, to);
    if (!path || path.distance === 0) { arrive(to); return; }
    const sheet = h("span", {class:"vo-sheet", "data-talk":talk ? "" : null, "data-back":back ? "" : null, "data-demo":demo ? "" : null}, icon(talk ? "broker" : "tasks", 13), h("b", {}, text));
    layer.append(sheet);
    const at = (x, y, scale) => `translate(${x}px,${y}px) translate(-50%,-50%) scale(${scale})`;
    const frames = flightOffsets(path.points).map(({x,y,offset})=>({transform:at(x,y,1),opacity:1,offset}));
    const run = sheet.animate(frames, {duration:LONG, delay, easing:"linear", fill:"backwards"});
    run.onfinish = () => { sheet.remove(); arrive(to); };
    run.oncancel = () => sheet.remove();
  }

  return {
    layer,
    /** Больше четырёх сразу не разглядеть: остальные только отмечаются на месте прибытия. */
    play(list) {
      list.slice(0, AT_ONCE).forEach((move, i) => fly(move, i * GAP));
      list.slice(AT_ONCE).forEach(({to}) => to && arrive(to));
    },
    /** Перерисовка сцены снимает чужие атрибуты: отметка прибытия должна дожить свой срок. */
    keep() {
      for (const node of glows.keys()) node.dataset.arrived = "";
    },
    stop() {
      for (const run of layer.getAnimations({subtree:true})) run.cancel();
      layer.replaceChildren();
    },
  };
}
