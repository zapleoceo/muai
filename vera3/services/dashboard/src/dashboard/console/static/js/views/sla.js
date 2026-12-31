/** Два SLA и общий охват задач Офиса по дням. */
import { api } from "../api.js";
import { columns } from "../charts.js";
import { h } from "../dom.js";
import { duration } from "../format.js";
import { daySla, overviewData } from "../store.js";
import { liveView } from "../view.js";

function dayLabel(iso) {
  return new Date(`${iso}Z`).toLocaleDateString("ru-RU", { day: "numeric", month: "short", timeZone: "UTC" });
}

function stage(name, metric, definition, missing) {
  const title = metric ? name + " · " + metric.target_s + " с" : name;
  const result = !metric ? "Нет данных" : !metric.total ? missing :
    metric.share_pct + "% в срок · " + metric.within + " из " + metric.total;
  return h("section", {class:"tile"}, h("h2", {}, title), h("strong", {}, result),
    h("p", {}, definition), metric?.pending_late > 0 && h("p", {class:"tone-serious"},
      "Срок истёк, подтверждения нет · " + metric.pending_late),
    metric?.closed_unconfirmed > 0 && h("p", {class:"muted"},
      "Уже выполнены без отметки о приёме разработчиком · " + metric.closed_unconfirmed));
}

function lead(day, week) {
  return h("div", {class:"stack"},
    h("h1", {}, "SLA за 24 часа"),
    stage("Входящие", day.inbox, "От получения сообщения до решения диспетчера. Цель — 95%.",
      "Нет входящих для расчёта"),
    stage("Разработка", day.development,
      "От готовности задания до первого подтверждённого приёма разработчиком. Без ожидания владельца и зависимостей. Цель — 90%.",
      "Нет готовых задач разработки для расчёта"),
    h("section", {}, h("h2", {}, "Все задачи Офиса"),
      h("p", {}, "Первый захват за сутки · " + day.claimed + " из " + day.total +
        ". Здесь учтены и простые поручения. Отсчёт от создания карточки."),
      week.claimed > 0 && h("p", {}, "Медиана за неделю · " + duration(week.median_s) +
        ". Для 95% задач с подтверждением — до " + duration(week.p95_s) + ".")));
}

export function slaView(root) {
  return liveView(root, async () => {
    const [overview, day, week] = await Promise.all([overviewData(), daySla(), api.sla(7)]);
    return { overview, day, week };
  },
    ({ overview, day, week }) => {
      const days = overview.sla_days;
      const shares = days.map((d) => (d.total ? Math.round((1000 * (d.claimed ?? 0)) / d.total) / 10 : 0));
      return [h("div", { class: "page" }, lead(day, week),
        h("section", {}, h("h2", {}, "Все задачи Офиса по дням"),
          columns({
            caption: "Доля принятых задач по дате создания, UTC",
            labels: days.map((d) => `${dayLabel(d.day)}: ${(d.claimed ?? 0)} из ${d.total}`),
            tick: (i) => (i % 3 === 0 ? dayLabel(days[i].day) : null),
            series: [{ label: "принято", color: "var(--s1)", values: shares }],
            max: 100, format: (v) => `${v}%`, height: 200,
          })))];
    }, { topics: ["tasks", "inbox"], pause: 15_000 });
}
