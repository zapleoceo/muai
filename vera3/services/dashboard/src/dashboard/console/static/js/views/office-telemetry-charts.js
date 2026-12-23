import { box, h, sub, svg } from "../kit.js";

const clock = new Intl.DateTimeFormat("ru-RU", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
const time = value => new Date(value).getTime();
const count = n => n.toLocaleString("ru-RU");
const timeLabel = value => clock.format(new Date(value));
const tracks = {
  inbox: { telegram: ["Telegram", "--s1"], email: ["Почта", "--s7"], voice: ["Голос", "--s3"],
    slack: ["Slack", "--s4"], office: ["Офис", "--s5"], other: ["Другие", "--s8"] },
  tasks: { created: ["Созданы", "--s1"], done: ["Завершены", "--s3"], cancelled: ["Отменены", "--s8"] }
};

const left = 48, right = 842, top = 30, bottom = 218, span = right - left;
const css = name => "var(" + name + ")";
const xAt = (ms, a, b) => left + Math.max(0, Math.min(1, (ms - a) / (b - a || 1))) * span;
const title = text => svg("title", {}, text);

function maxOf(values) {
  const value = values.reduce((n, v) => Math.max(n, v), 0);
  return Math.max(2, Math.ceil(value / 2) * 2);
}

function axis(x, start, end, flowMax, sizeMax) {
  return [0, 1, 2].flatMap(i => {
    const y = bottom - (bottom - top) * i / 2;
    return [
      svg("line", {x1:left, y1:y, x2:right, y2:y, class:"od-grid"}),
      svg("text", {x:left-10, y:y+4, "text-anchor":"end", class:"od-axis"}, flowMax * i / 2),
      svg("text", {x:right+10, y:y+4, class:"od-axis od-queue-axis"}, sizeMax * i / 2),
    ];
  }).concat([0, .25, .5, .75, 1].map(p => {
    const ms = start + (end - start) * p;
    return svg("text", {x:x(ms), y:bottom+25, "text-anchor": p === 0 ? "start" : p === 1 ? "end" : "middle",
      class:"od-axis"}, timeLabel(ms));
  }));
}

function streaks(points, interval) {
  const runs = [];
  for (const point of points) {
    const tail = runs.at(-1);
    if (!tail || time(point.at) - time(tail.at(-1).at) > interval * 1.5) runs.push([point]);
    else tail.push(point);
  }
  return runs;
}

export function volumeChart(data, type) {
  const start = time(data.start), end = time(data.now), x = ms => xAt(ms, start, end);
  const rows = type === "inbox" ? data.inbox_flow : data.task_flow;
  const volumes = Object.entries(tracks[type]);
  const points = data.observations.map(p => ({at:p.at, total:p[type]}));
  const current = {at:data.now, total:data.current[type].total};
  const flowMax = maxOf(rows.map(r => Object.values(r.counts).reduce((a,b)=>a+b,0)));
  const sizeMax = maxOf([...points.map(p=>p.total), current.total]);
  const fy = n => bottom - n / flowMax * (bottom - top);
  const sy = n => bottom - n / sizeMax * (bottom - top);
  const plotted = [];
  for (const row of rows) {
    let height = 0;
    const a = x(time(row.at)), b = x(time(row.until));
    const width = Math.max(0, (b-a)*.76);
    for (const [kind, [label, token]] of volumes) {
      const count = row.counts[kind];
      if (!count) continue;
      plotted.push(svg("rect", {x:a+(b-a-width)/2, y:fy(height+count), width,
        height:fy(height)-fy(height+count), fill:css(token), rx:2, class:"od-flow-mark"},
        title(timeLabel(row.at)+" – "+timeLabel(row.until)+" · "+label+": "+count)));
      height += count;
    }
  }
  const line = [];
  const stamp = points[0]?.at;
  if (!stamp || time(stamp) > start) line.push(svg("rect", {x:left, y:top,
    width:x(stamp ? time(stamp) : end)-left, height:bottom-top, class:"od-no-coverage"},
  title("Размер очереди в этот период не измерен")));
  for (const run of streaks(points, 1000*data.sample_seconds)) {
    if (run.length > 1) line.push(svg("polyline", {
      points:run.map(p=>x(time(p.at))+","+sy(p.total)).join(" "), class:"od-queue-line", fill:"none"
    }));
    for (const p of points.length > 250 && run.length > 1 ? [] : run) line.push(svg("circle", {cx:x(time(p.at)), cy:sy(p.total), r:run.length===1?4:2, class:"od-queue-point"},
      title(timeLabel(p.at)+" · очередь "+p.total)));
  }
  line.push(svg("circle", {cx:x(end),cy:sy(current.total),r:5,class:"od-current-point"},
    title(timeLabel(current.at)+" · сейчас "+current.total)));
  const label = type === "inbox" ? "Поступления по каналу, включая связанные с задачами" : "Создание и завершение задач";
  const chart = svg("svg", {viewBox:"0 0 888 252", role:"img","aria-label":label+" и фактические замеры очереди",
    class:"od-volume-svg"}, ...axis(x,start,end,flowMax,sizeMax), ...plotted, ...line);
  const legend = box("od-legend", ...volumes.map(([, [label, token]]) =>
    h("span", {}, h("i", {class:"od-swatch", style:"background:"+css(token)}), label)),
  h("span", {}, h("i", {class:"od-line-key"}), "Всего в очереди · правая шкала"));
  return box("od-chart", chart, legend, sub(stamp
    ? "Первый замер в периоде: "+timeLabel(stamp)+". Пробелы не заполняются."
    : "За выбранный период нет сохранённых замеров очереди. Показана только точка «сейчас»."),
  rows.length ? null : sub("За период нет зарегистрированного потока для этой выборки."));
}

function lanesFor(spans) {
  const agents = new Map();
  for (const row of spans) {
    if (!agents.has(row.agent)) agents.set(row.agent, []);
    const lanes = agents.get(row.agent);
    const free = lanes.find(lane => time(lane.at(-1).end) <= time(row.start));
    if (free) free.push(row);
    else lanes.push([row]);
  }
  return agents;
}

const SOURCES = { office_broker:"прогоны Брокера, внутри модель и инструменты", department:"запросы агента к модели, время ответа вернул Брокер без очереди",
  financier:"журнал прогонов Финансиста" };
const LEASE = "Владение задачей", WORK = "Работа", UNPROVEN = "начало и конец работы не записаны",
  WAITED = "Интервал от постановки до получения результата (включает очередь)", SEEN = "От постановки до последней отметки (включает очередь)",
  SENT = "Отправлен запрос к модели",
  NO_WORK = "нет данных о времени работы";
const sourceText = row => row.sources.map(id => SOURCES[id] || id).join("; ");

function duration(ms) {
  if (ms < 1000) return "меньше секунды";
  const s = Math.round(ms / 1000), hours = Math.floor(s / 3600), minutes = Math.floor(s % 3600 / 60);
  if (hours) return hours+" ч"+(minutes ? " "+minutes+" мин" : "");
  return minutes ? minutes+" мин"+(s % 60 ? " "+s % 60+" с" : "") : s+" с";
}

const bar = (cls, label, style, data) => h("span", {class:cls, role:"img", title:label, "aria-label":label, style, ...data});

function leaseLanes(lanes, pos) {
  return [sub(LEASE), box("od-lanes", ...lanes.map(rows => box("od-lease-lane", ...rows.map(row => {
    const from = pos(row.start), to = pos(row.end), live = row.end_kind === "observed";
    const label = LEASE+": "+timeLabel(row.start)+" → "+timeLabel(row.end)+(live ? " · до замера" : "");
    return bar("od-lease "+(live ? "od-live-lease" : ""), label, "left:"+from+"%;width:"+(to-from)+"%",
      {"data-start":row.start, "data-end":row.end});
  }))))];
}

function workBar(row, i, rows, pos) {
  const from = pos(row.start), data = {"data-state":row.state, "data-start":row.start};
  if (row.state === "unknown") return bar("od-work od-work-unknown",
    "Поставлен "+timeLabel(row.start)+", "+UNPROVEN+" · "+sourceText(row), "--at:"+from+"%", data);
  if (row.state === "sent") return bar("od-work od-work-sent", SENT+" "+timeLabel(row.start)+" · "
    +(row.model_ms === null ? "время ответа неизвестно" : "время ответа "+duration(row.model_ms)+", начало не записано"),
  "--at:"+from+"%", data);
  const to = pos(row.end), loose = {waited:WAITED, observed:SEEN}[row.state];
  // A minimum width only where the neighbours are far: frequent short runs must not look like one long run.
  const gap = 1, prev = rows[i-1], next = rows[i+1];
  const alone = (!prev || from-pos(prev.end) > gap) && (!next || pos(next.start)-to > gap);
  return bar("od-work"+(loose ? " od-work-"+row.state : "")+(alone ? " od-work-alone" : ""),
    (loose || WORK)+": "+timeLabel(row.start)+" → "+timeLabel(row.end)
      +" · "+duration(time(row.end)-time(row.start))+(loose ? " · "+UNPROVEN : "")+" · "+sourceText(row),
    "left:"+from+"%;width:"+(to-from)+"%", {...data, "data-end":row.end});
}

function workLane(work, pos) {
  if (!work) return [h("small", {class:"od-work-none"}, "Работа: "+NO_WORK)];
  const facts = [
    work.busy_ms === null ? "время неизвестно" : duration(work.busy_ms),
    "запусков: "+count(work.runs),
    work.unknown ? "из них без записанных начала и конца: "+count(work.unknown) : "", work.short ? "короче секунды: "+count(work.short) : "",
  ].filter(Boolean).join(" · ");
  const bars = work.spans.filter(row => row.end), marks = work.spans.filter(row => !row.end);
  return [work.runs ? h("small", {class:"od-work-total"}, WORK+": "+facts) : null,
    work.waited_ms === null ? null : h("small", {class:"od-work-wait"}, WAITED+": "+duration(work.waited_ms)),
    work.observed_ms ? h("small", {class:"od-work-seen"}, SEEN+": "+duration(work.observed_ms)) : null,
    work.requests ? h("small", {class:"od-work-model"}, "Время ответа модели: "
      +(work.model_ms === null ? "неизвестно" : duration(work.model_ms))+", запросов "+count(work.requests)
      +(work.untimed && work.model_ms !== null ? ", без времени ответа "+count(work.untimed) : "")) : null,
    box("od-work-lane", ...bars.map((row, i) => workBar(row, i, bars, pos)), ...marks.map(row => workBar(row, 0, [], pos))),
  h("small", {class:"od-work-source"}, "Источник: "+sourceText(work))];
}

function ganttLegend() {
  return box("od-legend od-gantt-legend", ...[["od-lease",LEASE],["od-lease od-live-lease","Владение продолжается"],
    ["od-work",WORK],["od-work od-work-waited",WAITED],["od-work od-work-observed",SEEN],["od-work od-work-unknown","Поставлен, "+UNPROVEN],
    ["od-work od-work-sent",SENT]]
    .map(([cls, label]) => h("span", {}, h("i", {class:"od-key "+cls}), label)));
}

export function ganttChart(data) {
  const start = time(data.start), now = time(data.now), range = now-start || 1;
  const pos = value => 100*Math.max(0,Math.min(1,(time(value)-start)/range));
  const leases = lanesFor(data.leases.spans), work = new Map(data.work.agents.map(row => [row.agent, row]));
  const agents = [...new Set([...leases.keys(), ...work.keys()])].sort((a,b)=>a.localeCompare(b,"ru"));
  const cut = data.leases.truncated
    ? h("p", {class:"od-notice"}, "Слишком много границ владения. Выберите более короткий период.") : null;
  if (!agents.length) return cut || box("od-empty", sub("Нет владений и запусков с подтверждёнными границами."));
  const caption = box("od-gantt-ticks", ...[0,.25,.5,.75,1].map(p=>sub(timeLabel(start+range*p))));
  return box("od-gantt", ganttLegend(), cut, caption, ...agents.map(agent =>
    h("div", {class:"od-agent-lane", "data-agent":agent}, h("strong", {}, agent),
      ...(leases.has(agent) ? leaseLanes(leases.get(agent), pos) : []), ...workLane(work.get(agent), pos))));
}
