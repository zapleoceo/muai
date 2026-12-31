/** Нагрузка хоста по времени. Обновляет стол раз в минуту, независимо от потока задач. */
import { api, h } from "../kit.js";
import { lines, sparkline } from "../charts.js";

const PERIODS = [["hour", "Час"], ["day", "Сутки"], ["week", "Неделя"]];
const BLUE = "var(--s1)";
const ORANGE = "var(--s3)";
const number = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 1 });
const clock = new Intl.DateTimeFormat("ru-RU", { hour: "2-digit", minute: "2-digit" });
const date = new Intl.DateTimeFormat("ru-RU", { day: "2-digit", month: "2-digit" });
const moment = new Intl.DateTimeFormat("ru-RU", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
const percent = value => number.format(value) + "%";
const gib = bytes => number.format(bytes / 2 ** 30);
const level = bytes => bytes >= 2 ** 20 ? 2 : bytes >= 1024 ? 1 : 0;
const speed = bytes => number.format(bytes / 1024 ** level(bytes)) + " " + ["Б/с", "КиБ/с", "МиБ/с"][level(bytes)];
const mean = values => values.reduce((sum, value) => sum + value, 0) / values.length;
const part = (used, total) => percent(Math.round(100 * used / total));
const share = (used, total) => part(used, total) + " · " + gib(used) + " из " + gib(total) + " ГиБ";

/** Ряд: ключ истории, подпись, цвет, текущее значение из снимка и короткое значение для строки, если оно другое. */
const CHARTS = [
  { title: "Процессор", series: [
    ["cpu", "Среднее", BLUE, c => percent(Math.round(mean(c.cores)))],
    ["core", "Самое занятое ядро", ORANGE, c => percent(Math.round(Math.max(...c.cores)))]] },
  { title: "Память", series: [["ram", "Занято", BLUE, c => share(c.ram_used, c.ram_total), c => part(c.ram_used, c.ram_total)]] },
  { title: "Диск", speed: true, series: [
    ["read", "Чтение", BLUE, c => speed(c.read_bps)], ["write", "Запись", ORANGE, c => speed(c.write_bps)]] },
  { title: "Сеть", speed: true, series: [
    ["rx", "Вход", BLUE, c => speed(c.rx_bps)], ["tx", "Выход", ORANGE, c => speed(c.tx_bps)]] },
  { title: "Место на диске", series: [["disk", "Занято", BLUE, c => share(c.disk_used, c.disk_total), c => part(c.disk_used, c.disk_total)]] },
];

/** Верх шкалы скоростей: круглое число в своей единице. */
function speedTop(values) {
  const peak = Math.max(1024, ...values);
  const unit = 1024 ** level(peak);
  const power = 10 ** Math.floor(Math.log10(peak / unit));
  return Math.ceil(peak / unit / power) * power * unit;
}

/** Строка плитки: название, маленький график и текущее значение. По нажатию под ней открывается полный график. */
function panel({ title, speed: isSpeed, series }) {
  const plot = lines(title);
  const mark = color => {
    const key = h("i");
    key.style.background = color;
    return key;
  };
  const several = series.length > 1;
  const short = series.map(([, label]) => h("b", several ? { title: label } : {}));
  const now = series.map(() => h("b"));
  const mini = h("span", { class: "load-mini" });
  const root = h("details", { class: "load-row", name: "server-load" },
    h("summary", {}, h("h3", {}, title), mini,
      h("span", { class: "load-now" }, ...series.map(([, , color], i) => h("span", {}, several && mark(color), short[i])))),
    h("div", { class: "legend" }, ...series.map(([, label, color], i) => h("span", {}, several && mark(color), label, now[i]))),
    plot.root);
  function set({ counters, history }, period) {
    series.forEach(([, , , current, brief = current], i) => {
      now[i].textContent = counters ? current(counters) : "—";
      short[i].textContent = counters ? brief(counters) : "—";
    });
    const rows = series.map(([key, label, color]) => ({ label, color, values: history.series[key] }));
    const max = isSpeed ? speedTop(rows.flatMap(row => row.values)) : 100;
    mini.replaceChildren(sparkline(rows, max));
    plot.set({
      start: history.start, step: history.step, series: rows, max,
      axis: isSpeed ? value => value ? speed(value).replace("/с", "") : "0" : percent,
      format: isSpeed ? speed : percent,
      tick: at => (period === "week" ? date : clock).format(at),
      head: at => moment.format(at),
    });
  }
  return { root, set };
}

export function serverLoad(visible) {
  const note = h("small", { role: "status" });
  const panels = CHARTS.map(panel);
  const buttons = PERIODS.map(([id, label]) => h("button", { type: "button", "aria-pressed": String(id === "day"),
    onclick: () => select(id) }, label));
  const root = h("section", { class: "server-load", hidden: true, "aria-label": "Нагрузка сервера" },
    h("header", {}, h("h2", {}, "Нагрузка сервера"),
      h("div", { class: "gantt-period", role: "group", "aria-label": "Период нагрузки" }, ...buttons)),
    note, ...panels.map(item => item.root));
  let period = "day";
  let request = 0;
  let available;
  let loading;

  function select(id) {
    period = id;
    buttons.forEach((button, i) => button.setAttribute("aria-pressed", String(PERIODS[i][0] === id)));
    refresh();
  }

  async function refresh() {
    if (!visible() || available === false || loading === period) return;
    const asked = period;
    const current = ++request;
    loading = asked;
    try {
      const result = await api("server-load?period=" + asked, undefined, { ms: 5000 });
      if (current !== request) return;
      available = result.enabled;
      root.hidden = !available;
      if (!available) return;
      panels.forEach(item => item.set(result, asked));
      note.textContent = result.counters ? "" : "Нет свежих данных";
    } catch {
      if (current === request) note.textContent = "Нет связи";
    } finally {
      if (current === request) loading = null;
    }
  }
  return { root, refresh };
}
