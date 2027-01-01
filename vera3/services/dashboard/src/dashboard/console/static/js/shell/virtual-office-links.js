/** Кто с кем работает: тонкие неподвижные линии между местами. Видны и в тихое время, движения не дают. */
import { localRect, sceneBox } from "./virtual-office-geometry.js";
import { svg } from "../kit.js";
import { sceneCorridor } from "./virtual-office-routing.js";

/** @param {HTMLElement} scene сцена; слой лежит под столами и участками */
export function workLinks(scene) {
  const layer = svg("svg", {class:"vo-links", "aria-hidden":"true"});
  let pairs = [];

  function draw() {
    const box = sceneBox(scene), centre = node => {
      const r = localRect(node.querySelector(".portrait") ?? node,box);
      return [r.left + r.width / 2, r.top + r.height / 2];
    };
    layer.replaceChildren(...pairs.filter(({from, to}) => from.isConnected && to.isConnected).flatMap(({key, from, to}) => {
      const path=sceneCorridor(scene,box,centre(from),centre(to),from,to);
      return path?.points.length>1?[svg("path",{"data-link":key,d:"M"+path.points.map(p=>p.join(" ")).join("L")})]:[];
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
