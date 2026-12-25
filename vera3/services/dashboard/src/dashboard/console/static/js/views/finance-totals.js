/**
 * Общий баланс: все валюты на одном графике. Шкала одна — изменение остатка в процентах от начала периода,
 * потому что сами суммы отличаются на порядки. Под графиком только изменение; остатки стоят в «Текущем балансе», подсказке и таблице.
 */
import { h } from "../dom.js";
import { SLOTS, carriedOn, carriedText, clipRuns, dateTicks, day, mark, money, niceTicks, runPath, shortDay,
  svg, valueAt } from "./finance-chart-kit.js";
import { visible } from "./finance-period.js";

const W = 1000, H = 200, PAD = 10;
const MIN_SPAN = 2;  // проценты: копеечное движение не растягивается на всю высоту
const SMALL = .01;  // доля всех денег, меньше которой линия валюты по умолчанию выключена
const MAIN = ["VND", "USD", "UAH", "EUR"];
const choice = new Map();  // валюта → показана ли; без выбора решает её доля
let picked = "";  // выбранный день; пусто — последний

const percentFmt = new Intl.NumberFormat("ru-RU", {maximumFractionDigits:1, signDisplay:"exceptZero"});
const percentBig = new Intl.NumberFormat("ru-RU", {notation:"compact", maximumFractionDigits:1, signDisplay:"exceptZero"});
const percent = v => (Math.abs(v) < 10000 ? percentFmt : percentBig).format(v)+" %";
const rateFmt = new Intl.NumberFormat("ru-RU", {maximumSignificantDigits:6});
const stamp = v => v ? v.slice(8, 10)+"."+v.slice(5, 7)+"."+v.slice(0, 4)+" "+v.slice(11, 16)+" UTC" : "";
const approx = point => (point[1] ? "≈ " : "")+money.format(point[0]);

/** Итоги валют. Валюта, у которой нет ни одного подтверждённого остатка, остаётся без линии: перенесённый ноль — не данные. */
export function currencySeries(currencies) {
  const codes = Object.keys(currencies).filter(c => currencies[c].lines?.accounts.some(a => a.in_total));
  const rest = codes.filter(c => !MAIN.includes(c)).sort();
  return [...MAIN.filter(c => codes.includes(c)), ...rest].map(code => {
    const {accounts, total} = currencies[code].lines;
    const confirmed = accounts.some(a => a.in_total && a.runs.some(r => !r.estimated));
    return {code, slot:MAIN.includes(code) ? MAIN.indexOf(code) : MAIN.length + rest.indexOf(code), runs:confirmed ? total : []};
  });
}

/**
 * Проценты от первого ненулевого остатка периода, делитель — его модуль: рост линии всегда значит «денег стало больше»,
 * и для долга тоже. Дни с нулём до этого остатка не рисуются: от нуля процента нет. Весь период ноль — ровная линия.
 */
export function indexed(runs) {
  let base = null, start = -1;
  for (const r of runs) {
    const k = r.values.findIndex(v => Number(v) !== 0);
    if (k >= 0) { base = Number(r.values[k]); start = r.start + k; break; }
  }
  if (base === null) return {base:0, start:runs[0]?.start ?? -1, runs:runs.map(r => ({...r, values:r.values.map(() => 0)}))};
  return {base, start, runs:clipRuns(runs, start, Infinity).map(r => ({...r, start:r.start+start,
    values:r.values.map(v => (Number(v)-base)/Math.abs(base)*100)}))};
}

/** Валюты, которых и в начале периода, и в конце меньше 1 % всех денег: проценты от мелочи сплющивают остальные линии. */
export function smallOnes(series, usd) {
  const sized = series.filter(s => s.runs.length).map(s => {
    const last = Number(s.runs.at(-1).values.at(-1)), most = Math.max(Math.abs(s.change.base), Math.abs(last));
    const rate = s.code === "USD" ? 1 : usd?.rates?.[s.code]?.rate;
    return {code:s.code, size:most && (rate ? most*Number(rate) : Infinity)};  // без курса доли не знаем, линия остаётся
  });
  const all = sized.reduce((sum, s) => sum+(s.size === Infinity ? 0 : s.size), 0);
  const small = sized.filter(s => s.size < all*SMALL || s.size === 0).map(s => s.code);
  return new Set(small.length < sized.length ? small : []);
}

