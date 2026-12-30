import { box, h, stamp, sub } from "../kit.js";
import { utcMs } from "../format.js";

const periods = { "5h": "5 часов", week: "Неделя", month: "Месяц" };

export function meters(windows = [], details = false) {
  const result = box("bs-meters");
  for (const [key, label] of Object.entries(periods)) {
    const w = windows?.find(item => item.window === key);
    const used = w?.percent_used;
    if (!Number.isFinite(used) || used < 0 || used > 100 ||
        (w.resets_at && utcMs(w.resets_at) <= Date.now()) || ["stale", "unavailable"].includes(w.state)) continue;
    const left = Math.round((100 - used) * 10) / 10;
    const summary = label + " · использовано " + used + "% · осталось " + left + "%";
    const ring = h("span", { class: "bs-ring", "aria-hidden": "true" }, left + "%");
    ring.style.setProperty("--left", left + "%");
    result.append(box("bs-meter", box("bs-track", h("b", {}, label),
      h("progress", { max: 100, value: used, "aria-label": summary }),
      sub((details ? "Использовано " : "Исп. ") + used + "%"), details && w.resets_at && sub("Сброс · " + stamp(w.resets_at)),
      details && w.measured_at && sub("Замер · " + stamp(w.measured_at))),
      box("bs-balance", ring, sub("осталось"))));
  }
  return result.childElementCount ? result : sub("Нет свежих данных о лимитах");
}
