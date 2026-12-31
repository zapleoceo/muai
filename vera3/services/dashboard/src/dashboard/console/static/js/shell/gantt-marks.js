/** События на шкале задачи. Близкие отметки сливаются в одну с числом, поэтому они не накрывают друг друга. */
import { h, icon } from "../kit.js";
import { actorName } from "../ui.js";
import { hours, stamp } from "./gantt-time.js";

// Пятизначное число занимает до 37 пикселей (шрифт Linux), поэтому центры стоят дальше друг от друга.
const GAP = 40, EDGE = 19, LISTED = 8;
/** Порядок важен: группу красит самое значимое событие в ней. */
const SIGN = { ask:"help", done:"check", check:"search", hand:"next", take:"play", note:"" };

/** Соседние отметки ближе GAP пикселей попадают в одну группу. */
function groups(marks, start, end, width) {
  const found = [];
  for (const mark of marks) {
    const place = width * (stamp(mark.at) - start) / (end - start), last = found.at(-1);
    const x = Math.min(Math.max(place, EDGE), width - EDGE);
    if (last && x - last.x < GAP) last.marks.push(mark);
    else found.push({x, marks:[mark]});
  }
  return found;
}

const line = (mark, now) => `${hours(mark, now)} ${mark.agent ? actorName(mark) + ": " : ""}${mark.label}`
  + (mark.count > 1 ? ` ×${mark.count}` : "") + (mark.reason ? ` · ${mark.reason}` : "");

/** Готовые узлы с фразой и строками для подсказки. */
export function markNodes(marks, start, end, now, width) {
  return groups(marks, start, end, width).map(({x, marks:near}) => {
    const total = near.reduce((sum, mark) => sum + mark.count, 0);
    const kind = Object.keys(SIGN).find(key => near.some(mark => mark.kind === key));
    const node = h("span", {class:"gantt-mark", "data-kind":kind, "data-many":total > 1 ? "true" : null},
      total > 1 ? String(total) : SIGN[kind] && icon(SIGN[kind], 11));
    node.style.left = `${100 * x / width}%`;
    const lines = near.slice(-LISTED).map(mark => line(mark, now));
    if (near.length > LISTED) lines.unshift(`Раньше ещё ${near.length - LISTED}`);
    return {node, mark:true, at:stamp(near[0].at), text:lines.join("; "), lines:total > 1 && lines.length > 1 ? [`Событий: ${total}`, ...lines] : lines};
  });
}