function plural(n, one, few, many) {
  const d = n % 10, t = n % 100;
  return n+" "+(d === 1 && t !== 11 ? one : d >= 2 && d <= 4 && (t < 12 || t > 14) ? few : many);
}

/** Почему сумма неполная или приблизительная: одной строкой, счета перечислены в таблице. */
export function totalNotes(usd, d, days) {
  if (!usd) return ["Общая сумма недоступна."];
  const notes = [];
  if (usd.gaps.length) notes.push("Нет курса: "+usd.gaps.map(g => g.currency).join(", ")+". Общая сумма не посчитана.");
  else if (usd.totals[d] == null) {
    const late = Object.entries(usd.since || {}).filter(([, since]) => !since || since > days[d])
      .map(([code, since]) => code+(since ? " с "+shortDay(since) : " нет"));
    notes.push("Суммы за этот день нет: известны не все остатки"+(late.length ? " ("+late.join(", ")+")" : "")+".");
  }
  for (const [code, r] of Object.entries(usd.rates)) if (r.stale && !r.gap) notes.push("Курс "+code+" старый: от "+stamp(r.quoted_at)+".");
  if (usd.totals[d] != null) {
    if (d < days.length-1) notes.push("Сумма за прошлый день, но по последнему курсу.");
    const items = usd.carried?.[d] ? carriedOn(usd.missing || [], days[d]) : [];
    const old = items.filter(m => m.last_known).length, never = items.length-old;
    if (old) notes.push("≈ "+plural(old, "счёт", "счёта", "счетов")+" с последним известным остатком.");
    if (never) notes.push("≈ "+plural(never, "счёт", "счёта", "счетов")+" без данных, считается 0.");
  }
  return notes;
}

