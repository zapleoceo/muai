import { api, box, button, fill, h, sub, tool } from "../kit.js";
import { accountingSection } from "./office-accounting.js";
import { ganttChart, volumeChart } from "./office-telemetry-charts.js";

const fmt = new Intl.NumberFormat("ru-RU");
const count = n => fmt.format(n || 0);
const local = new Intl.DateTimeFormat("ru-RU", {day:"numeric", month:"short", hour:"2-digit", minute:"2-digit", second:"2-digit"});
const INBOX = [["waiting","Ждут разбора"],["review","Разбираются"],["owner","Нужен ответ"],["answered","Ответ получен"]];
const TASKS = [["waiting","Без взятия"],["working","В работе"],["reserved","Выданы, не начаты"],["blocked","Блокеры"],["owner","Ждут владельца"],
  ["answered","Ответ получен"],["paused","На паузе"],["deferred","Отложены до срока"]];
const PRIORITIES = [["0","Срочные"],["1","Высокий"],["2","Обычные"],["3","Пауза (приоритет)"]];
const PERIODS = [["24h","24 ч"],["7d","7 дней"],["30d","30 дней"]];

function stats(group, rows) {
  return h("dl", {class:"od-states"}, ...rows.map(([id,label])=>box("od-stat-row",
    h("dt", {}, label), h("dd", {"data-state":id}, count(group[id])))));
}

function periodMetrics(m, type) {
  const row = m[type];
  const delta = row.delta === null ? "—" : row.delta > 0 ? "+" + count(row.delta)
    : row.delta < 0 ? "−" + count(-row.delta) : "0";
  const cover = m.coverage === "none" ? "Нет сохранённых замеров"
    : m.coverage === "single" ? "Один замер: " + local.format(new Date(m.first))
    : (m.coverage === "partial" ? "Неполное покрытие · " : "Замеры · ")
      + local.format(new Date(m.first)) + " — " + local.format(new Date(m.last))
      + (m.gaps ? " · пропусков: " + count(m.gaps) : "");
  const flow = n => (m.flow_limited ? "≥" : "") + count(n);
  const metrics = type === "inbox"
    ? [["Поступило", flow(row.arrived)], ["Закрыто", "—"]]
    : [["Создано", flow(row.created)], ["Завершено", flow(row.done)], ["Отменено", flow(row.cancelled)]];
  return box("od-period-summary", h("h3", {}, "Изменение очереди"),
    h("strong", {"data-period-delta":type, class:"od-period-delta"}, delta),
    sub(cover), h("dl", {class:"od-states"}, ...metrics.map(([label, value])=>box("od-stat-row",
        h("dt", {}, label), h("dd", {}, value)))),
    type === "inbox" ? sub("Для закрытий входящих нет отдельной отметки в журнале.") : null);
}

function pane(title, group, keys, chart, period) {
  return h("section", {class:"od-card od-flow"}, box("od-chart-main", h("h2", {}, title), chart),
    h("aside", {class:"od-side","aria-label":title+" сейчас"}, sub("Состояние сейчас"),
      h("strong", {class:"od-big","data-total":title}, count(group.total)),
      stats(group.states,keys), period));
}

function priorityPane(group, period) {
  return box("od-side", sub("Состояние сейчас"),
    h("strong", {class:"od-big","data-total":"Задачи"}, count(group.total)),
    stats(group.states, TASKS.filter(([id])=>id!=="reserved" || group.states.reserved)), h("h3", {}, "Приоритеты отдельно от статусов"),
    stats(group.priorities, PRIORITIES.map(([id,label])=>[id,id+" · "+label])),
    group.priorities.unknown ? sub("Неизвестный приоритет · "+count(group.priorities.unknown)) : null, period);
}

