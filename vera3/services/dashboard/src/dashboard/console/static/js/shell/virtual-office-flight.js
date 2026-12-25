/** Движение по сцене: лист летит между столами только после записи журнала или новой доски. */
import { h } from "../dom.js";
import { icon } from "../kit.js";

const LONG = 1700, GAP = 350, AT_ONCE = 4, GLOW = 2200;

/** @param {HTMLElement} scene @param {() => boolean} still анимация отключена в системе */
export function flights(scene, still) {
  const layer = h("div", {class:"vo-flights", "aria-hidden":"true"});
  const glows = new Map();

  function arrive(node) {
    clearTimeout(glows.get(node));
    node.dataset.arrived = "";
    glows.set(node, setTimeout(() => { delete node.dataset.arrived; glows.delete(node); }, GLOW));
  }

  function fly({from, to, text, talk}, delay) {
    const target = to ?? from;
    if (!from || !to || from === to || still()) { if (target) arrive(target); return; }
    const box = scene.getBoundingClientRect(), centre = node => {
      const r = node.getBoundingClientRect();
      return [r.left - box.left + r.width / 2, r.top - box.top + Math.min(r.height / 2, 50)];
    };
    const [x1, y1] = centre(from), [x2, y2] = centre(to), lift = Math.min(60, 18 + Math.hypot(x2 - x1, y2 - y1) / 8);
    const sheet = h("span", {class:"vo-sheet", "data-talk":talk ? "" : null}, icon(talk ? "broker" : "tasks", 13), h("b", {}, text));
    layer.append(sheet);
    const at = (x, y, scale) => `translate(${x}px,${y}px) translate(-50%,-50%) scale(${scale})`;
    const run = sheet.animate([{transform:at(x1, y1, .6), opacity:0}, {transform:at(x1, y1 - 14, 1), opacity:1, offset:.14},
      {transform:at((x1 + x2) / 2, Math.min(y1, y2) + Math.abs(y1 - y2) / 2 - lift, 1), opacity:1, offset:.52},
      {transform:at(x2, y2 - 10, 1), opacity:1, offset:.88}, {transform:at(x2, y2, .6), opacity:0}],
    {duration:LONG, delay, easing:"ease-in-out", fill:"backwards"});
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
