/** Сервер отдаёт наивный UTC: без зоны браузер прочитал бы его как местное время. */
export function parseUtc(value) {
  return new Date(/[zZ]|[+-]\d\d:\d\d$/.test(value) ? value : `${value}Z`);
}

export function when(value) {
  if (!value) return "—";
  return parseUtc(value).toLocaleString("ru-RU", {
    day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit",
  });
}

// Неразрывный пробел: число и единица не расходятся по строкам («2» / «ч»).
const NBSP = "\u00a0";

export function duration(seconds) {
  if (seconds === null || seconds === undefined) return "—";
  if (seconds < 60) return `${Math.round(seconds)}${NBSP}с`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}${NBSP}мин`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}${NBSP}ч`;
  return `${Math.floor(seconds / 86400)}${NBSP}дн`;
}
