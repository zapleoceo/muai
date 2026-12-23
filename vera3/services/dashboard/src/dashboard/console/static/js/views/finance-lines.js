/**
 * Остатки счетов линиями: один график на валюту, общая ось дат, итог отдельной линией.
 * Серии и разрывы готовит сервер (`lines`); курсы не применяются, пропуски не дорисовываются.
 */
import { h } from "../dom.js";

const SLOTS = 8;
const W = 1000, H = 200, PAD = 10;
const hidden = new Set();
// Day the user picked, per currency (ISO): survives refreshes and filter redraws.
const picked = new Map();
const money = new Intl.NumberFormat("ru-RU", {maximumFractionDigits:2});
const compact = new Intl.NumberFormat("ru-RU", {notation:"compact", maximumFractionDigits:1});
const day = iso => new Date(iso+"T12:00:00Z").toLocaleDateString("ru-RU",
  {day:"numeric", month:"short", year:"numeric", timeZone:"UTC"});
const monthName = (iso, year) => new Date(iso+"T12:00:00Z").toLocaleDateString("ru-RU",
  {month:"short", ...(year ? {year:"2-digit"} : {}), timeZone:"UTC"}).replace(/\.| г\./g, "");

function svg(tag, props) {
  const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k, v] of Object.entries(props)) el.setAttribute(k, String(v));
  return el;
}

/** Метка ряда: цвет и форма, чтобы линии различались и без цвета. */
const mark = (slot, color) => {
  const el = h("i", {class:"fin-lines-mark", "data-slot":slot < 0 ? "total" : String(slot % SLOTS),
    "data-shape":slot < 0 ? "line" : String(slot % SLOTS), "aria-hidden":"true"});
  if (color) el.style.setProperty("--c", color);
  return el;
};

function niceTicks(lo, hi) {
  if (lo === hi) return [lo];
  const raw = (hi - lo) / 4, power = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 2.5, 5, 10].map(f => f*power).find(s => s >= raw);
  const out = [];
  for (let v = Math.floor(lo/step)*step; v < hi + step*(1-1e-9); v += step) out.push(Math.abs(v) < step*1e-9 ? 0 : v);
  return out;
}

function dateTicks(days) {
  const n = days.length;
  if (n <= 45) {
    const every = Math.max(1, Math.ceil(n/6));
    return days.map((iso, i) => [i, String(Number(iso.slice(8)))]).filter(([i]) => i % every === 0);
  }
  const starts = days.map((iso, i) => [i, iso]).filter(([i, iso]) => i === 0 || iso.endsWith("-01"));
  const every = Math.max(1, Math.ceil(starts.length/6));
  const kept = starts.filter((_, k) => k % every === 0);
  if (kept.length > 1 && kept[1][0] < n*.07) kept.splice(1, 1);
  return kept.map(([i, iso], k) => [i, monthName(iso, k === 0 || iso.slice(5, 7) === "01")]);
}

