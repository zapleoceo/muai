/** Ход работы на полу: тонкая линия по свободным коридорам от входа до готового. Это план, а не передача. */
import { svg } from "../kit.js";
import { localRect, sceneBox } from "./virtual-office-geometry.js";
import { sceneCorridor } from "./virtual-office-routing.js";
import { STAGES } from "./virtual-office-zones.js";

const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
/** Линия начинается и кончается у края плиты, подписи внутри зоны она не закрывает. */
function trim(points, node, box) {
  const r = localRect(node, box), next = points[1];
  const edge = [clamp(next[0], r.left, r.right), clamp(next[1], r.top, r.bottom)];
  return edge[0] === next[0] && edge[1] === next[1] ? points.slice(1) : [edge, ...points.slice(1)];
}

/** Линии пересчитываются, только когда полотно сменило размер: новых чтений и таймеров нет. */
export function officeLanes(scene) {
  const layer = svg("svg", {class:"vo-lanes", "aria-hidden":"true"});
  function draw() {
    const box = sceneBox(scene);
    if (!box.width || !box.height) return;
    const zone = id => id === "dev" ? scene.querySelector(".vo-hall > h3") : scene.querySelector(`.vo-place[data-zone="${id}"]`);
    const centre = node => { const r = localRect(node, box); return [r.left + r.width / 2, r.top + r.height / 2]; };
    layer.replaceChildren(...STAGES.slice(1).flatMap((id, i) => {
      const from = zone(STAGES[i]), to = zone(id);
      const path = from && to && sceneCorridor(scene, box, centre(from), centre(to), from, to);
      if (!path || path.points.length < 2) return [];
      const start = trim(path.points, from, box);
      const points = start.length < 2 ? start : trim(start.reverse(), to, box).reverse();
      return points.length < 2 ? [] : [svg("path", {"data-lane":STAGES[i] + "-" + id, d:"M" + points.map(p => p.join(" ")).join("L")})];
    }));
  }
  const observer = new ResizeObserver(draw);
  observer.observe(scene);
  return {layer, destroy() { observer.disconnect(); }};
}
