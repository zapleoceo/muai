/** Под графиком: текущий баланс, каждый счёт с остатком и источником данных, источники без счёта и подключения. */
import { h } from "../dom.js";
import { bybitPanel } from "./finance-bybit.js";
import { accountName } from "./finance-chart-kit.js";
import { monoPanel } from "./finance-mono.js";
import { totalNotes } from "./finance-totals.js";

const digits = new Intl.NumberFormat("ru-RU", {maximumFractionDigits:8});
const cents = new Intl.NumberFormat("ru-RU", {maximumFractionDigits:2});
const money = (value, code) => digits.format(value) + " " + code;
const day = iso => iso.split("-").reverse().join(".");
const note = (text, cls = "") => h("p", {class:"fin-note" + cls}, text);
const MAIN = ["VND", "USD", "UAH", "EUR"];
const PANELS = {Mono:".fin-mono", Bybit:".fin-bybit"};
const moment = value => new Date(typeof value === "number" ? value * 1000 : value).valueOf();
const order = codes => [...MAIN.filter(c => codes.includes(c)), ...codes.filter(c => !MAIN.includes(c)).sort()];

function stamp(value) {
  const date = new Date(moment(value));
  return !value || Number.isNaN(date.valueOf()) ? "" : date.toLocaleString("ru-RU",
    {timeZone:"Asia/Ho_Chi_Minh", day:"numeric", month:"short", hour:"2-digit", minute:"2-digit"});
}

/** Последний подтверждённый остаток счёта: он же входит в итог. Без него показывается оценка, если она есть. */
export function latest(account, days) {
  const known = account.values.findLastIndex((v, i) => v != null && !account.estimated?.[i]);
  const at = known >= 0 ? known : account.values.findLastIndex(v => v != null);
  return at < 0 ? null : {value:account.values[at], day:days[at], estimated:known < 0,
    anchored:known >= 0 && account.anchors.includes(days[at])};
}

function count(n, one, few, many) {
  const d = n % 10, t = n % 100;
  return n + " " + (d === 1 && t !== 11 ? one : d >= 2 && d <= 4 && (t < 12 || t > 14) ? few : many);
}

/** Ноль и неизвестный остаток стоят под свёрнутой строкой; ошибка чтения названа и на ней. */
const empty = point => !point || Number(point.value) === 0;

function origin(source) {
  if (source.connection) return "Прямое подключение · " + source.connection;
  const from = [source.typed ? "Остаток записан вручную" : "", ...(source.origins || []).filter(o => o !== "Вручную")].filter(Boolean);
  return from.length ? from.join(" · ") : source.origins?.length ? "Операции внесены вручную" : "Нет подключения";
}

function updated(source, point) {
  if (source.connection) return source.contact ? "Обновлено " + stamp(source.contact) : "Связь не подтверждена";
  return [point ? "Остаток на " + day(point.day) : "Остаток неизвестен",
    source.last_operation ? "последняя операция " + day(source.last_operation) : ""].filter(Boolean).join(" · ");
}

function balanceForm({finance, account, code, group, today, done, close}) {
  const value = h("input", {inputMode:"decimal", required:true, placeholder:"Например, −1500", "aria-label":"Остаток " + account});
  const date = h("input", {type:"date", required:true, max:today, value:today, "aria-label":"Дата остатка"});
  const error = h("div", {class:"fin-warning", role:"alert"});
  const save = h("button", {type:"submit", class:"primary"}, "Сохранить остаток");
  return h("form", {class:"fin-account-form", autocomplete:"off", onsubmit:async ev => {
    ev.preventDefault();
    const balance = value.value.replace(/\s/g, "").replace(",", ".").replace("−", "-");
    if (!/^[-+]?\d+(\.\d+)?$/.test(balance)) { error.textContent = "Введите остаток числом."; return; }
    save.disabled = true;
    try {
      await finance("/balances/snapshot", {month:date.value.slice(0, 7), currency:code, rev:group.rev || 0, account, day:date.value, balance});
      await done();
    } catch (err) { error.textContent = err.message; save.disabled = false; }
  }}, value, date, save, h("button", {type:"button", class:"ghost", onclick:close}, "Отмена"),
  note("Остаток на конец дня. Доходы и расходы не изменятся."), error);
}