function chart(code, days, group, ctx = {}) {
  const n = days.length;
  const x = i => n > 1 ? W*i/(n-1) : W/2;
  const series = [
    ...group.lines.accounts.map((a, i) => ({key:a.account, name:a.account, slot:i, runs:a.runs, inTotal:a.in_total,
      color:a.color, off:Boolean(a.hidden), ref:a}))
      .filter(s => s.runs.length),
    ...(group.lines.total.length ? [{key:"\u0000total", name:"Итог", slot:-1, runs:group.lines.total, inTotal:true}] : []),
  ];
  const id = s => code+"\u0000"+s.key;
  // Account visibility lives on the server (any browser); the total's switch is local.
  const isOff = s => s.slot < 0 ? hidden.has(id(s)) : s.off;
  const valueAt = (s, d) => {
    for (const r of s.runs) if (d >= r.start && d < r.start + r.values.length) return [Number(r.values[d-r.start]), r.estimated];
    return null;
  };
  const figure = h("figure", {class:"fin-lines-chart", "aria-label":"Остатки счетов в "+code});
  const balance = h("span", {class:"fin-lines-total"});
  const displayedDay = h("time", {class:"fin-lines-day"});
  const head = h("div", {class:"fin-lines-head"},
    h("div", {class:"fin-lines-balance"}, balance, h("span", {class:"fin-lines-unit"}, code === USD ? "USD" : code)),
    displayedDay);
  const plot = h("div", {class:"fin-lines-plot", tabIndex:0, role:"slider", "aria-label":"Остатки в "+code+" по дням",
    "aria-valuemin":"1", "aria-valuemax":String(n)});
  const scale = h("div", {class:"fin-lines-scale", "aria-hidden":"true"});
  const ticks = h("div", {class:"fin-lines-ticks", "aria-hidden":"true"},
    ...dateTicks(days).map(([i, text], k) => {
      const t = h("small", {class:k % 2 ? "minor" : ""}, text);
      t.style.left = x(i)/W*100+"%";
      return t;
    }));
  const tip = h("div", {class:"fin-lines-tip", role:"status"});
  const legend = h("div", {class:"fin-lines-legend"});
  const carried = h("p", {class:"fin-note fin-lines-carried", role:"status"});
  let current = days.indexOf(picked.get(code));
  if (current < 0) {
    // No pick yet, or the picked day left the range: latest day with any value.
    current = days.length - 1;
    for (let d = n-1; d >= 0; d--) if (series.some(s => valueAt(s, d))) { current = d; break; }
  }

  function draw() {
    const shown = series.filter(s => !isOff(s));
    const values = shown.flatMap(s => s.runs.flatMap(r => r.values.map(Number)));
    let lo = Math.min(...values), hi = Math.max(...values);
    if (!values.length) lo = hi = 0;
    if (lo === hi) { lo -= Math.abs(lo)*.1 || 1; hi += Math.abs(hi)*.1 || 1; }
    const grid = niceTicks(lo, hi);
    lo = Math.min(lo, grid[0]); hi = Math.max(hi, grid.at(-1));
    const y = v => PAD + (H-2*PAD)*(hi-v)/(hi-lo);
    const graph = svg("svg", {viewBox:`0 0 ${W} ${H}`, preserveAspectRatio:"none", "aria-hidden":"true"});
    for (const v of grid) graph.append(svg("line", {x1:0, x2:W, y1:y(v), y2:y(v), class:v === 0 ? "zero" : "grid"}));
    const dots = [];
    for (const s of shown) {
      let previous = null;
      for (const r of s.runs) {
        // A run that continues the previous one (estimate flag changed) stays joined.
        const pts = r.values.map((v, k) => [x(r.start+k), y(Number(v))]);
        if (previous && previous.start + previous.values.length === r.start)
          pts.unshift([x(r.start-1), y(Number(previous.values.at(-1)))]);
        const d = pts.map(([px, py], k) => (k ? "L" : "M")+px.toFixed(2)+" "+py.toFixed(2)).join(" ")+(pts.length === 1 ? " h.1" : "");
        const path = svg("path", {d, class:"fin-lines-path"+(r.estimated ? " estimated" : "")+(s.inTotal ? "" : " outside"),
          "data-slot":s.slot < 0 ? "total" : String(s.slot % SLOTS), "vector-effect":"non-scaling-stroke"});
        if (s.color) path.style.setProperty("--c", s.color);  // CSSOM: атрибут style закрыт CSP
        graph.append(path);
        previous = r;
      }
      const dot = mark(s.slot, s.color);
      dot.classList.add("fin-lines-dot");
      dots.push([s, dot]);
    }
    const cursor = svg("line", {y1:0, y2:H, class:"cursor", "vector-effect":"non-scaling-stroke"});
    graph.append(cursor);
    plot.replaceChildren(graph, ...dots.map(([, dot]) => dot), tip);
    scale.replaceChildren(...grid.map(v => {
      const t = h("small", {}, compact.format(v));
      t.style.top = y(v)/H*100+"%";
      return t;
    }));
    function move(d, open) {
      current = Math.max(0, Math.min(n-1, d));
      cursor.setAttribute("x1", x(current)); cursor.setAttribute("x2", x(current));
      const rows = [];
      for (const [s, dot] of dots) {
        const point = valueAt(s, current);
        dot.hidden = !point;
        if (point) {
          dot.style.left = x(current)/W*100+"%";
          dot.style.top = y(point[0])/H*100+"%";
        }
        rows.push(h("div", {class:"fin-lines-row"+(s.slot < 0 ? " total" : "")}, mark(s.slot, s.color), h("span", {}, s.name),
          h("strong", {}, point ? (point[1] ? "≈ " : "")+money.format(point[0]) : "—")));
      }
      tip.replaceChildren(h("b", {}, day(days[current])), ...rows);
      tip.hidden = !open;
      tip.classList.toggle("left", x(current) > W/2);
      const total = series.find(s => s.slot < 0);
      const sum = total && valueAt(total, current);
      balance.textContent = sum ? (sum[1] ? "≈ " : "")+money.format(sum[0]) : "—";
      carried.textContent = sum && sum[1] ? carriedText(ctx.missing || [], days[current], code) : "";
      carried.hidden = !carried.textContent;
      displayedDay.dateTime = days[current];
      displayedDay.textContent = day(days[current]);
      plot.setAttribute("aria-valuenow", String(current+1));
      plot.setAttribute("aria-valuetext", day(days[current])+" · итог "+(sum ? (sum[1] ? "приблизительно " : "")+money.format(sum[0])+" "+code : "неизвестен"));
      for (const item of legend.querySelectorAll(".fin-lines-key")) {
        const s = series[Number(item.dataset.index)];
        const point = valueAt(s, current);
        item.querySelector("strong").textContent = point ? (point[1] ? "≈ " : "")+compact.format(point[0]) : "—";
      }
    }
    plot.move = move;
    move(current, !tip.hidden && tip.childNodes.length > 0);
  }

  const error = h("div", {class:"fin-warning", role:"alert"});
  const saving = async (path, body) => {
    error.textContent = "";
    try {
      await ctx.finance("/balances/"+path, {month:ctx.month, currency:code, rev:group.rev || 0, ...body});
    } catch (err) {
      error.textContent = err.message;
      return false;  // not saved: the caller restores the confirmed state
    }
    try { await ctx.reload(); } catch (err) { error.textContent = err.message; }
    return true;
  };
  const palette = getComputedStyle(document.body);
  legend.append(...series.map((s, i) => {
    const button = h("button", {type:"button", class:"fin-lines-key"+(s.slot < 0 ? " total" : ""), "data-index":String(i),
      "aria-pressed":String(!isOff(s)), title:s.inTotal ? s.name : s.name+" · вне итога"},
    mark(s.slot, s.color), h("span", {}, s.name+(s.inTotal || s.slot < 0 ? "" : " ∉")), h("strong", {}));
    // The report object keeps the pick, so a redraw before the server round trip ends does not undo it.
    const sync = () => { if (s.ref) s.ref.hidden = s.off; button.setAttribute("aria-pressed", String(!isOff(s))); draw(); };
    button.onclick = async () => {
      if (s.slot < 0) {
        if (hidden.has(id(s))) hidden.delete(id(s)); else hidden.add(id(s));
      } else {
        const before = s.off;
        s.off = !before;
        if (ctx.finance) {
          sync();
          if (!await saving("shown", {account:s.name, shown:!s.off})) { s.off = before; sync(); }
          return;
        }
      }
      sync();
    };
    if (s.slot < 0 || !ctx.finance) return button;
    const color = s.color || palette.getPropertyValue("--fin-s"+(s.slot % SLOTS)).trim();
    const pick = h("input", {type:"color", class:"fin-centres-color", "aria-label":"Цвет счёта "+s.name, value:color});
    const was = pick.value;
    pick.onchange = async () => { if (!await saving("color", {account:s.name, color:pick.value})) pick.value = was; };
    return h("span", {class:"fin-lines-keywrap"}, button, pick);
  }), error);
  const at = e => {
    const r = plot.getBoundingClientRect();
    return r.width ? Math.round((n-1)*(e.clientX-r.left)/r.width) : current;
  };
  // Hover only previews; a click, tap, drag or key press is the user's pick.
  const pick = d => { plot.move(d, true); picked.set(code, days[current]); };
  plot.onpointerdown = e => pick(at(e));
  plot.onpointermove = e => { if (e.buttons) pick(at(e)); else if (e.pointerType === "mouse") plot.move(at(e), true); };
  plot.onpointerleave = e => { if (e.pointerType === "mouse") tip.hidden = true; };
  plot.onblur = () => { tip.hidden = true; };
  plot.onkeydown = e => {
    const target = {Home:0, End:n-1, ArrowLeft:current-1, ArrowRight:current+1, ArrowDown:current-1, ArrowUp:current+1}[e.key];
    if (target != null) { e.preventDefault(); pick(target); }
    if (e.key === "Escape") tip.hidden = true;
  };
  tip.hidden = true;
  draw();
  figure.append(head, h("div", {class:"fin-lines-body"}, scale, plot), ticks, carried, legend);
  return figure;
}

