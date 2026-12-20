import { api, box, button, empty, errorPanel, h, input, label, modal, number, select, stamp, sub, usd } from "../kit.js";

const base = "studio/broker/";
const timeZone = new Intl.DateTimeFormat().resolvedOptions().timeZone;
const states = {
  ok: "Успешно", done: "Готово", failed: "Ошибка", error: "Ошибка",
  pending: "В очереди", running: "В работе", cancelled: "Отменён",
};
const state = value => states[value] || value || "—";
const duration = value => value == null ? "—" : number(value) + " мс";
const cost = value => value == null ? "—" : usd(value);
const info = (value, caption) => box("tile stack", sub(caption), h("strong", {}, value ?? "—"));
const pick = (caption, name, options) => {
  const el = select(options);
  el.name = name;
  return label(caption, el);
};
const field = (caption, name, type = "text") =>
  label(caption, input("", { name, type, maxLength: 120 }));

function filters(form) {
  const query = new URLSearchParams();
  for (const [name, value] of new FormData(form)) {
    const clean = String(value).trim();
    if (clean) query.set(name, clean);
  }
  return query;
}

function listView(root, { title, path, buildFilters, renderRow, nextField, cursor, actions, queue = false }) {
  let sequence = 0;
  const body = box("stack"), paging = box("row"), notice = h("p", { role: "status" });
  const controls = buildFilters();
  const form = h("form", { class: "bo-filters", hidden: !controls.length, onsubmit: event => {
    event.preventDefault();
    load();
  } }, ...controls,
    box("row wrap bo-filter-actions", h("button", { type: "submit" }, "Применить"),
      button("Сбросить", () => { form.reset(); load(); })));
  const heading = box("row between bo-heading", h("h1", {}, title),
    button("Обновить", () => load(), "plain", "refresh"));
  const strip = box("row bo-queue");
  root.replaceChildren(box("br pad stack", heading, strip, form, notice, body, paging));

  async function queueStatus() {
    try {
      const data = await api(base + "requests/queue");
      strip.replaceChildren(...[
        ["pending", "В очереди", data.by_status?.pending ?? 0],
        ["running", "В работе", data.by_status?.running ?? 0],
        ["failed", "Сбои за сутки", data.failed_24h ?? 0],
      ].map(([status, name, count]) => button(name + " · " + number(count), () => {
        form.elements.status.value = status;
        form.elements.type.value = "job";
        form.elements.range.value = status === "failed" ? "7d" : "all";
        form.elements.namedItem("from").value = "";
        form.elements.namedItem("to").value = "";
        load();
      })));
    } catch {
      strip.replaceChildren();
    }
  }
  if (queue) void queueStatus();

  async function load(token) {
    const request = ++sequence;
    const params = filters(form);
    if (queue && timeZone) params.set("tz", timeZone);
    const pageParams = new URLSearchParams(params);
    if (token != null) pageParams.set(cursor, token);
    notice.textContent = "Загрузка…";
    paging.replaceChildren();
    try {
      const data = await api(base + path + "?" + pageParams);
      if (request !== sequence) return;
      notice.textContent = "";
      const rows = data.items.map(renderRow);
      body.replaceChildren(...(rows.length ? rows : [empty("Нет записей по этим фильтрам.")]));
      if (token != null) paging.append(button("С начала", () => load()));
      if (data[nextField] != null) paging.append(button("Следующая страница", () => load(data[nextField])));
      if (actions) actions(heading, params, data);
    } catch (err) {
      if (request !== sequence) return;
      notice.textContent = "";
      body.replaceChildren(errorPanel(err, () => load(token)));
    }
  }
  load();
  return { refresh: ({ keepInput } = {}) => {
    if (keepInput) return;
    if (queue) void queueStatus();
    return load();
  } };
}

function requestRow(row) {
  const heading = row.request_id || row.ref;
  return h("button", { type: "button", class: "record bo-row", onclick: () => requestDetails(row.ref) },
    box("copy", h("b", {}, heading), sub([stamp(row.created_at), row.project, row.workflow].filter(Boolean).join(" · "))),
    box("copy", h("b", {}, row.model_served || row.model || row.provider || "—"),
      sub(row.capability || row.kind || "")),
    box("bo-metrics", h("b", {}, state(row.state)), sub([cost(row.cost_usd), duration(row.latency_ms)].join(" · "))));
}

