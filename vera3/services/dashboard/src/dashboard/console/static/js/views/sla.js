/** Скорость захвата: вывод заголовком и один график — доля по дням против цели. */
import { api } from "../api.js";
import { columns } from "../charts.js";
import { h } from "../dom.js";
import { duration } from "../format.js";
import { daySla, overviewData } from "../store.js";
import { liveView } from "../view.js";

function dayLabel(iso) {
  return new Date(`${iso}Z`).toLocaleDateString("ru-RU", { day: "numeric", month: "short", timeZone: "UTC" });
}

function lead(day, week) {
  if (day.share_pct === null) return h("header", { class: "lead small" }, h("h1", {}, "За сутки нет задач для расчёта"));
  const share = day.share_pct;
  const ok = share >= day.target_pct;
  const title = `${share}% задач за сутки взяты в работу не позже ${day.target_s}\u00a0с после создания`;
  const waits = week.claimed
    ? `Ожидание исполнителя за неделю: медиана — ${duration(week.median_s)}, у 95% задач — не дольше ${duration(week.p95_s)}.`
    : "За неделю захватов не было.";
  const goal = `Цель — ${day.target_pct}% задач за ${day.target_s}\u00a0с`;
  const line = `${goal}: ${ok ? "выполнена" : "не выполнена"}. ${waits}`;
  return h("header", { class: "lead small" }, h("h1", { class: ok ? "" : "tone-serious" }, title), h("p", {}, line));
}

function daysFinding(days, target) {
  const measured = days.filter((d) => d.total);
  const hit = measured.filter((d) => (100 * d.within) / d.total >= target).length;
  return measured.length ? `Цель выполнена в ${hit} из ${measured.length} дней` : "Пока нечего считать";
}

export function slaView(root) {
  return liveView(root, async () => {
    const [overview, day, week] = await Promise.all([overviewData(), daySla(), api.sla(7)]);
    return { overview, day, week };
  },
    ({ overview, day, week }) => {
      const days = overview.sla_days;
      const shares = days.map((d) => (d.total ? Math.round((1000 * d.within) / d.total) / 10 : 0));
      return [h("div", { class: "page" }, lead(day, week),
        h("section", {}, h("h2", {}, daysFinding(days, day.target_pct)),
          columns({
            caption: `Доля задач, взятых за ${day.target_s} секунд, по дням UTC`,
            labels: days.map((d) => `${dayLabel(d.day)}: ${d.within} из ${d.total}`),
            tick: (i) => (i % 3 === 0 ? dayLabel(days[i].day) : null),
            series: [{ label: `взято за ${day.target_s} с`, color: "var(--s1)", values: shares }],
            max: 100, format: (v) => `${v}%`, height: 200,
            reference: { value: day.target_pct, label: `цель ${day.target_pct}%` },
          })))];
    });
}