let chosen = "";
const USD = "Общий $";
const rateFmt = new Intl.NumberFormat("ru-RU", {maximumSignificantDigits:6});
const stamp = v => v ? v.slice(8, 10)+"."+v.slice(5, 7)+"."+v.slice(0, 4)+" "+v.slice(11, 16)+" UTC" : "";

/** Runs of known values; a null day breaks the line, nothing is interpolated. */
function runsOf(values, carried = []) {
  const runs = [];
  values.forEach((v, i) => {
    if (v == null) return;
    const last = runs.at(-1), estimated = Boolean(carried[i]);
    if (last && last.start+last.values.length === i && last.estimated === estimated) last.values.push(v);
    else runs.push({start:i, values:[v], estimated});
  });
  return runs;
}

/** Accounts that entered this day's total without an actual balance: the last confirmed one, or zero when there never was any. */
function carriedText(missing, iso, code) {
  const items = missing.filter(m => !m.last_known || m.last_known < iso);
  return items.length ? "≈ "+items.map(m => (code === USD ? m.currency+" " : "")+"«"+m.account+"» — "+
    (m.last_known ? "остаток от "+day(m.last_known) : "данных нет, считается 0")).join("; ") : "";
}

/** Combined view: the same confirmed personal totals as the per-currency charts, in USD at today's rate. */
function usdPanel(report, days) {
  const usd = report.balances.usd;
  const box = h("div", {class:"fin-lines-usd"});
  const lines = Object.entries(usd.rates).map(([c, v]) => v.gap ? c+": "+v.reason :
    c+" → USD "+rateFmt.format(v.rate)+" · "+v.source+" · "+stamp(v.quoted_at)+(v.stale ? " · курс не обновился" : "")+(v.approximate ? " · приблизительно" : ""));
  const known = usd.totals.some(v => v != null);
  if (known) box.append(chart(USD, days, {lines:{accounts:[], total:runsOf(usd.totals, usd.carried)}}, {missing:usd.missing}));
  else {
    const first = Object.entries(usd.since || {}).map(([c, d]) => c+": "+(d ? day(d) : "остатка нет"));
    box.append(h("p", {class:"fin-note", role:"status"},
      "Общий итог пока не посчитать: нет дня, на который известны остатки сразу во всех валютах"+
      (usd.gaps.length ? " с курсом." : ".")+(first.length ? " Первый известный день — "+first.join("; ")+"." : "")));
  }
  box.append(h("p", {class:"fin-note"}, "Итог в USD по сегодняшнему курсу; для прошлых дат он приблизительный, истории курсов нет."),
    ...lines.map(t => h("small", {class:"fin-lines-rate"}, t)));
  if (usd.gaps.length) box.append(h("div", {class:"fin-warning", role:"alert"},
    "Нет курса: "+usd.gaps.map(g => g.currency).join(", ")+". Линия разорвана, суммы не подставлены."));
  return box;
}