async function requestDetails(ref, body = modal("Запрос " + ref)) {
  body.replaceChildren(sub("Загрузка…"));
  try {
    const { summary, job, attempts } = await api(base + "requests/" + encodeURIComponent(ref));
    body.replaceChildren(
      box("bo-summary",
        info(state(summary.state), "Статус"), info(summary.project, "Проект"),
        info(cost(summary.cost_usd), "Расход"), info(duration(summary.wait_ms), "Ожидание"),
        info(duration(summary.latency_ms), "Выполнение"),
        info(number(summary.tokens_in) + " / " + number(summary.tokens_out), "Токены вход / выход")),
      job ? sub("Задание " + job.id + " · " + state(job.status) + " · Повторов " + number(job.retry_count)) : null,
      h("h3", {}, "Попытки"),
      ...(attempts.length ? attempts.map(row => box("record bo-row",
        box("copy", h("b", {}, row.model_served || row.model || row.provider || "—"), sub(stamp(row.created_at))),
        box("copy", h("b", {}, state(row.status)), sub([row.error_kind, row.http_status].filter(Boolean).join(" · "))),
        sub([cost(row.cost_usd), duration(row.latency_ms)].join(" · ")))) : [empty("Попыток нет.")]));
  } catch (err) {
    body.replaceChildren(errorPanel(err, () => requestDetails(ref, body)));
  }
}

export function brokerRequests(root) {
  return listView(root, {
    title: "Запросы", path: "requests", renderRow: requestRow, nextField: "next_page", cursor: "page", queue: true,
    buildFilters: () => [
      pick("Период", "range", [["today", "Сегодня"], ["7d", "7 дней"], ["30d", "30 дней"], ["all", "Всё"]]),
      field("ID запроса", "q"),
      pick("Статус", "status", [["", "Все"], ...["ok", "failed", "pending", "running", "cancelled"].map(k => [k, state(k)])]),
      h("details", { class: "bo-more" }, h("summary", {}, "Дополнительные фильтры"),
        box("bo-filters", field("С даты", "from", "date"), field("По дату", "to", "date"),
          field("ID проекта", "project"), field("Сценарий", "workflow"), field("Возможность", "capability"),
          field("Провайдер", "provider"), field("Модель", "model"), field("Метка", "label"),
          pick("Тип", "type", [["", "Все"], ["job", "Очередь"], ["direct", "Прямой"], ["agent", "Агент"]]),
          pick("Сортировка", "sort", [["time", "Время"], ["cost", "Расход"], ["latency", "Задержка"], ["tokens", "Токены"]]),
          pick("Порядок", "dir", [["desc", "По убыванию"], ["asc", "По возрастанию"]]))),
    ],
    actions: (heading, params) => {
      heading.querySelector(".bo-export")?.remove();
      heading.append(h("a", { class: "bo-export", href: "api/" + base + "requests.csv?" + params,
        download: "aibroker-requests.csv" }, "CSV"));
    },
  });
}

export function brokerAudit(root) {
  return listView(root, {
    title: "Аудит", path: "audit", nextField: "next_before", cursor: "before",
    buildFilters: () => [field("Кто изменил", "actor"), field("Действие", "action")],
    renderRow: row => box("record bo-row",
      box("copy", h("b", {}, row.action), sub(row.target || "—")),
      box("copy", sub(row.actor || "—")), sub(stamp(row.created_at))),
  });
}

export function brokerHolds(root) {
  return listView(root, {
    title: "Резервы", path: "holds", nextField: "next_page", cursor: "page",
    buildFilters: () => [
      field("ID проекта", "project", "number"),
      pick("Длительность", "aged", [["", "Все"], ["true", "Длительные"], ["false", "Недавние"]]),
    ],
    renderRow: row => box("record bo-row",
      box("copy", h("b", {}, row.project || row.ref), sub([row.model, stamp(row.since)].filter(Boolean).join(" · "))),
      box("copy", sub((Array.isArray(row.guidance) ? row.guidance[1] : row.guidance)
        || (row.undetermined ? "Исход неизвестен" : ""))),
      h("b", {}, cost(row.amount))),
    actions: (heading, _params, data) => {
      heading.querySelector(".bo-total")?.remove();
      heading.append(h("strong", { class: "bo-total" }, cost(data.total_amount)));
    },
  });
}

export function brokerSettings(root) {
  async function load() {
    root.replaceChildren(box("br pad stack", h("h1", {}, "Настройки Брокера"), sub("Загрузка…")));
    try {
      const params = new URLSearchParams(timeZone ? { tz: timeZone } : {});
      const settings = await api(base + "settings?" + params);
      root.replaceChildren(box("br pad stack", h("h1", {}, "Настройки Брокера"),
        box("bo-summary", info(settings.version, "Версия"), info(settings.time_zone, "Часовой пояс"),
          info(settings.public_host, "Адрес"), info(cost(settings.global_daily_cap_usd), "Дневной лимит"),
          info(number(settings.usage_retention_days), "Хранение запросов, дней")),
        h("details", {}, h("summary", {}, "Права API"), box("row wrap",
          ...(settings.scopes ?? []).map(scope => h("code", { class: "tag" }, scope)))),
        box("row wrap",
          h("a", { href: "https://aib.zapleo.com/docs", target: "_blank", rel: "noopener noreferrer" }, "Документация API"),
          h("a", { href: "https://aib.zapleo.com/v1/health", target: "_blank", rel: "noopener noreferrer" }, "Статус Брокера"))));
    } catch (err) {
      root.replaceChildren(box("br pad stack", h("h1", {}, "Настройки Брокера"), errorPanel(err, load)));
    }
  }
  load();
  return { refresh: load };
}