export function totalsChart(report, period) {
  const {days, currencies, usd} = report.balances;
  const all = currencySeries(currencies);
  const view = visible(period, days, all.flatMap(s => s.runs));
  if (!view) {
    const known = all.flatMap(s => s.runs), first = Math.min(...known.map(r => r.start));
    return h("p", {class:"fin-note", role:"status"}, known.length ?
      "За этот период остатков нет. Первый известный день: "+day(days[first]) : "Подтверждённых остатков пока нет.");
  }
  const {a, b} = view, n = b-a+1, span = days.slice(a, b+1);
  const x = i => W*i/(n-1);
  const series = all.map(s => {
    const runs = clipRuns(s.runs, a, b);
    return {...s, runs, change:indexed(runs), ever:s.runs.length > 0};
  });
  if (!series.some(s => s.runs.reduce((sum, r) => sum+r.values.length, 0) > 1)) {
    const longer = all.some(s => s.runs.some(r => r.start < a || r.start+r.values.length-1 > b));
    return h("p", {class:"fin-note", role:"status"}, (n === 1 ? "За этот период остатки известны только за "+day(span[0])+" " : "")+
      (longer ? "Для графика выберите период длиннее." : "График появится, когда остатки будут хотя бы за два дня."));
  }
  const small = smallOnes(series, usd);
  const isShown = s => s.runs.length > 0 && (choice.get(s.code) ?? !small.has(s.code));
  const changeAt = (s, d) => valueAt(s.change.runs, d)?.[0] ?? null;

  const shownDay = h("time", {class:"fin-lines-day"});
  const plot = h("div", {class:"fin-lines-plot", tabIndex:0, role:"slider", "aria-label":"Остатки по дням, все валюты",
    "aria-valuemin":"1", "aria-valuemax":String(n)});
  const scale = h("div", {class:"fin-lines-scale", "aria-hidden":"true"});
  const ends = h("div", {class:"fin-totals-ends", "aria-hidden":"true"});
  const tip = h("div", {class:"fin-lines-tip fin-totals-tip"});
  const legend = h("div", {class:"fin-totals-legend", role:"group", "aria-label":"Валюты на графике"});
  tip.hidden = true;
  let current = span.indexOf(picked);
  if (current < 0) current = n-1;

  const keys = series.filter(s => s.ever).map(s => {
    const change = h("small", {});
    const key = h("button", {type:"button", class:"fin-totals-key", "data-key":s.code, disabled:!s.runs.length,
      onclick:() => { choice.set(s.code, !isShown(s)); draw(); }}, h("span", {}, mark(s.slot), s.code), change);
    return {s, key, change};
  });
  legend.append(...keys.map(k => k.key));

  /** Подпись изменения: от какого дня считается, если не от начала графика. */
  function changeText(s, d) {
    if (!s.runs.length) return "нет данных за период";
    if (s.change.base && small.has(s.code) && !isShown(s)) return "меньше 1 % всех денег";
    const v = changeAt(s, d);
    if (v === null) return valueAt(s.runs, d) ? "ноль, процента нет" : "остаток неизвестен";
    if (!s.change.base) return "без изменений";
    return percent(v)+(s.change.start > 0 ? " с "+shortDay(span[s.change.start])+(valueAt(s.runs, s.change.start-1) ? ", до этого 0" : "") : "");
  }

  function draw() {
    const shown = series.filter(isShown);
    const values = shown.flatMap(s => s.change.runs.flatMap(r => r.values));
    let lo = Math.min(0, ...values), hi = Math.max(0, ...values);
    if (hi-lo < MIN_SPAN) { const add = (MIN_SPAN-(hi-lo))/2; lo -= add; hi += add; }
    const grid = niceTicks(lo, hi);
    lo = Math.min(lo, grid[0]); hi = Math.max(hi, grid.at(-1));
    const y = v => PAD + (H-2*PAD)*(hi-v)/(hi-lo);
    const graph = svg("svg", {viewBox:`0 0 ${W} ${H}`, preserveAspectRatio:"none", "aria-hidden":"true"});
    for (const v of grid) graph.append(svg("line", {x1:0, x2:W, y1:y(v), y2:y(v), class:v === 0 ? "zero" : "grid"}));
    const cursor = svg("line", {y1:0, y2:H, class:"cursor", "vector-effect":"non-scaling-stroke"});
    graph.append(cursor);
    const dots = shown.map(s => {
      let previous = null;
      for (const r of s.change.runs) {
        const lone = r.values.length === 1 && !(previous && previous.start+previous.values.length === r.start);
        graph.append(svg("path", {d:runPath(r, previous, x, y), "data-slot":s.slot % SLOTS,
          class:"fin-lines-path"+(r.estimated ? " estimated" : "")+(lone ? " lone" : "")}));
        previous = r;
      }
      const dot = mark(s.slot);
      dot.classList.add("fin-lines-dot");
      return [s, dot];
    });
    plot.replaceChildren(graph, ...dots.map(([, dot]) => dot), tip);
    scale.replaceChildren(...grid.map(v => {
      const t = h("small", {}, percent(v));
      t.style.top = y(v)/H*100+"%";
      return t;
    }));
    // Подпись у конца линии ставится, только если не налезает на соседнюю; остальные называет легенда.
    const placed = [];
    ends.replaceChildren(...shown.flatMap(s => {
      const v = changeAt(s, n-1);
      if (v === null) return [];
      const top = y(v)/H*100;
      if (placed.some(p => Math.abs(p-top) < 11)) return [];
      placed.push(top);
      const t = h("small", {}, s.code);
      t.style.top = top+"%";
      return [t];
    }));
    /** Наведение мышью меняет только сам график: подписи линий не прыгают и держат выбранный день. */
    plot.move = (d, open, preview = false) => {
      d = Math.max(0, Math.min(n-1, d));
      cursor.setAttribute("x1", x(d)); cursor.setAttribute("x2", x(d));
      for (const [s, dot] of dots) {
        const v = changeAt(s, d);
        dot.hidden = v === null;
        if (v !== null) { dot.style.left = x(d)/W*100+"%"; dot.style.top = y(v)/H*100+"%"; }
      }
      const iso = span[d], sum = usd?.totals[a+d];
      const sumText = sum == null ? "—" : approx([Number(sum), usd.carried?.[a+d]]);
      tip.replaceChildren(h("b", {}, day(iso)), ...shown.map(s => {
        const point = valueAt(s.runs, d), v = changeAt(s, d);
        return h("div", {class:"fin-lines-row"}, mark(s.slot), h("strong", {}, (point ? approx(point) : "—")+" "+s.code),
          h("span", {}, v === null ? "" : percent(v)));
      }), h("div", {class:"fin-lines-row total"}, h("span", {}, "Всего"), h("strong", {}, sumText+" USD")),
        ...totalNotes(usd, a+d, days).map(t => h("p", {class:"fin-note"}, t)));
      tip.hidden = !open;
      tip.classList.toggle("left", x(d) > W/2);
      if (preview) return;
      current = d;
      shownDay.dateTime = iso; shownDay.textContent = day(iso);
      for (const {s, key, change} of keys) {
        change.textContent = changeText(s, d);
        key.setAttribute("aria-pressed", String(isShown(s)));
      }
      plot.setAttribute("aria-valuenow", String(d+1));
      plot.setAttribute("aria-valuetext", day(iso)+". Всего "+sumText+" USD. "+shown.map(s => {
        const point = valueAt(s.runs, d);
        return s.code+" "+(point ? approx(point)+", " : "")+changeText(s, d);
      }).join("; "));
    };
    plot.move(current, !tip.hidden);
  }

  const at = e => {
    const r = plot.getBoundingClientRect();
    return r.width ? Math.round((n-1)*(e.clientX-r.left)/r.width) : current;
  };
  const pick = d => { plot.move(d, true); picked = current === n-1 ? "" : span[current]; };
  plot.onpointerdown = e => pick(at(e));
  plot.onpointermove = e => { if (e.buttons) pick(at(e)); else if (e.pointerType === "mouse") plot.move(at(e), true, true); };
  plot.onpointerleave = e => { if (e.pointerType === "mouse") plot.move(current, false); };
  plot.onblur = () => { tip.hidden = true; };
  plot.onkeydown = e => {
    const target = {Home:0, End:n-1, ArrowLeft:current-1, ArrowRight:current+1, ArrowDown:current-1, ArrowUp:current+1}[e.key];
    if (target != null) { e.preventDefault(); pick(target); }
    if (e.key === "Escape") tip.hidden = true;
  };
  draw();

  const reach = [view.late ? "с "+shortDay(span[0]) : "", view.early ? "по "+shortDay(span[n-1]) : ""].filter(Boolean).join(" ");
  const unknown = series.filter(s => !s.ever).map(s => s.code);
  const debt = series.some(s => s.runs.length && s.change.base < 0);
  return h("figure", {class:"fin-lines-chart", "aria-label":"Общий баланс по валютам"},
    h("div", {class:"fin-totals-caption"}, h("small", {}, "Изменение остатка от начала периода на ", shownDay),
      reach ? h("small", {class:"fin-totals-reach", role:"status"}, "Данные есть только "+reach+" · "+plural(n, "день", "дня", "дней")) : null),
    h("div", {class:"fin-lines-body fin-totals-body"}, scale, plot, ends), dateTicks(span, i => x(i)/W), legend,
    unknown.length ? h("p", {class:"fin-note"}, "Без подтверждённого остатка: "+unknown.join(", ")) : null,
    debt ? h("p", {class:"fin-note"}, "Остаток с минусом — долг: линия идёт вверх, когда он уменьшается.") : null);
}

