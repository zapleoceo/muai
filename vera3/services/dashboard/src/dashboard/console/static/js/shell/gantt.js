import { h } from "../kit.js";
import { parseUtc, when } from "../format.js";
import { patchChildren } from "../patch.js";
import { ganttData } from "../store.js";

const PERIODS = [["day", "24 часа"], ["week", "7 дней"]];
const LEGEND = { work:"Работа", review:"Проверка", blocked:"Блок",
  waiting:"Ожидание", paused:"Пауза", unknown:"Нет данных", plan:"План" };
const formats = {
  day: new Intl.DateTimeFormat("ru-RU", {hour:"2-digit", minute:"2-digit"}),
  week: new Intl.DateTimeFormat("ru-RU", {day:"2-digit", month:"2-digit"}),
};

const stamp = value => +parseUtc(value);
const percent = (time, start, end) => 100 * (time - start) / (end - start);
const describe = bar => [bar.label, bar.actor, when(bar.start) + " – " + when(bar.end)].filter(Boolean).join(" · ");

function interval(bar, start, end) {
  const from = Math.max(start, stamp(bar.start));
  const to = Math.min(end, stamp(bar.end));
  if (to <= from) return null;
  const element = h("span", {class:"gantt-bar", "data-kind":bar.kind, title:describe(bar)});
  element.style.setProperty("--from", percent(from, start, end) + "%");
  element.style.setProperty("--length", percent(to - from, 0, end - start) + "%");
  return element;
}

function marker(at, start, end) {
  const node = h("span", {class:"gantt-now", title:"Сейчас", "aria-hidden":"true"});
  node.style.left = percent(at, start, end) + "%";
  return node;
}

function lane(ctx, task, start, end, now) {
  const bars = task.bars.map(bar => interval(bar, start, end));
  const track = h("span", {class:"gantt-track", role:"img", "aria-label":task.bars.map(describe).join("; ")},
    ...bars, now < end && marker(now,start,end));
  track.renderKey = JSON.stringify([start,end,now,task.bars]);
  const actors = [...new Set(task.bars.map(bar => bar.actor).filter(Boolean))].join(", ");
  const status = task.status === "done" ? "Завершена" : task.status === "cancelled" ? "Отменена" : "";
  return h("li", {"data-key": JSON.stringify([task.room, task.task_id])},
    h("button", {type:"button", class:"gantt-lane", onclick:()=>ctx.task(task.room, task.task_id)},
      h("span", {class:"gantt-label"}, h("strong", {title:task.title}, task.title),
        h("small", {title:[status, actors].filter(Boolean).join(" · ")},
          [status, actors].filter(Boolean).join(" · "))),
      track));
}

export function gantt(ctx) {
  const rows = h("ul", {class:"gantt-rows bare"});
  const scale = h("div", {class:"gantt-scale", "aria-label":"Шкала времени"});
  const times = h("div", {class:"gantt-ticks"});
  scale.append(h("span", {}, "Задача"), times);
  const legend = h("div", {class:"gantt-legend", "aria-label":"Цвета интервалов"});
  const note = h("p", {class:"gantt-note", role:"status"}, "Загружаются задачи…");
  let period = "day";
  let request = 0;
  const buttons = PERIODS.map(([id,label]) => h("button", {type:"button", "aria-pressed":String(id===period),
    onclick:()=>{
      if (id === period) return;
      period = id;
      for (const [i, button] of buttons.entries()) button.setAttribute("aria-pressed", String(PERIODS[i][0] === id));
      root.dataset.loading = "true";
      refresh();
    }}, label));
  const root = h("section", {class:"desk-gantt", "aria-label":"Диаграмма Ганта"},
    h("header", {}, h("h2", {}, "Гант задач"),
      h("div", {class:"gantt-period", role:"group", "aria-label":"Период"}, ...buttons)),
    scale, rows, note, legend);
  scale.hidden = true;

  function draw(data) {
    const start = stamp(data.start), end = stamp(data.end), now = stamp(data.now);
    if (!(end > start)) throw new Error("Invalid Gantt interval");
    const active = new Set(data.items.flatMap(task=>task.bars.map(bar=>bar.kind)));
    const labeled = Object.entries(LEGEND).filter(([kind])=>active.has(kind));
    patchChildren(legend, labeled.map(([kind, label])=>h("span", {}, h("i", {"data-kind":kind}), label)));
    patchChildren(times, Array.from({length:5}, (_, i)=>{
      const at = start + i * (end - start) / 4;
      return h("time", {dateTime:new Date(at).toISOString()}, formats[period].format(at));
    }));
    patchChildren(rows, data.items.map(task=>lane(ctx, task, start, end, now)));
    scale.hidden = !data.items.length;
    note.textContent = data.items.length ? "" : "За этот период нет зафиксированных интервалов задач.";
    note.hidden = Boolean(data.items.length);
  }

  async function refresh() {
    const current = ++request;
    try {
      const data = await ganttData(period);
      if (request === current) draw(data);
    } catch {
      if (request !== current) return;
      note.hidden = false;
      note.textContent = rows.children.length ? "Обновление не удалось. Показаны последние данные." : "Гант временно недоступен.";
    } finally {
      if (request === current) delete root.dataset.loading;
    }
  }
  return {root, refresh};
}
