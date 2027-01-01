import { executorPill } from "../executor.js";
import { lasting } from "../format.js";
import { h } from "../kit.js";
import { patchChildren } from "../patch.js";
import { avatar, modelOf, ownFace } from "../portraits.js";
import { ganttData } from "../store.js";
import { actorName } from "../ui.js";
import { clock, date, stamp } from "./gantt-time.js";
import { groupOf, readout, trackOf } from "./gantt-track.js";

const PERIODS = [
  ["hour","Час","1 ч"], ["day","24 часа","24 ч"], ["week","7 дней","7 д"],
  ["month","30 дней","30 д"], ["quarter","90 дней","90 д"], ["year","Год","Год"]
];
/** Что видно в легенде. Разницу внутри группы объясняет фраза под указателем: её присылает сервер. */
const LEGEND = { work:"Делает", held:"Держит", waiting:"Ждёт", blocked:"Нужна помощь", paused:"Перерыв", unknown:"Нет сведений", plan:"План" };
const MARKS = { take:"Взял", hand:"Передал", ask:"Вопрос", check:"Проверка", done:"Готово", note:"Сообщение" };
const month = new Intl.DateTimeFormat("ru-RU", {month:"2-digit",year:"2-digit"});
const formats = {hour:clock, day:clock, week:date, month:date, quarter:date, year:month};

/** Кто держал карточку последним, плашкой с карточки задачи; остальные числом. */
function worker(task) {
  const held = task.bars.filter(bar => bar.agent).sort((a, b) => stamp(b.end) - stamp(a.end));
  if (!held.length) held.push(...task.marks.filter(mark => mark.agent).reverse());
  const names = [...new Set(held.map(actorName))];
  if (!names.length) return null;
  const face = ownFace(held[0].agent), model = modelOf(held[0]);
  return h("span", {class:"gantt-who", title:names.join("; ")}, executorPill({name:names[0]}, h("span", {"data-local":[face, model].join(":")}, avatar(face, model))),
    names.length > 1 && h("small", {}, "и ещё " + (names.length - 1)));
}

function currentState(task, now) {
  const bar = task.bars.findLast(item => item.kind !== "plan" && stamp(item.end) >= now);
  if (task.status === "done") return ["work", "Завершена"];
  if (task.status === "cancelled") return ["unknown", "Отменена"];
  if (task.status === "blocked" || bar?.kind === "blocked") {
    return ["blocked", "Нужна помощь" + (bar?.kind === "blocked" ? " · " + lasting(now - stamp(bar.start)) : "")];
  }
  if (task.waiting_until && stamp(task.waiting_until) <= now) return ["blocked", "Срок ожидания вышел"];
  if (task.waiting_until || bar && groupOf(bar) === "waiting") {
    return ["waiting", "Ждёт" + (bar && groupOf(bar) === "waiting" ? " · " + lasting(now - stamp(bar.start)) : "")];
  }
  if (bar) {
    const kind = groupOf(bar);
    return [kind, LEGEND[kind]];
  }
  return ["unknown", task.status === "open" ? "В очереди" : "Нет сведений"];
}

function lane(ctx, task, start, end, now, read, width) {
  const [kind, label] = task.currentState;
  const number = task.task_number ? "№" + task.task_number : "";
  const title = [number, task.title].filter(Boolean).join(" · ");
  return h("li", {class:"gantt-lane", "data-key": JSON.stringify([task.room, task.task_id])},
    h("button", {type:"button", class:"gantt-label", onclick:()=>ctx.task(task.room, task.task_id)},
      h("strong", {title}, number && h("span", {class:"gantt-number"}, number + " "), task.title),
      h("span", {class:"gantt-facts"}, h("small", {class:"gantt-state", "data-state":kind}, label), worker(task))),
    trackOf(task, start, end, now, read, width, [title, label, task.reason].filter(Boolean)));
}

/** События без карточки: запросы сотрудников Веры и рабочие задачи, названия которых стол не показывает. */
function looseLane(marks, start, end, now, read, width) {
  return h("li", {class:"gantt-lane", "data-key":"loose"},
    h("div", {class:"gantt-label"}, h("strong", {}, "Без задачи"), h("small", {}, "Запросы и рабочие события")),
    trackOf({bars:[], marks}, start, end, now, read, width));
}

