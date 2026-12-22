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

const cents = new Intl.NumberFormat("ru-RU", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const fractions = new Intl.NumberFormat("ru-RU", { minimumFractionDigits: 2, maximumFractionDigits: 4 });

/** Доллары во всём пульте: от $1 — центы, меньше — до четырёх знаков, иначе мелкие расходы читаются как ноль. */
export function usd(value) {
  if (value === null || value === undefined || value === "") return "—";
  const n = Number(value);
  if (!Number.isFinite(n)) return "—";
  if (n > 0 && n < 0.0001) return "< 0,0001 $";
  return (Math.abs(n) >= 1 ? cents : fractions).format(n) + " $";
}

export const hoursLabel = (n) => n.toLocaleString("ru-RU", { maximumFractionDigits: 2 }) + `${NBSP}ч`;

/** Длительность без округления до целых часов: «1 ч 30 мин». */
export function spell(seconds) {
  if (seconds < 60) return `${Math.round(seconds)}${NBSP}с`;
  const minutes = Math.floor(seconds / 60) % 60;
  const hours = Math.floor(seconds / 3600);
  return [hours && `${hours}${NBSP}ч`, minutes && `${minutes}${NBSP}мин`].filter(Boolean).join(" ");
}
