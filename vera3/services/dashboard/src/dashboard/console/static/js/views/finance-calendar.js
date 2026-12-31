/**
 * Календарь: по дням потраченное и полученное, ждущее в «На разбор» и то, что впереди.
 * Все числа и прогнозы приходят с сервера (`/calendar/month`); экран ничего не проводит.
 */
import { h } from "../dom.js";
import { icon } from "../kit.js";
import { preserve } from "../preserve.js";
import { historyRow } from "./finance-row.js";

const digits = new Intl.NumberFormat("ru-RU", {maximumFractionDigits:8});
const whole = new Intl.NumberFormat("ru-RU", {maximumFractionDigits:0});
const longDay = new Intl.DateTimeFormat("ru-RU", {weekday:"long", day:"numeric", month:"long", timeZone:"UTC"});
const longMonth = new Intl.DateTimeFormat("ru-RU", {month:"long", year:"numeric", timeZone:"UTC"});
const utc = iso => new Date(iso + "T12:00:00Z");
const date = iso => iso.split("-").reverse().join(".");
const note = (text, cls = "") => h("p", {class:"fin-note" + cls}, text);
const button = (label, onclick, cls = "ghost", attrs = {}) => h("button", {type:"button", onclick, class:cls, ...attrs}, label);
const DOUBT = "Под вопросом, в итоги не входит";
const SIGN = {in:"+", out:"−"}, TONE = {in:"fin-plus", out:"fin-minus"};
const capital = text => text[0].toUpperCase() + text.slice(1);

function plural(n, one, few, many) {
  const d = n % 10, t = n % 100;
  return n + " " + (d === 1 && t !== 11 ? one : d >= 2 && d <= 4 && (t < 12 || t > 14) ? few : many);
}

export function shift(month, by) {
  const [year, number] = month.split("-").map(Number);
  return new Date(Date.UTC(year, number - 1 + by, 1)).toISOString().slice(0, 7);
}

/** Сумма для клетки: до десяти тысяч целиком, дальше коротко. */
function short(value) {
  const v = Math.abs(Number(value));
  if (v > 0 && v < 1) return "<1";
  return v < 1e4 ? whole.format(v) : v < 1e6 ? whole.format(v / 1e3) + "к" : digits.format(Math.round(v / 1e5) / 10) + "м";
}

const exact = sums => Object.entries(sums.by).map(([code, v]) => digits.format(v) + " " + code).join(", ");
const some = sums => Object.keys(sums.by).length > 0;
/** Одна сумма примерно в USD; валюта без курса названа рядом. */
const rough = sums => [sums.usd == null ? "" : whole.format(sums.usd) + " USD", ...sums.unpriced.map(c => digits.format(sums.by[c]) + " " + c)]
  .filter(Boolean).join(" + ");

function amountOf(e) {
  if (e.amount == null) return "сумма неизвестна";
  const range = e.min != null && e.max != null && Number(e.min) !== Number(e.max);
  const signed = v => SIGN[e.direction] + digits.format(v);
  return (range ? "от " + signed(e.min) + " до " + signed(e.max) : (e.estimate ? "≈ " : "") + signed(e.amount)) + " " + e.currency;
}

/**
 * @param {object} ctx finance, rowActions (действия строк истории), add(kind), edit(row), plan(entry), today
 * Возвращает узел с методом `reload()`: перечитать месяц без сброса выбранного дня.
 */