/** Источник без счёта: почта, чат, чеки. Последнее распознанное и то, что прочитать не вышло. */
function channel(c) {
  const gaps = [c.partial ? "месяц прочитан не полностью" : "", c.unfinished ? "обработка не завершена: " + c.unfinished : "",
    c.missing_amount ? "сумма не распознана: " + c.missing_amount : ""].filter(Boolean).join(", ");
  return h("li", {class:"fin-source-row", "data-key":"channel:" + c.source},
    h("div", {class:"fin-source-account"}, h("strong", {}, c.source)),
    h("div", {class:"fin-source-state"},
      note(c.latest ? "Последняя операция " + stamp(c.latest) : "За месяц операций нет"),
      gaps ? note(gaps[0].toUpperCase() + gaps.slice(1), " fin-row-warning") : null));
}

/**
 * @param {object} report ответ `/overview`
 * @param {object} ctx finance, state (что раскрыто), redraw, reload, refresh, coverage и сведения для подключений
 */
export function accountsPanel(report, ctx) {
  const {finance, state, redraw} = ctx;
  const {days, currencies, usd, today} = report.balances;
  const rows = report.connections.map(source => {
    const group = currencies[source.currency];
    const account = group?.accounts.find(a => a.account === source.account);
    return {source, group, account, point:account ? latest(account, days) : null};
  });
  const funded = rows.filter(r => !empty(r.point)), rest = rows.filter(r => empty(r.point));
  const codes = order([...new Set(rows.map(r => r.source.currency))]);

  const total = usd?.totals.at(-1);
  const tile = code => {
    const sum = currencies[code].totals.at(-1), carried = currencies[code].carried?.at(-1);
    return h("div", {class:"fin-tile", "data-key":"tile:" + code}, h("span", {}, code),
      h("strong", {}, sum == null ? "—" : (carried ? "≈ " : "") + digits.format(sum)));
  };
  const listed = codes.filter(code => currencies[code]);
  const idle = listed.filter(code => !Number(currencies[code].totals.at(-1)) && !funded.some(r => r.source.currency === code));
  const tiles = listed.filter(code => !idle.includes(code)).map(tile);
  const broken = idle.filter(code => rows.some(r => r.source.currency === code && r.source.error)).length;
  const folded = (name, title, content) => h("details", {class:"fin-coverage", "data-key":"fin-" + name}, h("summary", {}, title), content);
  const now = h("section", {class:"fin-card fin-now", "aria-label":"Текущий баланс"},
    h("header", {class:"fin-panel-header"}, h("h2", {}, "Текущий баланс"), h("small", {}, days.length ? "на " + day(days.at(-1)) : "")),
    h("div", {class:"fin-now-row"}, h("strong", {class:"fin-now-total"}, total == null ? "—" : "≈ " + cents.format(total) + " USD"),
      tiles.length ? h("div", {class:"fin-tiles"}, ...tiles) : null),
    idle.length ? folded("idle", "Ещё " + count(idle.length, "валюта", "валюты", "валют") + ": ноль или остаток неизвестен" +
      (broken ? " · с ошибкой чтения: " + broken : ""),
      h("div", {class:"fin-tiles"}, ...idle.map(tile))) : null,
    ...(total != null ? ["Все валюты вместе по последнему курсу.", ...totalNotes(usd, days.length - 1, days)] :
      usd?.gaps?.length ? ["Нет курса: " + usd.gaps.map(g => g.currency).join(", ") + ". Остатки по валютам могут быть оценочными.",
        ...totalNotes(usd, days.length - 1, days)] : totalNotes(usd, days.length - 1, days)).map(text => note(text)),
    usd?.missing?.some(a => !a.last_known) ? note("Счета без подтверждённого остатка не вносят сумму в этот приблизительный итог; их фактический остаток неизвестен.") : null);

  function row({source, group, account, point}) {
    const key = source.currency + ":" + source.account, open = state.balance === key;
    const outside = account?.excluded;
    const setup = PANELS[source.connection];
    return h("li", {class:"fin-source-row", "data-key":key},
      h("div", {class:"fin-source-account"}, h("strong", {}, accountName(source.account)), note(origin(source))),
      h("div", {class:"fin-source-balance"},
        h("strong", {class:Number(point?.value) < 0 ? "negative" : ""}, point ? (point.estimated ? "≈ " : "") + money(point.value, source.currency) : "— " + source.currency),
        point?.estimated || outside ? note([point?.estimated ? "оценка" : "", outside ? "не входит в итог" : ""].filter(Boolean).join(", ")) : null),
      h("div", {class:"fin-source-state"}, h("div", {}, note(updated(source, point)),
        source.error ? note(source.error, " fin-row-warning") : null),
        setup ? h("button", {type:"button", class:"ghost", "aria-label":"Настроить: " + accountName(source.account), onclick:() => configure(setup)}, "Настроить") :
          source.connection ? null : h("button", {type:"button", class:"ghost", "aria-expanded":String(open), "aria-label":"Указать остаток: " + accountName(source.account),
            onclick:() => { state.balance = open ? "" : key; redraw(); }}, "Указать остаток")),
      open && !source.connection ? balanceForm({finance, account:source.account, code:source.currency, group:group || {}, today,
        done:async () => { state.balance = ""; await ctx.reload(); }, close:() => { state.balance = ""; redraw(); }}) : null);
  }
  const list = found => h("ul", {class:"fin-source-list bare"},
    ...codes.flatMap(code => found.filter(r => r.source.currency === code).map(row)));
  const failed = rest.filter(r => r.source.error).length;
  const accounts = h("section", {class:"fin-card fin-accounts", "aria-label":"Счета"}, h("h2", {}, "Счета"),
    funded.length ? list(funded) : null,
    rest.length ? folded("rest", "Ещё " + count(rest.length, "счёт", "счёта", "счетов") + ": ноль или остаток неизвестен" +
      (failed ? " · с ошибкой чтения: " + failed : ""), list(rest)) : null,
    rows.length ? null : note("Подтверждённых счетов пока нет. Подключите банк ниже или укажите остаток в ручном журнале."));

  // Раскрытое подключение и набранный в нём ключ переживают перерисовку экрана.
  if (!state.panels || state.month !== ctx.month || state.bybit !== ctx.bybit) Object.assign(state, {month:ctx.month, bybit:ctx.bybit,
    panels:h("div", {class:"fin-links-setup"}, monoPanel({finance, month:ctx.month, today:ctx.today, refresh:ctx.refresh}),
      bybitPanel({finance, month:ctx.month, status:ctx.bybit, refresh:ctx.refresh}))});
  const panels = state.panels;
  function configure(selector) {
    const panel = panels.querySelector(selector);
    if (!panel.open) panel.querySelector("summary").click();
    panel.scrollIntoView({block:"nearest"});
    panel.querySelector("summary").focus({preventScroll:true});
  }
  const letters = ctx.coverage?.length ? h("ul", {class:"fin-source-list bare"}, ...ctx.coverage.map(channel)) :
    note(ctx.coverage ? "Почта и чеки не подключены: разрешённые ящики задаёт защищённая настройка сервера." : ctx.sourceError || "Проверяем почту и чеки…");
  const others = h("section", {class:"fin-card fin-links", "aria-label":"Источники и подключения"},
    h("h2", {}, "Почта, чеки и подключения"),
    note("Источники без своего счёта: из них приходят операции в «На разбор»."), letters,
    report.coverage.length ? h("details", {class:"fin-coverage"}, h("summary", {}, "Насколько полны данные"),
      ...report.coverage.map(c => h("div", {class:"fin-block"}, h("strong", {}, c.source), note(c.status)))) : null,
    h("div", {class:"fin-links-month"}, h("h3", {}, "Подключить или настроить банк"),
      h("label", {}, "Месяц выписок ", h("input", {type:"month", value:ctx.month, max:ctx.today.slice(0, 7), min:"2017-01",
        onchange:ev => { if (ev.target.value) ctx.setMonth(ev.target.value); }}))), panels);
  return [now, accounts, others];
}

