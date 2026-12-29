import { box, input, label, select } from "../kit.js";

export const TIMED_KINDS = [["hourly", "Каждый час"], ["daily", "Ежедневно"], ["workdays", "По будням"],
  ["weekly", "Еженедельно"], ["interval", "Через заданный интервал"], ["cron", "Cron"]];
const DAYS = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"];
const names = Object.fromEntries(TIMED_KINDS);
const TIME_FORMAT = { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" };

export function scheduleText(rule) {
  const kind = rule.trigger || rule.kind;
  const tz = rule.tz || "UTC+7";
  if (kind === "manual") return "Вручную";
  if (kind === "interval") return `Каждые ${rule.interval_minutes} мин`;
  if (kind === "cron") return `Cron ${rule.cron} · ${tz}`;
  if (kind === "hourly") return `Каждый час в :${rule.time.slice(-2)} · ${tz}`;
  return `${kind === "weekly" ? DAYS[rule.weekday ?? 0] : names[kind]} · ${rule.time} · ${tz}`;
}

export function scheduleTime(value, zone = "UTC+7") {
  if (!value) return "—";
  const date = new Date(value);
  const timeZone = zone === "UTC+7" ? "Asia/Ho_Chi_Minh" : zone;
  try {
    return date.toLocaleString("ru", { ...TIME_FORMAT, timeZone }) + " · " + zone;
  } catch (err) {
    if (!(err instanceof RangeError)) throw err;
    // A browser with older timezone data may not know a zone accepted by the server.
    return date.toLocaleString("ru", { ...TIME_FORMAT, timeZone: "UTC" }) + " · UTC";
  }
}

export function nextScheduleTime(rule) {
  return scheduleTime(rule.next, (rule.trigger || rule.kind) === "interval" ? "UTC" : rule.tz || "UTC+7");
}

export function scheduleFields(rule = {}) {
  const time = input("", { type: "time", value: rule.time || "09:00" });
  const weekday = select(DAYS.map((day, i) => [i, day]), rule.weekday ?? 0);
  const interval = input("", { type: "number", min: 1, step: 1, value: rule.interval_minutes ?? 1 });
  const cron = input("*/15 * * * *", { value: rule.cron || "", maxLength: 150 });
  const tz = input("По умолчанию UTC+7", { value: rule.tz && rule.tz !== "UTC+7" ? rule.tz : "", maxLength: 128 });
  const node = box("cols", label("День недели", weekday), label("Время", time),
    label("Интервал в минутах", interval), label("Пять полей cron", cron), label("Часовой пояс IANA", tz));
  function show(control, visible, required = false) {
    control.parentElement.hidden = control.disabled = !visible;
    control.required = visible && required;
  }
  return { node,
    sync(kind, timed) {
      node.hidden = !timed;
      show(time, timed && kind !== "interval" && kind !== "cron", true);
      show(weekday, timed && kind === "weekly");
      show(interval, timed && kind === "interval", true);
      show(cron, timed && kind === "cron", true);
      show(tz, timed);
    },
    values(kind, timed) {
      return {
        time: timed && kind !== "interval" && kind !== "cron" ? time.value : null,
        weekday: timed && kind === "weekly" ? Number(weekday.value) : null,
        interval_minutes: timed && kind === "interval" ? Number(interval.value) : null,
        cron: timed && kind === "cron" ? cron.value.trim() : null,
        tz: timed ? tz.value.trim() || null : null,
      };
    },
  };
}
