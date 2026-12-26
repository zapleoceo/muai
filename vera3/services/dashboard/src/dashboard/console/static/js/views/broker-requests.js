// Экран «Запросы» Брокера: разметка, состояние, фильтры и сортировка, таблица, таймер.
import { box, button, h, tool } from "../kit.js";
import { reconcile } from "../keyed.js";
import { requestDrawer } from "./broker-requests-details.js";
import { filterFields } from "./broker-requests-filters.js";
import { interval, requestReads, zone } from "./broker-requests-reads.js";
import { columns, requestMode, shown } from "./broker-requests-words.js";

export function brokerRequests(root, ctx = {}) {
  // Изменяемое состояние экрана живёт только здесь; части экрана получают его ссылкой.
  // settled — открытая запись завершена, таймер её не перечитывает; selectedRow — её строка в списке.
  const s = {
    sort: "time", dir: "desc", page: 0, selected: undefined, selectedData: "", stacked: false,
    filterZone: zone, query: new URLSearchParams({ range: "all" }),
    seq: 0, loading: false, listedAt: 0, detailSeq: 0, detailLoading: false, queueAt: 0, readAt: 0,
    settled: false, selectedRow: "", queueSeq: 0, items: [],
  };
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
    const before = s.stacked;
    s.stacked = getComputedStyle(grid).getPropertyValue("--breq-details-stacked") === "1";
    if (s.selected && s.stacked && !before) title.scrollIntoView({ block: "nearest", inline: "nearest" });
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
  const { refresh, refreshDetails } = requestReads(s, { out, details, queue, form, utc, notice, paging, emptyRow },
    { rows, turn, apply });
  const { openDetails, closeDetails } = requestDrawer(s, { drawer, title, details, body }, { rows, refreshDetails });

  function apply() {
    s.query = new URLSearchParams();
    for (const [key, value] of new FormData(form)) {
      if (value.trim()) s.query.set(key, value.trim());
    }
    turn(0);
  }

  function reset() {
    form.reset();
    s.filterZone = zone;
    utc.hidden = true;
    s.sort = "time";
    s.dir = "desc";
    apply();
  }

  function aim(parameters) {
    if (!parameters?.requestFilters) return;
    form.reset();
    for (const [key, value] of Object.entries(parameters.requestFilters)) {
      const control = form.elements.namedItem(key);
      if (control && value) control.value = value;
    }
    s.filterZone = "UTC";
    utc.hidden = false;
    form.querySelector("details").open = true;
    s.sort = "time";
    s.dir = "desc";
    closeDetails(false);
    apply();
  }

  function changeSort(key) {
    s.dir = key === s.sort && s.dir === "desc" ? "asc" : "desc";
    s.sort = key;
    turn(0);
  }

  function turn(next) {
    s.page = next;
    headers.forEach((header, index) => {
      const active = columns[index][0] === s.sort;
      header.setAttribute("aria-sort", active ? (s.dir === "asc" ? "ascending" : "descending") : "none");
      header.lastElementChild.textContent = active ? (s.dir === "asc" ? "↑" : "↓") : "";
    });
    void refresh(true);
  }

  function rows() {
    reconcile(body, s.items, {
      key: row => row.ref,
      sig: row => JSON.stringify([row, s.selected === row.ref]),
      create: row => {
        const cells = columns.map(([key, label, value]) => {
          const text = String(shown(value(row)));
          return h("td", { "data-label": label, title: key === "type" ? requestMode(row.kind)[1] ?? text : text }, key === "id"
            ? h("button", { type: "button", class: "breq-id", "aria-current": row.ref === s.selected ? "true" : null,
              onclick: () => openDetails(row) }, text)
            : h("span", { class: key === "status" ? "breq-state" : null,
              "data-state": key === "status" ? row.state : null }, text));
        });
        return h("tr", { class: s.selected === row.ref ? "selected" : "", onclick: event => {
          if (!event.target.closest("button")) openDetails(row);
        } }, ...cells);
      },
    });
  }

  drawer.addEventListener("keydown", event => {
    if (event.key === "Escape") closeDetails(true);
  });

  // Окно закрыто: таймер и наблюдатель останавливаются сразу, поздние ответы отбрасываются.
  function dispose() {
    clearInterval(timer);
    scrollSize.disconnect();
    ++s.seq;
    ++s.detailSeq;
    ++s.queueSeq;
  }

  const timer = setInterval(() => {
    if (!root.isConnected) dispose();
    else if (!document.hidden && root.getClientRects().length) void refresh();
  }, interval);
  if (ctx.params?.requestFilters) aim(ctx.params);
  else turn(0);
  return { aim, refresh: ({ keepInput } = {}) => refresh(!keepInput), dispose };
}
