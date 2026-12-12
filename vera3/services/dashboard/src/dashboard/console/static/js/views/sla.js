/** SLA захвата: главная цифра за сутки и доля по дням против цели 90%. */
import { api } from "../api.js";
import { columns } from "../charts.js";
import { h } from "../dom.js";
import { duration } from "../format.js";
import { snapshot } from "../store.js";
import { liveView } from "../view.js";

function dayLabel(iso) {
  return new Date(`${iso}Z`).toLocaleDateString("ru-RU", { day: "numeric", month: "short" });
}

export function slaView(root) {
  return liveView(root, async () => ({ ...(await snapshot()), day: await api.sla(1), week: await api.sla(7) }),
    ({ overview, day, week }) => {
      const share = day.share_pct;
      const days = overview.sla_days;
      const shares = days.map((d) => (d.total ? Math.round((100 * d.within) / d.total) : 0));
      return [h("div", { class: "stack" },
        h("section", {},
          h("div", { class: `hero ${share === null ? "" : share >= day.target_pct ? "hit" : "miss"}` },
            h("b", {}, share === null ? "—" : `${share}%`),
            h("span", { class: "muted" }, `задач взяли в работу за ${day.target_s} секунд за последние сутки · цель ${day.target_pct}%`)),
          h("p", { class: "faint", style: "margin-top:8px" },
            `За неделю: ${week.share_pct === null ? "—" : Math.round(week.share_pct)}%, обычно задачу берут за ${duration(week.median_s)}, в худших случаях — за ${duration(week.p95_s)}.`)),
        h("section", { class: "card" },
          h("h2", {}, "Доля задач, взятых за 15 секунд, по дням"),
          h("p", { class: "faint" }, "Пунктир — цель 90%. Наведи на день, чтобы увидеть число задач."),
          columns({
            caption: "Доля задач, взятых за 15 секунд, по дням",
            labels: days.map((d) => `${dayLabel(d.day)}: ${d.within} из ${d.total}`),
            tick: (i) => (i % 3 === 0 ? dayLabel(days[i].day) : null),
            series: [{ label: "взято за 15 с", color: "var(--s1)", values: shares }],
            max: 100, format: (v) => `${Math.round(v)}%`, height: 200,
            reference: { value: day.target_pct, label: `цель ${day.target_pct}%` },
          })),
        h("p", { class: "faint" }, "Сейчас считается первый захват задачи; после перехода Офиса на новые оферы — момент принятия офера."))];
    });
}
