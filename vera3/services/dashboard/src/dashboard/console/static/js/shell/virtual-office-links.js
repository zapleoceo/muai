/** Кто с кем работает: тонкие неподвижные линии между местами. Видны и в тихое время, движения не дают. */
import { localRect, sceneBox } from "./virtual-office-geometry.js";
import { svg } from "../kit.js";

/** @param {HTMLElement} scene сцена; слой лежит под столами и участками */
export function workLinks(scene) {
  const layer = svg("svg", {class:"vo-links", "aria-hidden":"true"});
  let pairs = [];

  function draw() {
    const box = sceneBox(scene), centre = node => {
      const r = localRect(node.querySelector(".portrait") ?? node,box);
      return [r.left + r.width / 2, r.top + r.height / 2];
    };
    layer.replaceChildren(...pairs.filter(({from, to}) => from.isConnected && to.isConnected).map(({key, from, to}) => {
      const [x1, y1] = centre(from), [x2, y2] = centre(to), lift = Math.min(40, Math.hypot(x2 - x1, y2 - y1) / 8);
      return svg("path", {"data-link":key, d:`M${x1} ${y1}Q${(x1 + x2) / 2} ${(y1 + y2) / 2 - lift} ${x2} ${y2}`});
    }));
  }
  new ResizeObserver(draw).observe(scene);

  return {
    layer,
    /** @param {{key:string, from:Element, to:Element}[]} list одна пара мест — одна линия */
    show(list) {
      pairs = [...new Map(list.map(pair => [pair.key, pair])).values()];
      draw();
    },
  };
}
