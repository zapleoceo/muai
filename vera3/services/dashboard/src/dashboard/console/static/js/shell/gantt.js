import { h } from "../kit.js";
import { parseUtc, when } from "../format.js";
import { patchChildren } from "../patch.js";
import { ganttData } from "../store.js";

const PERIODS = [
  ["hour","Час","1 ч"], ["day","24 часа","24 ч"], ["week","7 дней","7 д"],
  ["month","30 дней","30 д"], ["quarter","90 дней","90 д"], ["year","Год","Год"]
];
const LEGEND = { work:"Работа", running:"Идёт, не завершён", held:"На руках", review:"Проверка", blocked:"Блок",
  waiting:"Ожидание", paused:"Пауза", unknown:"Нет данных", reserved:"Выдана, не начата", plan:"План" };
const clock = new Intl.DateTimeFormat("ru-RU", {hour:"2-digit",minute:"2-digit"});
const date = new Intl.DateTimeFormat("ru-RU", {day:"2-digit",month:"2-digit"});
const month = new Intl.DateTimeFormat("ru-RU", {month:"2-digit",year:"2-digit"});
const formats = {hour:clock, day:clock, week:date, month:date, quarter:date, year:month};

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
  const hidden = new Set();
  const legend = h("div", {class:"gantt-legend", role:"group", "aria-label":"Цвета интервалов"});
  const note = h("p", {class:"gantt-note", role:"status"}, "Загружаются задачи…");
  let period = "day", pages = [0], next = null, request = 0;
  const back = h("button", {type:"button", "aria-label":"Более новые задачи", title:"Новее",
    onclick:()=>select(period,pages.slice(0,-1))}, "‹");
  const forward = h("button", {type:"button", "aria-label":"Более ранние задачи", title:"Раньше",
    onclick:()=>select(period,[...pages,next])}, "›");
  const count = h("span", {"aria-live":"polite"});
  const pager = h("div", {class:"gantt-pages",hidden:true},back,count,forward);
  const buttons = PERIODS.map(([id,label,short]) => h("button", {type:"button",
    "aria-label":label, "aria-pressed":String(id===period), title:label,
    onclick:()=>{ if (id!==period || !currentData?.items.length) select(id,[0]); }},
    h("span",{},label), h("span",{class:"gantt-short"},short)));
  const root = h("section", {class:"desk-gantt", "aria-label":"Диаграмма Ганта"},
    h("header", {}, h("h2", {}, "Гант задач"), pager,
      h("div", {class:"gantt-period", role:"group", "aria-label":"Период"}, ...buttons)),
    scale, rows, note, legend);
  scale.hidden = true;

  function select(id, stack) {
    period = id;
    pages = stack;
    buttons.forEach((button,i)=>button.setAttribute("aria-pressed", String(PERIODS[i][0]===id)));
    root.dataset.loading = "true";
    pager.hidden = scale.hidden = true;
    currentData = null;
    rows.replaceChildren();
    legend.replaceChildren();
    note.hidden = false;
    note.textContent = "Загружаются задачи…";
    refresh();
  }

  let currentData;
  function toggle(kind) {
    if (hidden.has(kind)) hidden.delete(kind);
    else hidden.add(kind);
    draw(currentData);
  }

  function draw(data) {
    const start = stamp(data.start), end = stamp(data.end), now = stamp(data.now);
    if (!(end > start)) throw new Error("Invalid Gantt interval");
    next = data.next_offset ?? null;
    back.disabled = pages.length === 1;
    forward.disabled = next === null;
    count.textContent = String(pages.length);
    pager.hidden = back.disabled && forward.disabled;
    const active = new Set(data.items.flatMap(task=>task.bars.map(bar=>bar.kind)));
    const labeled = Object.entries(LEGEND).filter(([kind])=>active.has(kind));
    currentData = data;
    patchChildren(legend, labeled.map(([kind, label])=>h("button", {
      type:"button", "data-key":kind, "aria-pressed":String(!hidden.has(kind)),
      title:(hidden.has(kind) ? "Показать" : "Скрыть") + " · " + label,
      onclick:()=>toggle(kind)
    }, h("i", {"data-kind":kind, "aria-hidden":"true"}), label)));
    patchChildren(times, Array.from({length:5}, (_, i)=>{
      const at = start + i * (end - start) / 4;
      return h("time", {dateTime:new Date(at).toISOString(), title: new Date(at).toLocaleString("ru-RU")}, formats[period].format(at));
    }));
    const visible = data.items.map(task=>({
      ...task, bars:task.bars.filter(bar=>!hidden.has(bar.kind))
    })).filter(task=>task.bars.length);
    patchChildren(rows, visible.map(task=>lane(ctx, task, start, end, now)));
    scale.hidden = !visible.length;
    note.textContent = visible.length ? "" : data.items.length
      ? "Все интервалы скрыты. Выберите тип в легенде."
      : "За этот период нет зафиксированных интервалов задач.";
    note.hidden = Boolean(visible.length);
  }

  async function refresh() {
    const current = ++request;
    try {
      const data = await ganttData(period,pages[pages.length-1]);
      if (request === current) draw(data);
    } catch {
      if (request !== current) return;
      if (!currentData && pages.length > 1) {
        pager.hidden = back.disabled = false;
        forward.disabled = true;
        count.textContent = String(pages.length);
      }
      note.hidden = false;
      note.textContent = currentData ? "Обновление не удалось. Показаны последние данные." : "Гант временно недоступен.";
    } finally {
      if (request === current) delete root.dataset.loading;
    }
  }
  return {root, refresh};
}
