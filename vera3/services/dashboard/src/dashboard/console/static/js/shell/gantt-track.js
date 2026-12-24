/** Шкала одной задачи: сверху отметки событий, ниже полосы работы, метка «сейчас» и подсказка словами. */
import { h } from "../kit.js";
import { actorName } from "../ui.js";
import { markNodes } from "./gantt-marks.js";
import { span, stamp } from "./gantt-time.js";

const GROUP = { running:"work", reserved:"held", review:"waiting", blocked:"waiting" };
export const groupOf = bar => GROUP[bar.kind] ?? bar.kind;
const REACH = 12;

const percent = (time, start, end) => 100 * (time - start) / (end - start);

/** Кто, что делал и когда: одна фраза для мыши, касания, клавиатуры и чтения с экрана. */
const phrase = (bar, now) => `${bar.agent ? actorName(bar) + ": " : ""}${bar.kind === "plan" ? "по плану" : bar.label}, ${span(bar, now)}`;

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
  node.style.left = percent(at, start, end) + "%";
  return node;
}

/** Одна подсказка на диаграмму. Пока её читают, свежие данные ждут: перерисовка убрала бы её из-под указателя. */
export function readout() {
  const tip = h("div", {class:"tip gantt-tip", role:"status"});
  let marked = null, waiting = null;
  function hide() {
    tip.remove();
    marked?.classList.remove("on");
    marked = null;
    const redraw = waiting;
    waiting = null;
    redraw?.();
  }
  function show(bar) {
    if (marked === bar.node) return;
    marked?.classList.remove("on");
    marked = bar.node;
    marked.classList.add("on");
    tip.replaceChildren(...(bar.lines ?? [bar.text]).map(line => h("div", {}, line)));
    document.body.append(tip);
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

export function trackOf(task, start, end, now, read, width) {
  const bars = task.bars.map(bar => ({node:interval(bar, start, end), at:stamp(bar.start), text:phrase(bar, now)})).filter(bar => bar.node);
  const shown = [...bars, ...markNodes(task.marks ?? [], start, end, now, width)].sort((a, b) => a.at - b.at);
  const point = event => { const bar = nearest(shown, event); if (bar) read.show(bar); else read.hide(); };
  let at = -1;
  const track = h("div", {class:"gantt-track", role:"img", tabIndex:0, "aria-label":shown.map(bar => bar.text).join("; "),
    onpointermove:point, onclick:point, onpointerleave:event => { if (event.pointerType === "mouse") read.hide(); },
    onfocus:() => { if (track.matches(":focus-visible")) { at = shown.length - 1; if (shown[at]) read.show(shown[at]); } },
    onblur:() => read.hide(),
    onkeydown:event => {
      const step = {ArrowLeft:-1, ArrowRight:1}[event.key];
      if (event.key === "Escape") read.hide();
      if (!step || !shown.length) return;
      event.preventDefault();
      at = Math.max(0, Math.min(shown.length - 1, at + step));
      read.show(shown[at]);
    }}, ...shown.map(item => item.node), now < end && marker(now, start, end));
  track.renderKey = JSON.stringify([start, end, now, width, task.bars, shown.map(bar => bar.text)]);
  return track;
}
