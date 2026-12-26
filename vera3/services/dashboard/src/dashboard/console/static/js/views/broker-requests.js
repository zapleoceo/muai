import { api, box, button, empty, errorPanel, h, icon, input, label, number, select, stamp, sub, tool } from "../kit.js";
import { reconcile } from "../keyed.js";
import { staleText } from "../stale.js";
import { capabilityName } from "./broker-labels.js";
import { requestSettled } from "./broker-request-state.js";

const path = "studio/broker/requests";
const zone = new Intl.DateTimeFormat().resolvedOptions().timeZone;
const interval = 5_000;
const periods = [["all", "Всё"], ["today", "Сегодня"], ["7d", "7 дней"], ["30d", "30 дней"]];
const modes = {
  job: ["Фоновое задание", "Задание обрабатывается в очереди Брокера."],
  direct: ["Запрос без очереди", "Прямой вызов Брокера с ответом в том же запросе."],
  agent: ["Запуск агента", "Запуск агента обрабатывается в очереди Брокера."],
};
const requestMode = kind => Object.hasOwn(modes, kind) ? modes[kind] : [kind ? "Другой режим" : "—"];
const statuses = { ok: "Успешно", done: "Готово", pending: "В очереди", running: "В работе",
  failed: "Ошибка", error: "Ошибка", cancelled: "Отменён" };
const states = value => statuses[value] || value || "—";
const shown = value => value ?? "—";
const duration = value => value == null ? "—" : number(value) + " мс";
const dollars = new Intl.NumberFormat("ru", { style: "currency", currency: "USD", maximumFractionDigits: 6 });
const cost = value => value == null ? "—" : dollars.format(value);
const tokens = row => row.tokens_in == null && row.tokens_out == null ? null : (row.tokens_in ?? 0) + (row.tokens_out ?? 0);
const columns = [
  ["time", "Время", row => stamp(row.created_at)],
  ["id", "ID запроса", row => row.request_id || row.ref],
  ["project", "Проект", row => row.project],
  ["type", "Режим запуска", row => requestMode(row.kind)[0]],
  ["status", "Статус", row => states(row.state)],
  ["provider", "Провайдер", row => row.provider],
  ["model", "Модель", row => row.model_served || row.model],
  ["latency", "Время ответа", row => duration(row.latency_ms)],
  ["tokens", "Токены", row => number(tokens(row))],
  ["cost", "Стоимость", row => cost(row.cost_usd)],
];
const field = (caption, name, type = "text", extra = {}) =>
  label(caption, input("", { name, type, maxLength: 120, ...extra }));
const pick = (caption, name, options) => {
  const control = select(options);
  control.name = name;
  control.setAttribute("aria-label", caption);
  return label(caption, control);
};
const range = (caption, name, step = "1") => box("breq-range",
  field(caption + " от", name + "_min", "number", { min: 0, step }),
  field(caption + " до", name + "_max", "number", { min: 0, step }));

function filterFields() {
  const more = h("details", { class: "breq-more" }, h("summary", {}, "Все фильтры"),
    box("breq-fields", field("С даты", "from", "date"), field("По дату", "to", "date"),
      field("Проект", "project_name"), field("Провайдер", "provider_name"), field("Модель", "model_name"),
      field("Сценарий", "workflow"), field("Назначение", "capability"), field("Метка", "label"),
      range("Время ответа, мс", "latency"), range("Токены", "tokens"), range("Стоимость, USD", "cost", "any")));
  return [
    pick("Период", "range", periods),
    field("ID запроса", "request_id"),
    pick("Статус", "status", [["", "Все"], ...["ok", "failed", "pending", "running", "cancelled"].map(k => [k, states(k)])]),
    pick("Режим запуска", "request_kind", [["", "Все"], ...Object.entries(modes).map(([kind, [name]]) => [kind, name])]),
    more,
  ];
}

