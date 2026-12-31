/**
 * Вкладка «История», верх: общий баланс всех валют одним графиком, период, а по кнопке — счета каждой валюты.
 * Серии и разрывы готовит сервер (`lines`); пропуски не дорисовываются.
 */
import { h } from "../dom.js";
import { SLOTS, accountName, carriedOn, carriedText, clipRuns, compact, dateTicks, day, mark, money, moneyTickLabels, niceTicks, runPath, svg,
  valueAt as pointAt } from "./finance-chart-kit.js";
import { portfolio } from "./finance-portfolio.js";
import { periodBar, visible } from "./finance-period.js";
import { totalsChart, totalsTable } from "./finance-totals.js";
import { usdBalanceChart } from "./finance-total-summary.js";

const W = 1000, H = 200, PAD = 10;
const hidden = new Set();
// Day the user picked, per currency (ISO): survives refreshes and filter redraws.
const picked = new Map();

function chart(code, days, group, ctx = {}) {
  const n = days.length;
  const x = i => n > 1 ? W*i/(n-1) : W/2;
  const series = [
    ...group.lines.accounts.map((a, i) => ({key:a.account, name:a.label || accountName(a.account), slot:a.slot ?? i, runs:a.runs, inTotal:a.in_total,
      color:a.color, off:Boolean(a.hidden), ref:a.source || a}))
      .filter(s => s.runs.length),
    ...(group.lines.total.length ? [{key:"\u0000total", name:"Итог", slot:-1, runs:group.lines.total, inTotal:true}] : []),
  ];
  const scope = ctx.aggregate ? "all-usd" : code;
  const id = s => scope+"\u0000"+s.key;
  // Account visibility lives on the server (any browser); the total's switch is local.
  const isOff = s => !ctx.aggregate && (s.slot < 0 ? hidden.has(id(s)) : s.off);
  const valueAt = (s, d) => pointAt(s.runs, d);
  const figure = h("figure", {class:"fin-lines-chart", "aria-label":ctx.aggregate ? "Общий баланс в USD" : "Остатки счетов в "+code});
  const balance = h("span", {class:"fin-lines-total"});
  const displayedDay = h("time", {class:"fin-lines-day"});
  const head = h("div", {class:"fin-lines-head"},
    h("div", {class:"fin-lines-balance"}, balance, h("span", {class:"fin-lines-unit"}, code)),
    displayedDay);
  const plot = h("div", {class:"fin-lines-plot", tabIndex:0, role:"slider", "aria-label":ctx.aggregate ? "Общий баланс в USD по дням" : "Остатки в "+code+" по дням",
    "aria-valuemin":"1", "aria-valuemax":String(n)});
  const scale = h("div", {class:"fin-lines-scale fin-money-scale", "aria-hidden":"true"});
  const ticks = dateTicks(days, i => x(i)/W);
  const tip = h("div", {class:"fin-lines-tip", role:"status"});
  const legend = h("div", {class:"fin-lines-legend"});
  const carried = h("p", {class:ctx.aggregate ? "fin-note fin-lines-total-carried" : "fin-note fin-lines-carried", role:"status"});
  let current = days.indexOf(picked.get(scope));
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
    if (ctx.aggregate && shown.length === 1 && shown[0].slot < 0) {
      const fade = svg("linearGradient", {id:"fin-volume", x1:0, x2:0, y1:0, y2:1});
      fade.append(svg("stop", {offset:"0%", "stop-color":"var(--accent)", "stop-opacity":.24}),
        svg("stop", {offset:"100%", "stop-color":"var(--accent)", "stop-opacity":.015}));
      graph.append(fade);
      let prior = null;
      for (const run of shown[0].runs) {
        const start = prior && prior.start+prior.values.length === run.start ? run.start-1 : run.start;
        const area = runPath(run,prior,x,y)+" L"+x(run.start+run.values.length-1)+" "+H+" L"+x(start)+" "+H+" Z";
        graph.append(svg("path", {d:area, fill:"url(#fin-volume)"}));
        prior = run;
      }
    }
    const dots = [];
    for (const s of shown) {
      let previous = null;
      for (const r of s.runs) {
        const d = runPath(r, previous, x, y);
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
    const labels = moneyTickLabels(grid);
    scale.replaceChildren(...grid.map((v, i) => {
      const t = h("small", {}, labels[i]);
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
          h("strong", {}, point ? (point[1] || ctx.aggregate ? "≈ " : "")+money.format(point[0]) : "—")));
      }
      tip.replaceChildren(h("b", {}, day(days[current])), ...rows,
        ...(ctx.notes?.(current) || []).map(t => h("p", {class:"fin-note"}, t)));
      tip.hidden = !open;
      tip.classList.toggle("left", x(current) > W/2);
      const total = series.find(s => s.slot < 0);
      const sum = total && valueAt(total, current);
      balance.textContent = sum ? (sum[1] || ctx.aggregate ? "≈ " : "")+money.format(sum[0]) : "—";
      carried.textContent = sum && sum[1] ? carriedText(carriedOn(ctx.missing || [], days[current]), Boolean(ctx.aggregate)) : "";
      carried.hidden = !carried.textContent;
      displayedDay.dateTime = days[current];
      displayedDay.textContent = day(days[current]);
      plot.setAttribute("aria-valuenow", String(current+1));
      plot.setAttribute("aria-valuetext", day(days[current])+" · итог "+(sum ? (sum[1] || ctx.aggregate ? "приблизительно " : "")+money.format(sum[0])+" "+code : "неизвестен"));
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
  if (!ctx.aggregate) legend.append(...series.map((s, i) => {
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
          if (!await saving("shown", {account:s.key, shown:!s.off})) { s.off = before; sync(); }
          return;
        }
      }
      sync();
    };
    if (s.slot < 0 || !ctx.finance) return button;
    const color = s.color || palette.getPropertyValue("--fin-s"+(s.slot % SLOTS)).trim();
    const pick = h("input", {type:"color", class:"fin-centres-color", "aria-label":"Цвет счёта "+s.name, value:color});
    const was = pick.value;
    pick.onchange = async () => { if (!await saving("color", {account:s.key, color:pick.value})) pick.value = was; };
    return h("span", {class:"fin-lines-keywrap"}, button, pick);
  }), error);
  const at = e => {
    const r = plot.getBoundingClientRect();
    return r.width ? Math.round((n-1)*(e.clientX-r.left)/r.width) : current;
  };
  // Hover only previews; a click, tap, drag or key press is the user's pick.
  const pick = d => { plot.move(d, true); picked.set(scope, days[current]); };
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
  figure.append(head, h("div", {class:"fin-lines-body fin-money-body"}, scale, plot, ticks), carried);
  if (!ctx.aggregate) figure.append(legend);
  return figure;
}

