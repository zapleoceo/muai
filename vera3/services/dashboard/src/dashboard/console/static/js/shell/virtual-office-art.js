/** Рисунки сцены: мебель участков, стопка карточек и окно. Цвета берутся из темы через css/virtual-office-scene.css. */
import { svg } from "../kit.js";

const shape = (tag, cls, attrs) => svg(tag, {class:cls, ...attrs});
const rect = (cls, x, y, width, height, rx = 1.5) => shape("rect", cls, {x, y, width, height, rx});
const path = (cls, d) => shape("path", cls, {d});
const board = (...kids) => svg("svg", {class:"vo-art", viewBox:"0 0 96 60", "aria-hidden":"true"}, shape("ellipse", "shade", {cx:48, cy:56, rx:42, ry:3.6}), ...kids);

const counter = () => [rect("wood", 10, 34, 76, 6), rect("front", 14, 40, 68, 16)];
export const ART = {
  // Почтовый шкаф с ячейками: сюда приходит всё снаружи.
  in:() => board(rect("wood", 14, 10, 68, 46, 3), ...[0, 1, 2].flatMap(c => [0, 1].map(r => rect("hole", 19 + c * 20, 15 + r * 15, 18, 12))),
    path("paper", "M21 25v-6h13v6Z"), path("ink", "m21 19 6.5 4 6.5-4"), path("paper", "M42 40v-7h12v7Z"),
    path("paper", "M62 25v-5h11v5Z"), rect("front", 19, 46, 58, 5)),
  pm:() => board(...counter(), rect("screen", 34, 13, 28, 18, 2), path("glow", "M38 18h13M38 22h20M38 26h9"), rect("metal", 46, 31, 4, 3, 0),
    path("paper", "M68 34v-9h12v9Z"), path("ink", "M70 28h8M70 31h5")),
  // Стеллаж: карточки ждут исполнителя на полках.
  queue:() => board(rect("wood", 14, 6, 4, 50), rect("wood", 78, 6, 4, 50), rect("wood", 14, 21, 68, 3), rect("wood", 14, 38, 68, 3), rect("wood", 14, 53, 68, 3)),
  check:() => board(...counter(), path("paper", "M26 34 31 18h20l5 16Z"), path("ink", "M35 23h12M34 27h14"),
    shape("circle", "lens", {cx:60, cy:21, r:8}), path("handle", "m66 27 7 7")),
  release:() => board(path("box", "M22 24h52v32H22Z"), path("flap", "m22 24 9-11h34l9 11Z"), rect("tape", 43, 13, 10, 24, 0), path("tick", "m33 45 5 5 9-10")),
  finance:() => board(...counter(), rect("metal", 32, 14, 32, 20, 3), shape("circle", "lens", {cx:48, cy:24, r:5.5}), path("ink", "M48 20v8M44 24h8")),
  vera:() => board(...[0, 1, 2].map(n => rect("wood", 24 + n * 17, 8, 15, 48, 2)), ...[0, 1, 2].flatMap(n => [0, 1, 2, 3].map(r => rect("hole", 26.5 + n * 17, 12 + r * 11, 10, 7, 1)))),
  watch:() => board(...counter(), ...[0, 1, 2].map(n => rect("screen", 16 + n * 22, 14, 20, 15, 2)), path("glow", "M19 23l4-4 4 5 6-6M41 25h14M66 18h8M66 22h11")),
  dispatch:() => board(...counter(), rect("metal", 12, 24, 14, 10, 2), path("glow", "M15 28h8"), path("paper", "M66 34v-6h14v6Z"), path("paper", "M69 28v-5h14v5Z")),
};

const SHEETS = 7, PILES = 3;
/** Каждые семь карточек — ещё одна стопка, не больше трёх: перегруженное место видно издали. Точное число написано рядом. */
export function stack(n) {
  const piles = Math.min(PILES, Math.ceil(n / SHEETS)), high = 3 * Math.min(n, SHEETS) + 5, wide = 34 + (piles - 1) * 22;
  return svg("svg", {class:"vo-stack", viewBox:`0 0 ${wide} ${high}`, width:wide, height:high, "data-piles":piles, "aria-hidden":"true"},
    ...Array.from({length:piles}, (_, p) => Array.from({length:Math.min(SHEETS, n - p * SHEETS)}, (_, i) =>
      rect("paper", 2 + p * 22 + (i * 5) % 4, high - 4 - i * 3, 28, 3.4, 1))).flat());
}

/** Рабочее место: экран светится, пока исполнитель держит карточку в работе. */
export const laptop = () => svg("svg", {class:"vo-laptop", viewBox:"0 0 30 20", width:30, height:20, "aria-hidden":"true"},
  rect("metal", 4, 1, 22, 15, 2), rect("screen", 5.5, 2.5, 19, 12, 1), path("glow", "M8 6h9M8 9h13M8 12h6"), rect("metal", 1, 16, 28, 3, 1.5));

/** Окно в стене: днём солнце, в тёмной теме луна. */
export const windowPane = () => svg("svg", {class:"vo-window", viewBox:"0 0 60 34", width:60, height:34, "aria-hidden":"true"},
  rect("sky", 1, 1, 58, 32, 2), shape("circle", "sun", {cx:43, cy:12, r:5}), path("hill", "M2 32V24q12-8 24 0t32-3v11Z"),
  path("frame", "M30 1v32M1 17h58"), shape("rect", "frame", {x:1, y:1, width:58, height:32, rx:2}));
export const plant = () => svg("svg", {class:"vo-plant", viewBox:"0 0 26 40", width:26, height:40, "aria-hidden":"true"},
  path("leaf", "M13 28Q2 22 3 9q9 4 10 19Q14 8 22 4q3 14-9 24Z"), path("pot", "M6 27h14l-2 12H8Z"));