function detailsView(data) {
  const summary = data.summary;
  const job = data.job;
  const rows = [
    ["Статус", states(summary.state)], ["Создан", stamp(summary.created_at)], ["Проект", summary.project],
    ["Режим запуска", ...requestMode(summary.kind)], ["Сценарий", summary.workflow],
    ["Назначение", capabilityName(summary.capability)],
    ["Провайдер", summary.provider], ["Модель", summary.model_served || summary.model], ["Стоимость", cost(summary.cost_usd)],
    ["Время ответа", duration(summary.latency_ms)], ["Время в очереди", duration(summary.wait_ms)],
    ["Токены вход / выход", number(summary.tokens_in) + " / " + number(summary.tokens_out)],
  ];
  if (job) rows.push(["Задание", job.id], ["Повторов", number(job.retry_count)]);
  return [
    h("dl", { class: "breq-facts" }, ...rows.flatMap(([key, value, hint]) =>
      [h("dt", {}, key), h("dd", {}, h("span", {}, String(shown(value))),
        hint && h("small", { class: "breq-mode-hint" }, hint))])),
    h("h3", {}, "Попытки"),
    ...(data.attempts.length ? data.attempts.map(attempt => box("breq-attempt",
      h("strong", {}, attempt.model_served || attempt.model || attempt.provider || "—"),
      sub([states(attempt.status), stamp(attempt.created_at), attempt.error_kind, attempt.http_status].filter(Boolean).join(" · ")),
      attempt.key_label && sub("Ключ · " + attempt.key_label),
      sub(cost(attempt.cost_usd) + " · " + duration(attempt.latency_ms)))) : [empty("Попыток ещё нет.")]),
  ];
}