let chosen = "";
let opened = "";
let compare = false;

/** Счета одной валюты за тот же период; ось обрезана по данным этой валюты. */
function accountCharts(report, period, ctx) {
  const {days, currencies, usd} = report.balances;
  const codes = Object.keys(currencies).filter(code => currencies[code].lines?.accounts.some(a => a.runs.length));
  const box = h("div", {class:"fin-lines-accounts"});
  if (!codes.length) return box;
  if (!codes.includes(chosen)) chosen = codes[0];
  const switcher = h("div", {class:"fin-lines-codes", role:"group", "aria-label":"Валюта счетов"});
  const show = () => {
    for (const b of switcher.children) b.setAttribute("aria-pressed", String(b.dataset.key === chosen));
    const group = currencies[chosen], {accounts, total} = group.lines;
    const view = visible(period, days, [...accounts.flatMap(a => a.runs), ...total]);
    if (!view || view.a === view.b) {
      box.replaceChildren(switcher, h("p", {class:"fin-note", role:"status"}, !view ? "За этот период остатков в "+chosen+" нет." : "График счёта появится, когда остатки будут хотя бы за два дня.")); return;
    }
    const cut = runs => clipRuns(runs, view.a, view.b);
    box.replaceChildren(switcher, chart(chosen, days.slice(view.a, view.b+1),
      {...group, lines:{accounts:accounts.map(a => ({...a, runs:cut(a.runs), source:a})), total:cut(total)}},
      {...ctx, month:(report.balances.today || "").slice(0, 7), missing:(usd?.missing || []).filter(m => m.currency === chosen)}));
  };
  switcher.append(...codes.map(code => h("button", {type:"button", "data-key":code, onclick:() => { chosen = code; show(); }}, code)));
  show();
  return box;
}

export function balanceLines(report, ctx = {}) {
  const {days = [], currencies = {}} = report?.balances || {};
  const root = h("section", {class:"fin-card fin-lines", "aria-label":"Остатки счетов"});
  const title = h("h2", {}, "Динамика баланса");
  if (ctx.now) root.append(ctx.now);
  if (ctx.centered) root.append(ctx.centered);
  const history = h("details", {class:"fin-history-detail", "data-key":"fin-balance-history",
    open:Boolean(ctx.historyState?.open)}, h("summary", {}, "Историческая детализация"));
  history.ontoggle = () => { if (ctx.historyState) ctx.historyState.open = history.open; };
  root.append(history);
  const connect = book => {
    if (ctx.centered) ctx.centered.onAccounts = roster => { if (root.isConnected) book.setRoster(roster); };
    return book;
  };
  if (!Object.values(currencies).some(c => c.lines && [...c.lines.accounts.flatMap(a => a.runs), ...c.lines.total].length)) {
    history.append(connect(portfolio(report, () => {}, ctx.centered?.accountRoster)).list,
      h("p", {class:"fin-note"}, "Остатков пока нет."));
    return root;
  }
  const main = h("div", {class:"fin-totals"}), extra = h("div", {class:"fin-totals-extra"});
  const book = connect(portfolio(report, () => {
    compare = false;
    comparison.setAttribute("aria-pressed", "false");
    redrawMain();
  }, ctx.centered?.accountRoster));
  function redrawMain() {
    const period = bar.period();
    main.replaceChildren(compare ? totalsChart(report, period) : usdBalanceChart(report, period, chart, book.selected()),
      book.movement(period));
  }
  const bar = periodBar(days.at(-1), () => { redrawMain(); showExtra(); });
  const comparison = h("button", {type:"button", class:"plain", "aria-pressed":String(compare), onclick:() => {
    compare = !compare; comparison.setAttribute("aria-pressed", String(compare)); redrawMain();
  }}, "Изменение валют, %");
  const more = h("div", {class:"fin-totals-more"}, comparison, ...[["accounts", "По счетам"], ["table", "Таблица и курсы"]].map(([id, text]) =>
    h("button", {type:"button", class:"plain", "data-key":id, onclick:() => { opened = opened === id ? "" : id; showExtra(); }}, text)));
  function showExtra() {
    const active = opened;
    for (const b of more.querySelectorAll("[data-key]")) b.setAttribute("aria-expanded", String(b.dataset.key === active));
    extra.replaceChildren(...(active === "accounts" ? [accountCharts(report, bar.period(), ctx)] :
      active === "table" ? [totalsTable(report, bar.period())] : []));
  }
  redrawMain();
  showExtra();
  const panel = h("div", {class:"fin-trend"}, h("header", {class:"fin-balance-header"}, title, bar.group),
    bar.range, main, more);
  history.append(h("div", {class:"fin-portfolio"}, panel, book.list), extra);
  return root;
}