export function financeCalendar(ctx) {
  const root = h("div", {class:"fin-month-view"});
  const state = {open:"", month:ctx.today.slice(0, 7), day:""};
  let data = null, error = "", run = 0;

  async function load() {
    const seq = ++run;
    error = "";
    try {
      const answer = await ctx.finance("/calendar/month?" + new URLSearchParams({month:state.month}));
      if (seq !== run) return;
      data = answer;
    } catch (err) {
      if (seq !== run) return;
      error = err.message;
    }
    preserve(root, draw);
  }
  function turn(month) {
    Object.assign(state, {month, day:"", open:""});
    draw();
    load();
  }
  root.reload = load;

  function cell(d) {
    const {fact, expected} = d, ahead = d.awaited > 0, today = data.today;
    const label = [capital(longDay.format(utc(d.day))),
      some(fact.out) ? "списано " + exact(fact.out) : "", some(fact.in) ? "поступило " + exact(fact.in) : "",
      d.review ? "на разборе " + d.review : "", ahead ? "ожидается " + d.awaited : ""].filter(Boolean).join(" · ");
    const sums = ["out", "in"].filter(side => some(fact[side])).map(side => h("span", {class:"fin-cell-sum " + TONE[side]},
      SIGN[side] + (fact[side].usd == null ? "…" : short(fact[side].usd))));
    const plans = ["out", "in"].filter(side => some(expected[side])).map(side => h("span", {class:"fin-cell-plan"},
      SIGN[side] + (expected[side].usd == null ? "…" : short(expected[side].usd))));
    if (ahead && !plans.length) plans.push(h("span", {class:"fin-cell-plan"}, "?"));
    const content = [h("span", {class:"fin-cell-day"}, String(Number(d.day.slice(-2)))), ...sums, ...plans,
      d.review ? h("span", {class:"fin-cell-review"}, String(d.review)) : null];
    return h("button", {type:"button", class:"fin-cell" + (d.day > today ? " ahead" : ""), onclick:() => {
      state.day = state.day === d.day ? "" : d.day;
      state.open = "";
      preserve(root, draw);
      if (state.day) root.querySelector(".fin-day-panel").scrollIntoView({block:"nearest"});
    }, "aria-label":label, title:label, "data-key":"day:" + d.day, "aria-pressed":String(state.day === d.day),
    "aria-current":d.day === today ? "date" : null}, ...content);
  }

  function expectedLine(e) {
    const late = e.status !== "expected", daily = Boolean(e.window_day);
    const status = e.status === "overdue" ? "срок прошёл, оплата не отмечена" : e.status === "missed" ? "ждали к этому дню, операции пока не видно" : "";
    return h("li", {class:"fin-ahead" + (late ? " late" : "") + (e.estimate ? " guess" : ""), "data-key":e.key},
      h("time", {dateTime:e.day}, !daily && e.window_end ? date(e.window_start || e.day).slice(0, 5) + "–" + date(e.window_end).slice(0, 5) : date(e.day).slice(0, 5)),
      h("div", {class:"fin-label"}, h("strong", {}, e.title), h("small", {}, e.kind + (daily ? " · доля окна за день" : "") + (status ? " · " + status : "")), h("small", {}, e.basis + (daily ? " Окно " + date(e.window_start) + "–" + date(e.window_end) + ". Показана доля выбранного дня." : "")),
        e.record ? button("Открыть запись", () => ctx.edit(e.record), "ghost", {"aria-label":"Открыть: " + e.title}) :
          e.kind === "Регулярный платёж" ? button("Создать ежемесячный план", () => ctx.plan(e), "ghost", {"aria-label":"Создать ежемесячный план: " + e.title}) : null),
      h("strong", {class:"fin-value " + (e.amount == null ? "" : TONE[e.direction])}, amountOf(e)));
  }
  const ahead = (name, items) => items.length ? h("div", {class:"fin-ahead-group"}, h("h3", {}, name),
    h("ul", {class:"bare"}, ...items.map(expectedLine))) : null;

  function dayPanel() {
    const rows = data.rows.filter(r => r.movement_day === state.day), d = data.days.find(x => x.day === state.day);
    const entries = d.entries || data.expected.filter(e => e.day === state.day), sure = entries.filter(e => !e.unconfirmed);
    const part = (name, wanted, hint, include = () => true) => {
      const found = rows.filter(r => r.state === wanted && include(r));
      return found.length ? h("div", {class:"fin-day-part", "data-state":wanted}, h("h3", {}, name + " · " + found.length), hint ? note(hint) : null,
        h("div", {class:"fin-ledger-day"}, ...found.flatMap(r => historyRow(r, actions, state)))) : null;
    };
    return h("section", {class:"fin-card fin-day-panel", "aria-label":"Выбранный день"},
      h("header", {class:"fin-panel-header"}, h("h2", {}, capital(longDay.format(utc(state.day)))),
        button("К списку «Впереди»", () => { state.day = ""; preserve(root, draw); })),
      some(d.fact.out) || some(d.fact.in) ? h("p", {class:"fin-day-sums"},
        some(d.fact.out) ? h("span", {class:"fin-minus"}, "− " + exact(d.fact.out)) : null,
        some(d.fact.in) ? h("span", {class:"fin-plus"}, "+ " + exact(d.fact.in)) : null) : null,
      part("Доходы и расходы", "fact", "", r => !["payable", "receivable", "refund"].includes(r.kind)),
      part("Возвраты покупок", "fact", "В денежном потоке показаны отдельно от доходов.", r => r.kind === "refund"),
      part("Расчёты по долгам", "fact", "Здесь показано погашение долга. Срок возврата не подтверждает дату выдачи займа.", r => ["payable", "receivable"].includes(r.kind)),
      part("На разбор", "review", "Ещё не подтверждены и в суммы дня не входят."),
      part("Переводы и справочные", "other", "Свои переводы, пополнения депозита, удержания, чужие счета и вторые строки уже посчитанных покупок. В потраченное и полученное не входят."),
      ahead("Ожидается", sure), ahead(DOUBT, entries.filter(e => e.unconfirmed)),
      rows.length || entries.length ? null : note("В этот день операций и ожидаемых платежей нет."));
  }

  function aheadPanel() {
    const sure = data.expected.filter(e => !e.unconfirmed);
    const late = sure.filter(e => e.status !== "expected"), rest = sure.filter(e => e.status === "expected");
    const here = rest.filter(e => e.day.startsWith(data.month)), next = rest.filter(e => !e.day.startsWith(data.month));
    return h("section", {class:"fin-card fin-day-panel", "aria-label":"Впереди"},
      h("header", {class:"fin-panel-header"}, h("h2", {}, "Впереди"),
        h("div", {class:"fin-month-add"}, button("Запланировать", () => ctx.add("bill"), "plain"),
          button("Я должен", () => ctx.add("payable"), "plain"), button("Мне должны", () => ctx.add("receivable"), "plain"))),
      ahead("Просрочено", late), ahead("В этом месяце", here), ahead("В следующем месяце", next),
      ahead(DOUBT, data.expected.filter(e => e.unconfirmed)),
      data.expected.length ? note("Прогноз ничего не списывает и не попадает в журнал. В списке «Впереди» сумма относится ко всему указанному окну. В днях — доля за выбранный день.") :
        note(data.month < data.today.slice(0, 7) ? "За прошедший месяц неоплаченных планов нет." : "Регулярных платежей, планов и долгов со сроком не найдено."));
  }

  function total(name, sums, side, cls = "") {
    const single = Object.keys(sums.by).length === 1 || sums.usd == null;  // одна валюта: точная сумма, пересчёт ни к чему
    return h("div", {class:"fin-tile " + cls}, h("span", {}, name),
      h("strong", {class:some(sums) ? TONE[side] : ""}, !some(sums) ? "0" : single ? exact(sums) : "≈ " + rough(sums)),
      some(sums) && !single ? h("small", {}, exact(sums)) : null);
  }

  /** Действия строк те же, что в истории, но после них перечитывается и календарь. */
  const actions = {...ctx.rowActions, redraw:() => preserve(root, draw),
    decide:async (row, mine) => { await ctx.rowActions.decide(row, mine); await load(); },
    pair:async (row, two, same) => { await ctx.rowActions.pair(row, two, same); state.open = ""; await load(); },
    auto:async (path, body) => { await ctx.rowActions.auto(path, body); await load(); },
    classify:async (row, text, future) => { await ctx.rowActions.classify(row, text, future); state.open = ""; await load(); }};

  function draw() {
    const current = (data?.today || ctx.today).slice(0, 7);
    const head = h("header", {class:"fin-month-head"},
      button(icon("next", 16), () => turn(shift(state.month, -1)), "plain fin-month-back", {"aria-label":"Предыдущий месяц"}),
      h("h2", {"aria-live":"polite"}, capital(longMonth.format(utc(state.month + "-01")).replace(/ г\.$/, ""))),
      button(icon("next", 16), () => turn(shift(state.month, 1)), "plain", {"aria-label":"Следующий месяц"}),
      state.month === current ? null : button("Сегодня", () => turn(current)));
    if (!data || data.month !== state.month) {
      root.replaceChildren(head, error ? h("div", {class:"fin-warning", role:"alert"}, error, button("Повторить", () => { error = ""; draw(); load(); })) :
        note("Собираем операции месяца…"));
      return;
    }
    const {activity, review, expected} = data.totals;
    const reviewSums = [some(review.out) ? "− " + exact(review.out) : "", some(review.in) ? "+ " + exact(review.in) : ""].filter(Boolean);
    const tiles = h("div", {class:"fin-tiles fin-month-totals"}, total("Расходы", activity.expense, "out"), total("Доходы", activity.income, "in"),
      some(activity.refund) ? total("Возвраты покупок", activity.refund, "in") : null,
      some(activity.debt_in) ? total("Поступило по долгам", activity.debt_in, "in") : null,
      some(activity.debt_out) ? total("Выплачено по долгам", activity.debt_out, "out") : null,
      total("Ещё ждём списаний", expected.out, "out", "guess"), total("Ещё ждём поступлений", expected.in, "in", "guess"),
      review.count ? h("div", {class:"fin-tile review"}, h("span", {}, "На разборе"), h("strong", {}, plural(review.count, "операция", "операции", "операций")),
        reviewSums.length ? h("small", {}, reviewSums.join("; ")) : null) : null);
    const first = (utc(data.days[0].day).getUTCDay() + 6) % 7;
    const grid = h("div", {class:"fin-month-grid", role:"group", "aria-label":"Дни месяца"},
      ...["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"].map(d => h("small", {"aria-hidden":"true"}, d)),
      ...Array.from({length:first}, () => h("span", {class:"fin-cell-empty"})), ...data.days.map(cell));
    root.replaceChildren(...[head, error ? h("div", {class:"fin-warning", role:"alert"}, error + " Показаны прежние данные.") : null, tiles,
      h("div", {class:"fin-month-layout"}, h("section", {class:"fin-month-main", "aria-label":"Календарь"}, grid,
        h("div", {class:"fin-month-keys"},
          h("span", {}, h("i", {class:"fin-cell-sum"}, "±"), "движение денег"),
          h("span", {}, h("i", {class:"fin-cell-review"}, "?"), "на разборе"),
          h("span", {}, h("i", {class:"fin-cell-plan"}, "±"), "ожидается")),
        note("В днях показано движение денег примерно в USD, включая возвраты и расчёты по долгам. Откройте день, чтобы увидеть точные суммы в каждой валюте.")),
      state.day ? dayPanel() : aheadPanel())].filter(Boolean));
  }

  draw();
  load();
  return root;
}