function questions(rows) {
  const total = rows.reduce((a,r)=>a+r.open,0);
  const pending = rows.reduce((a,r)=>a+r.answered,0);
  return h("section", {class:"od-card od-question-card"},
    box("od-section-title", h("h2", {}, "Вопросы к вам"),
      h("span", {class:"od-tag"}, count(total)+" ждут ответа · "+count(pending)+" ждут продолжения")),
    rows.length ? h("table", {class:"od-table"}, h("thead", {}, h("tr", {},
      ...["Кто задал","Без ответа","Ответ получен"].map(label=>h("th", {scope:"col"}, label)))),
    h("tbody", {}, ...rows.map(r=>h("tr", {}, h("th", {scope:"row"}, r.agent),
      h("td", {}, count(r.open)), h("td", {}, count(r.answered)))))) : sub("Нет открытых или ожидающих продолжения вопросов."),
    h("p", {class:"od-footnote"}, "Автор берётся из записи вопроса. Старые вопросы без автора показаны отдельно."));
}

export function telemetryView(root) {
  let period = "24h", run = 0;
  const body = box("od-body");
  const accounting = accountingSection(() => period);
  const stamp = h("p", {class:"od-meta",role:"status"});
  const refreshButton = tool("Обновить дашборд", "refresh", refresh);
  const periodControls = PERIODS.map(([id,label]) => button(label, () => {period=id; refresh(); accounting.load();}));
  fill(root, box("page od-page", box("od-hero",
    box("od-head", sub("ОФИС / НАБЛЮДЕНИЕ"), h("h1", {}, "Дашборд Офиса"), stamp),
    box("od-controls", h("div", {class:"od-periods",role:"group","aria-label":"Период"}, ...periodControls),
      refreshButton)), body, accounting.node));

  async function refresh() {
    const mine = ++run;
    refreshButton.disabled = true;
    stamp.textContent = "Читаем фактические события…";
    periodControls.forEach((b,i) => b.setAttribute("aria-pressed", String(PERIODS[i][0] === period)));
    try {
      const d = await api("office/telemetry?period="+period);
      if (mine !== run) return;
      stamp.textContent = "Замер " + local.format(new Date(d.now)) + " · " + local.resolvedOptions().timeZone;
      fill(body,
        pane("Входящие", d.current.inbox, INBOX, volumeChart(d,"inbox"), periodMetrics(d.period_metrics,"inbox")),
        h("section", {class:"od-card od-flow"}, box("od-chart-main", h("h2", {}, "Задачи"), volumeChart(d,"tasks")),
          priorityPane(d.current.tasks, periodMetrics(d.period_metrics,"tasks"))),
        d.flow_truncated ? h("p", {class:"od-notice",role:"status"}, "Не весь поток поместился в выборку. Выберите меньший период.") : null,
        h("section", {class:"od-card od-gantt-card"}, box("od-section-title", h("h2", {}, "Гант исполнителей"),
          h("span", {class:"od-tag"}, "Владение и работа отдельно")),
          ganttChart(d), h("p", {class:"od-footnote"},
            "Владение — карточка закреплена за исполнителем, внутри могут быть простои. Работа — от записанного начала до "
            + "записанного конца запуска: внутри модель и инструменты, это не чистое время модели. Пересечения запусков одного "
            + "исполнителя считаются один раз. Если границы не записаны, виден только интервал от постановки до получения "
            + "результата: в него входит очередь, и работой он не считается. Запрос к модели отмечен моментом отправки: "
            + "начало ответа не записано. Время ответа складывается по всем запросам, в том числе параллельным.",
            d.leases.gaps ? " Пропуски в журнале владения: "+count(d.leases.gaps)+". Они не дорисованы." : "",
            d.work.missing_starts ? " Запусков без записи о начале: "+count(d.work.missing_starts)+". Они не показаны." : "",
            d.work.truncated ? " Запусков слишком много: показаны последние, время неполное." : "")),
        questions(d.current.questions));
    } catch {
      if (mine !== run) return;
      stamp.textContent = "Данные временно недоступны";
      fill(body, box("od-card od-empty", h("p", {}, "Не удалось получить наблюдения Офиса."),
        button("Повторить", refresh)));
    } finally {
      if (mine === run) refreshButton.disabled = false;
    }
  }

  refresh();
  return { refresh };
}
