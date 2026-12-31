/** Шкала одной задачи: сверху отметки событий, ниже полосы работы, метка «сейчас» и подсказка словами. */
import { lasting } from "../format.js";
import { h } from "../kit.js";
import { actorName } from "../ui.js";
import { markNodes } from "./gantt-marks.js";
import { span, stamp } from "./gantt-time.js";

const GROUP = { running:"work", reserved:"held", review:"waiting" };
export const groupOf = bar => GROUP[bar.kind] ?? bar.kind;
const REACH = 12;

const percent = (time, start, end) => 100 * (time - start) / (end - start);

/** Кто, что делал и когда: одна фраза для мыши, касания, клавиатуры и чтения с экрана. */
function describe(bar, now) {
  const who = bar.agent ? actorName(bar) + ": " : "";
  const action = bar.kind === "plan" ? "по плану" : bar.label;
  const time = span(bar, now);
  const length = ["waiting", "blocked", "review"].includes(bar.kind)
    ? " · " + lasting(stamp(bar.end) - stamp(bar.start)) : "";
  return [`${who}${action}, ${time}${length}`, bar.reason].filter(Boolean);
}

function interval(bar, start, end) {
  const from = Math.max(start, stamp(bar.start));
  const to = Math.min(end, stamp(bar.end));
  if (to <= from) return null;
  const element = h("span", {class:"gantt-bar", "data-kind":groupOf(bar)});
  element.style.setProperty("--from", percent(from, start, end) + "%");
  element.style.setProperty("--length", percent(to - from, 0, end - start) + "%");
  return element;
}

function marker(at, start, end) {
  const node = h("span", {class:"gantt-now", title:"Сейчас", "aria-hidden":"true"});
  node.style.left = `min(${percent(at, start, end)}%, calc(100% - 1px))`;
  return node;
}

/** Одна подсказка на диаграмму. Пока её читают, свежие данные ждут: перерисовка убрала бы её из-под указателя. */
export function readout() {
  const tip = h("div", {class:"tip gantt-tip", role:"status"});
  let marked = null, waiting = null;
  function hide() {
    document.removeEventListener("pointerdown", outside);
    tip.remove();
    marked?.classList.remove("on");
    marked = null;
    const redraw = waiting;
    waiting = null;
    redraw?.();
  }
  function outside(event) {
    if (!marked?.closest(".gantt-track")?.contains(event.target)) hide();
  }
  function show(bar) {
    if (marked === bar.node) return;
    marked?.classList.remove("on");
    marked = bar.node;
    marked.classList.add("on");
    tip.replaceChildren(...(bar.lines ?? [bar.text]).map(line => h("div", {}, line)));
    document.body.append(tip);
    document.addEventListener("pointerdown", outside);
    const at = marked.getBoundingClientRect(), box = tip.getBoundingClientRect();
    const middle = at.left + at.width / 2 - box.width / 2;
    tip.style.left = Math.max(8, Math.min(middle, innerWidth - box.width - 8)) + "px";
    tip.style.top = (at.top - box.height - 8 < 8 ? at.bottom + 8 : at.top - box.height - 8) + "px";
  }
  /** Выполнить сразу или когда подсказку уберут. */
  const settle = redraw => { if (marked?.isConnected) waiting = redraw; else redraw(); };
  return {hide, show, settle};
}

/** Полоса бывает в два пикселя, поэтому берётся ближайшая к указателю: в верхней половине отметка, в нижней полоса. */
function nearest(shown, event) {
  const box = event.currentTarget.getBoundingClientRect(), upper = event.clientY - box.top < box.height / 2;
  const find = list => {
    let best = null, least = REACH;
    for (const item of list) {
      const at = item.node.getBoundingClientRect();
      const away = Math.max(at.left - event.clientX, event.clientX - at.right, 0) + (at.height < 8 ? 0.5 : 0);
      if (away < least) [best, least] = [item, away];
    }
    return best;
  };
  return find(shown.filter(item => Boolean(item.mark) === upper)) ?? find(shown.filter(item => Boolean(item.mark) !== upper));
}

export function trackOf(task, start, end, now, read, width, summary = []) {
  const bars = task.bars.map(bar => {
    const lines = describe(bar, now);
    return {node:interval(bar, start, end), at:stamp(bar.start), text:lines.join("; "), lines};
  }).filter(bar => bar.node);
  const shown = [...bars, ...markNodes(task.marks ?? [], start, end, now, width)].sort((a, b) => a.at - b.at);
  function show(item) {
    if (item) read.show({node:item.node, lines:[...summary.slice(0, 1), ...item.lines]});
    else if (summary.length) read.show({node:track, lines:summary});
    else read.hide();
  }
  const point = event => show(nearest(shown, event));
  let at = -1;
  const track = h("div", {class:"gantt-track", role:"img", tabIndex:0, "aria-label":[...summary, ...shown.map(bar => bar.text)].join("; "),
    onpointermove:point, onclick:point, onpointerleave:event => { if (event.pointerType === "mouse") read.hide(); },
    onfocus:() => { if (track.matches(":focus-visible")) { at = shown.length - 1; show(shown[at]); } },
    onblur:() => read.hide(),
    onkeydown:event => {
      const step = {ArrowLeft:-1, ArrowRight:1}[event.key];
      if (event.key === "Escape") read.hide();
      if (!step || !shown.length) return;
      event.preventDefault();
      at = Math.max(0, Math.min(shown.length - 1, at + step));
      show(shown[at]);
    }}, ...(shown.length ? shown.map(item => item.node) : [h("span", {class:"gantt-no-history"}, "Нет отметок за период")]),
    now >= start && now <= end && marker(now, start, end));
  track.renderKey = JSON.stringify([start, end, now, width, summary, task.bars, shown.map(bar => bar.text)]);
  return track;
}