export function gantt(ctx) {
  const rows = h("ul", {class:"gantt-rows bare"});
  const scale = h("div", {class:"gantt-scale", "aria-label":"Шкала времени"});
  const times = h("div", {class:"gantt-ticks"});
  scale.append(h("span", {}, "Задача и исполнитель"), times);
  const hidden = new Set();
  const legend = h("div", {class:"gantt-legend", role:"group", "aria-label":"Полосы и отметки"});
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
  const read = readout();
  const root = h("section", {class:"desk-gantt", "aria-label":"Диаграмма Ганта"},
    h("header", {}, h("h2", {}, "Журнал Офиса"), pager,
      h("div", {class:"gantt-period", role:"group", "aria-label":"Период"}, ...buttons)),
    scale, rows, note, legend);
  rows.addEventListener("scroll", read.hide, {passive:true});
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

  let currentData, drawnWidth = 0;
  /** Отметки сливаются по ширине экрана, поэтому после её смены раскладываются заново. */
  new ResizeObserver(() => {
    if (currentData && !scale.hidden && Math.abs(times.clientWidth - drawnWidth) > 4) read.settle(() => draw(currentData));
  }).observe(root);
  function toggle(kind) {
    if (hidden.has(kind)) hidden.delete(kind);
    else hidden.add(kind);
    draw(currentData);
  }

  const shownMark = mark => !hidden.has(mark.kind);

  function draw(data) {
    const start = stamp(data.start), end = stamp(data.end), now = stamp(data.now);
    if (!(end > start)) throw new Error("Invalid Gantt interval");
    next = data.next_offset ?? null;
    back.disabled = pages.length === 1;
    forward.disabled = next === null;
    count.textContent = String(pages.length);
    pager.hidden = back.disabled && forward.disabled;
    const active = new Set([...data.items.flatMap(task=>[...task.bars.map(groupOf), ...task.marks.map(mark=>mark.kind)]),
      ...data.loose.map(mark=>mark.kind)]);
    const labeled = Object.entries({...LEGEND, ...MARKS}).filter(([kind])=>active.has(kind));
    currentData = data;
    patchChildren(legend, labeled.map(([kind, label])=>h("button", {
      type:"button", "data-key":kind, "aria-pressed":String(!hidden.has(kind)),
      title:(hidden.has(kind) ? "Показать" : "Скрыть") + " · " + label,
      onclick:()=>toggle(kind)
    }, h("i", {"data-kind":kind, "data-mark":kind in MARKS ? "true" : null, "aria-hidden":"true"}), label)));
    patchChildren(times, Array.from({length:5}, (_, i)=>{
      const at = start + i * (end - start) / 4;
      return h("time", {dateTime:new Date(at).toISOString(), title: new Date(at).toLocaleString("ru-RU")}, formats[period].format(at));
    }));
    const visible = data.items.flatMap(task => {
      const bars = task.bars.filter(bar => !hidden.has(groupOf(bar))), marks = task.marks.filter(shownMark);
      return bars.length || marks.length || !(task.bars.length || task.marks.length)
        ? [{ ...task, bars, marks, currentState: currentState(task, now) }] : [];
    });
    const loose = data.loose.filter(shownMark);
    scale.hidden = !visible.length && !loose.length;
    const width = times.clientWidth || 600;
    drawnWidth = width;
    patchChildren(rows, [...visible.map(task=>lane(ctx, task, start, end, now, read, width)),
      loose.length && looseLane(loose, start, end, now, read, width)].filter(Boolean));
    note.textContent = !scale.hidden ? "" : data.items.length || data.loose.length
      ? "Всё скрыто. Выберите тип в легенде."
      : "За этот период ничего не записано.";
    note.hidden = !scale.hidden;
  }

  async function refresh() {
    const current = ++request;
    try {
      const data = await ganttData(period,pages[pages.length-1]);
      if (request === current) read.settle(() => draw(data));
    } catch {
      if (request !== current) return;
      if (!currentData && pages.length > 1) {
        pager.hidden = back.disabled = false;
        forward.disabled = true;
        count.textContent = String(pages.length);
      }
      note.hidden = false;
      note.textContent = currentData ? "Обновление не удалось. Показаны последние данные." : "Журнал временно недоступен.";
      return false;
    } finally {
      if (request === current) delete root.dataset.loading;
    }
  }
  return {root, refresh};
}