/** Те же числа таблицей, курсы пересчёта и счета, вошедшие в сумму без свежего остатка. */
export function totalsTable(report, period) {
  const {days, currencies, usd} = report.balances;
  const all = currencySeries(currencies).filter(s => s.runs.length);
  const view = visible(period, days, all.flatMap(s => s.runs));
  const box = h("div", {class:"fin-totals-details"});
  if (view) {
    const body = [];
    for (let d = view.b; d >= view.a; d--) body.push(h("tr", {}, h("th", {scope:"row"}, day(days[d])),
      ...all.map(s => { const p = valueAt(s.runs, d); return h("td", {}, p ? approx(p) : "—"); }),
      h("td", {}, usd?.totals[d] == null ? "—" : approx([Number(usd.totals[d]), usd.carried?.[d]]))));
    box.append(h("div", {class:"fin-totals-scroll", tabIndex:0, role:"region", "aria-label":"Остатки по дням таблицей"},
      h("table", {}, h("thead", {}, h("tr", {}, h("th", {scope:"col"}, "День"),
        ...all.map(s => h("th", {scope:"col"}, s.code)), h("th", {scope:"col"}, "Всего, USD"))), h("tbody", {}, ...body))));
  }
  for (const [code, r] of Object.entries(usd?.rates || {})) if (code !== usd.currency) box.append(h("small", {class:"fin-lines-rate"}, r.gap ? code+": "+r.reason :
    code+" → USD "+rateFmt.format(r.rate)+" · "+r.source+" · "+stamp(r.quoted_at)+(r.stale ? " · курс не обновился" : "")+(r.approximate ? " · приблизительно" : "")));
  const carried = carriedText(carriedOn(usd?.missing || [], days.at(-1)), true);
  if (carried) box.append(h("p", {class:"fin-note fin-lines-carried"}, "Сегодня в сумме: "+carried));
  return box;
}