export function brokerRequests(root, ctx = {}) {
  let sort = "time", dir = "desc", page = 0, selected, selectedData = "", stacked = false;
  let filterZone = zone;
  let query = new URLSearchParams({ range: "all" });
  let seq = 0, loading = false, listedAt = 0, detailSeq = 0, detailLoading = false, queueAt = 0, readAt = 0;
  // settled — открытая запись завершена, таймер её не перечитывает; selectedRow — её строка в списке.
  let settled = false, selectedRow = "", queueSeq = 0;
  let items = [];
  const body = h("tbody");
  const paging = box("breq-paging");
  const notice = h("p", { class: "breq-notice", role: "status", hidden: true });
  const queue = box("row wrap breq-status");
  const utc = h("small", { hidden: true }, "Даты по UTC");
  const out = h("a", { class: "bo-export", download: "aibroker-requests.csv" }, "CSV");
  const details = box("breq-details");
  const title = h("h2", { id: "broker-request-title", tabIndex: -1 });
  const close = tool("Закрыть карточку", "close", () => closeDetails(true));
  const drawer = h("aside", { class: "breq-drawer", hidden: true, "aria-labelledby": title.id },
    box("row between breq-drawer-head", title, close), details);
  const form = h("form", { class: "breq-form", onsubmit: event => { event.preventDefault(); apply(); } },
    ...filterFields(), box("row wrap breq-actions",
      h("button", { class: "primary", type: "submit" }, "Применить"),
      button("Сбросить", () => reset(), "plain"), utc));
  const headers = columns.map(([key, name]) => h("th", { scope: "col" },
    button(name, () => changeSort(key), "breq-sort"), h("span", { "aria-hidden": true })));
  const emptyRow = h("tr", { hidden: true }, h("td", { colSpan: columns.length }, "Нет запросов по этим фильтрам."));
  const table = h("table", { class: "breq-table", "aria-label": "Запросы Брокера" },
    h("thead", {}, h("tr", {}, ...headers)), body, h("tbody", {}, emptyRow));
  const scroll = h("div", { class: "breq-scroll", tabIndex: 0, role: "region", "aria-label": "Таблица запросов" }, table);
  const track = h("div", { "aria-hidden": true });
  const topScroll = h("div", { class: "breq-top-scroll", hidden: true, tabIndex: 0,
    role: "region", "aria-label": "Горизонтальная прокрутка таблицы" }, track);
  const scrollSize = new ResizeObserver(() => {
    const before = stacked;
    stacked = getComputedStyle(grid).getPropertyValue("--breq-details-stacked") === "1";
    if (selected && stacked && !before) title.scrollIntoView({ block: "nearest", inline: "nearest" });
    const max = scroll.scrollWidth - scroll.clientWidth;
    topScroll.hidden = max <= 0;
    if (topScroll.hidden) return;
    track.style.width = topScroll.clientWidth + max + "px";
    topScroll.scrollLeft = scroll.scrollLeft;
  });
  topScroll.addEventListener("scroll", () => {
    if (!topScroll.hidden && scroll.scrollLeft !== topScroll.scrollLeft) scroll.scrollLeft = topScroll.scrollLeft;
  }, { passive: true });
  scroll.addEventListener("scroll", () => {
    if (!topScroll.hidden && topScroll.scrollLeft !== scroll.scrollLeft) topScroll.scrollLeft = scroll.scrollLeft;
  }, { passive: true });
  const tableArea = box("breq-table-area", topScroll, scroll);
  const wide = button("Широкая таблица", () => {
    const enabled = tableArea.classList.toggle("breq-wide");
    wide.setAttribute("aria-pressed", String(enabled));
    scroll.scrollLeft = 0;
  }, "plain breq-toggle");
  wide.setAttribute("aria-pressed", "false");
  form.querySelector(".breq-actions").append(wide);
  const grid = box("breq-grid", box("breq-list stack",
    box("row between breq-heading", h("h1", {}, "Запросы"),
      box("row", tool("Обновить запросы", "refresh", () => refresh(true)), out)),
    queue, form, notice,
    tableArea,
    paging), drawer);
  root.replaceChildren(box("br pad", grid));
  scrollSize.observe(grid);
  scrollSize.observe(scroll);
  scrollSize.observe(table);

  function params() {
    const result = new URLSearchParams(query);
    result.set("sort", sort);
    result.set("dir", dir);
    if (filterZone) result.set("tz", filterZone);
    out.href = "api/" + path + ".csv?" + result;
    if (page) result.set("page", page);
    return result;
  }

  function apply() {
    query = new URLSearchParams();
    for (const [key, value] of new FormData(form)) {
      if (value.trim()) query.set(key, value.trim());
    }
    turn(0);
  }

  function reset() {
    form.reset();
    filterZone = zone;
    utc.hidden = true;
    sort = "time";
    dir = "desc";
    apply();
  }

  function aim(parameters) {
    if (!parameters?.requestFilters) return;
    form.reset();
    for (const [key, value] of Object.entries(parameters.requestFilters)) {
      const control = form.elements.namedItem(key);
      if (control && value) control.value = value;
    }
    filterZone = "UTC";
    utc.hidden = false;
    form.querySelector("details").open = true;
    sort = "time";
    dir = "desc";
    closeDetails(false);
    apply();
  }

  function changeSort(key) {
    dir = key === sort && dir === "desc" ? "asc" : "desc";
    sort = key;
    turn(0);
  }

  function turn(next) {
    page = next;
    headers.forEach((header, index) => {
      const active = columns[index][0] === sort;
      header.setAttribute("aria-sort", active ? (dir === "asc" ? "ascending" : "descending") : "none");
      header.lastElementChild.textContent = active ? (dir === "asc" ? "↑" : "↓") : "";
    });
    void refresh(true);
  }

  function rows() {
    reconcile(body, items, {
      key: row => row.ref,
      sig: row => JSON.stringify([row, selected === row.ref]),
      create: row => {
        const cells = columns.map(([key, label, value]) => {
          const text = String(shown(value(row)));
          return h("td", { "data-label": label, title: key === "type" ? requestMode(row.kind)[1] ?? text : text }, key === "id"
            ? h("button", { type: "button", class: "breq-id", "aria-current": row.ref === selected ? "true" : null,
              onclick: () => openDetails(row) }, text)
            : h("span", { class: key === "status" ? "breq-state" : null,
              "data-state": key === "status" ? row.state : null }, text));
        });
        return h("tr", { class: selected === row.ref ? "selected" : "", onclick: event => {
          if (!event.target.closest("button")) openDetails(row);
        } }, ...cells);
      },
    });
  }

  function openDetails(row) {
    selected = row.ref;
    selectedData = "";
    selectedRow = JSON.stringify(row);
    settled = false;
    drawer.hidden = false;
    title.textContent = row.request_id || row.ref;
    details.replaceChildren(sub("Загрузка…"));
    rows();
    title.focus({ preventScroll: true });
    if (stacked) title.scrollIntoView({ block: "nearest", inline: "nearest" });
    void refreshDetails(true);
  }

  function closeDetails(restoreFocus) {
    ++detailSeq;
    detailLoading = false;
    const previous = selected;
    selected = undefined;
    selectedRow = "";
    settled = false;
    drawer.hidden = true;
    rows();
    if (restoreFocus && previous) {
      const button = body.querySelector(`tr[data-key="${CSS.escape(previous)}"] .breq-id`);
      button?.focus({ preventScroll: true });
      if (stacked) button?.scrollIntoView({ block: "nearest", inline: "nearest" });
    }
  }

  drawer.addEventListener("keydown", event => {
    if (event.key === "Escape") closeDetails(true);
  });

  // Без force — чтение по таймеру: пропускается, пока идёт прежнее, и у завершённой записи.
  async function refreshDetails(force = false) {
    if (!selected || (!force && (detailLoading || settled))) return;
    const ticket = ++detailSeq;
    detailLoading = true;
    try {
      const data = await api(path + "/" + encodeURIComponent(selected));
      if (ticket !== detailSeq) return;
      settled = requestSettled(data);
      const signature = JSON.stringify(data);
      if (signature !== selectedData) {
        details.replaceChildren(...detailsView(data));
        selectedData = signature;
      }
    } catch (err) {
      if (ticket === detailSeq && !selectedData) details.replaceChildren(errorPanel(err, () => refreshDetails(true)));
    } finally {
      if (ticket === detailSeq) detailLoading = false;
    }
  }

  async function refreshQueue() {
    if (Date.now() - queueAt < 15_000) return;
    queueAt = Date.now();
    const ticket = ++queueSeq;
    try {
      const data = await api(path + "/queue");
      if (ticket !== queueSeq) return;
      if ("stale" in queue.dataset) { delete queue.dataset.stale; queue.replaceChildren(); }
      for (const [status, name] of [["pending", "В очереди"], ["running", "В работе"]]) {
        let control = queue.querySelector('[data-queue="' + status + '"]');
        if (!control) {
          control = button("", () => {
            form.reset();
            filterZone = zone;
            utc.hidden = true;
            form.elements.namedItem("status").value = status;
            sort = "time";
            dir = "desc";
            apply();
          }, "plain");
          control.dataset.queue = status;
          queue.append(control);
        }
        control.textContent = name + " · " + number(data.by_status?.[status] ?? 0);
      }
    } catch {
      if (ticket !== queueSeq) return;
      // Очередь восстанавливается отдельно от списка запросов.
      queue.dataset.stale = "";
      queue.replaceChildren(sub("Очередь не ответила"));
    }
  }

  // force — действие владельца (кнопка, фильтры, сортировка, страница, «Обновить раздел»); без force — таймер.
  async function refresh(force = false) {
    void refreshDetails(force);
    void refreshQueue();
    if (loading && !force) return;
    const cadence = page === 0 && sort === "time" && dir === "desc" ? interval : 20_000;
    if (!force && Date.now() - listedAt < cadence) return;
    const ticket = ++seq;
    loading = true;
    listedAt = Date.now();
    if (!items.length && force) { notice.hidden = false; notice.textContent = "Загрузка…"; }
    try {
      const data = await api(path + "?" + params());
      if (ticket !== seq) return;
      items = data.items;
      readAt = Date.now();
      rows();
      recheckSelected();
      emptyRow.hidden = !!items.length;
      notice.hidden = true;
      const signature = String(page) + ":" + String(data.next_page);
      if (paging.dataset.page !== signature) {
        paging.dataset.page = signature;
        paging.replaceChildren(
          page ? button("С начала", () => turn(0), "plain") : "",
          page ? button("Предыдущая страница", () => turn(page - 1), "plain") : "",
          data.next_page != null ? button("Следующая страница", () => turn(data.next_page), "plain") : "");
      }
    } catch (err) {
      if (ticket === seq) {
        notice.textContent = readAt ? staleText(readAt) + " " + err.message : err.message;
        notice.hidden = false;
      }
    } finally {
      if (ticket === seq) loading = false;
    }
  }

  // Строка завершённой записи в свежем списке изменилась — карточку перечитываем один раз.
  function recheckSelected() {
    const row = selected && items.find(item => item.ref === selected);
    if (!row) return;
    const signature = JSON.stringify(row);
    if (signature === selectedRow) return;
    selectedRow = signature;
    if (settled) void refreshDetails(true);
  }

  // Окно закрыто: таймер и наблюдатель останавливаются сразу, поздние ответы отбрасываются.
  function dispose() {
    clearInterval(timer);
    scrollSize.disconnect();
    ++seq;
    ++detailSeq;
    ++queueSeq;
  }

  const timer = setInterval(() => {
    if (!root.isConnected) dispose();
    else if (!document.hidden && root.getClientRects().length) void refresh();
  }, interval);
  if (ctx.params?.requestFilters) aim(ctx.params);
  else turn(0);
  return { aim, refresh: ({ keepInput } = {}) => refresh(!keepInput), dispose };
}