export function balanceLines(report, ctx = {}) {
  const {days = [], currencies = {}, usd} = report?.balances || {};
  const codes = Object.keys(currencies).filter(code => currencies[code].lines &&
    [...currencies[code].lines.accounts.flatMap(a => a.runs), ...currencies[code].lines.total].length);
  const root = h("section", {class:"fin-card fin-lines", "aria-label":"Остатки счетов"});
  const title = h("h2", {}, "Баланс по счетам");
  if (!codes.length) {
    root.append(title, h("p", {class:"fin-note"}, "Остатков пока нет."));
    return root;
  }
  const names = usd ? [...codes, USD] : codes;  // вкладка есть всегда; без общего дня она объясняет причину
  const context = {...ctx, month:(report.balances.today || "").slice(0, 7)};
  if (!names.includes(chosen)) chosen = codes[0];
  // Per-currency charts are never mixed; the combined USD view is a separate, labelled switch.
  const switcher = h("div", {class:"fin-lines-codes", role:"group", "aria-label":"Валюта графика"});
  const toolbar = h("header", {class:"fin-balance-header"}, title, names.length > 1 ? switcher : null);
  const show = () => {
    for (const b of switcher.children) b.setAttribute("aria-pressed", String(b.textContent === chosen));
    root.replaceChildren(toolbar, chosen === USD ? usdPanel(report, days) : chart(chosen, days, currencies[chosen],
      {...context, missing:(usd?.missing || []).filter(m => m.currency === chosen)}));
  };
  switcher.append(...names.map(code => h("button", {type:"button", onclick:() => { chosen = code; show(); }}, code)));
  show();
  return root;
}
