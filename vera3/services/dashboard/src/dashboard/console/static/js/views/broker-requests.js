// Экран «Запросы» Брокера: разметка, состояние, фильтры и сортировка, таблица, таймер.
import { box, button, h, tool } from "../kit.js";
import { reconcile } from "../keyed.js";
import { requestDrawer } from "./broker-requests-details.js";
import { requestControls } from "./broker-requests-filters.js";
import { interval, requestReads, zone } from "./broker-requests-reads.js";
import { columns, requestMode, shown } from "./broker-requests-words.js";
import { readShown } from "../visible.js";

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
  const out = h("a", { class: "bo-export", download: "aibroker-requests.csv" }, "CSV");
  const details = box("breq-details");
  const title = h("h2", { id: "broker-request-title", tabIndex: -1 });
  const close = tool("Закрыть карточку", "close", () => closeDetails(true));
  const drawer = h("aside", { class: "breq-drawer", hidden: true, "aria-labelledby": title.id },
    box("row between breq-drawer-head", title, close), details);
  const controls = requestControls(s, { changed: () => turn(0), columnsChanged: redrawColumns, reset, zone });
  const {headers, toolbar, visible} = controls;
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
  toolbar.append(wide);
  const grid = box("breq-grid", box("breq-list stack",
    box("row between breq-heading", h("h1", {}, "Запросы"),
      box("row", tool("Обновить запросы", "refresh", () => refresh(true)), out)),
    queue, toolbar, notice,
    tableArea,
    paging), drawer);
  root.replaceChildren(box("br pad", grid));
  scrollSize.observe(grid);
  scrollSize.observe(scroll);
  scrollSize.observe(table);
  const { refresh, refreshDetails } = requestReads(s, { out, details, queue, notice, paging, emptyRow },
    { rows, turn, filterStatus });
  const { openDetails, closeDetails } = requestDrawer(s, { drawer, title, details, body }, { rows, refreshDetails });

  function reset() {
    controls.closeMenu();
    s.query = new URLSearchParams({ range: "all" });
    s.filterZone = zone;
    s.sort = "time";
    s.dir = "desc";
    turn(0);
  }

  function aim(parameters) {
    if (!parameters?.requestFilters) return;
    controls.closeMenu();
    controls.aim(parameters.requestFilters);
    s.filterZone = "UTC";
    s.sort = "time";
    s.dir = "desc";
    closeDetails(false);
    turn(0);
  }

  function filterStatus(status) {
    controls.closeMenu();
    s.query = new URLSearchParams({ range: "all", status });
    s.filterZone = zone;
    s.sort = "time";
    s.dir = "desc";
    turn(0);
  }

  function redrawColumns() {
    controls.paint();
    emptyRow.firstElementChild.colSpan = s.visible.length;
    table.style.setProperty("--breq-min-width", Math.round(1030 * s.visible.length / columns.length) + "px");
    rows();
  }

  function turn(next) {
    s.page = next;
    controls.paint();
    void refresh(true);
  }

  function rows() {
    reconcile(body, s.items, {
      key: row => row.ref,
      sig: row => JSON.stringify([row, s.selected === row.ref, s.visible]),
      create: row => {
        const displayed = visible();
        const cells = displayed.map(([key, label, value], index) => {
          const text = String(shown(value(row)));
          return h("td", { "data-label": label, "data-column": key, title: key === "type" ? requestMode(row.kind)[1] ?? text : text },
            key === "id" || index === 0 && !s.visible.includes("id")
            ? h("button", { type: "button", class: key === "status" ? "breq-id breq-state" : "breq-id",
              "data-state": key === "status" ? row.state : null, "aria-label": key === "id" ? null : "Открыть запрос " + (row.request_id || row.ref),
              "aria-current": row.ref === s.selected ? "true" : null,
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

  // Окно закрыто: чтения и наблюдатель останавливаются сразу, поздние ответы отбрасываются.
  function dispose() {
    controls.closeMenu();
    reader.stop();
    scrollSize.disconnect();
    ++s.seq;
    ++s.detailSeq;
    ++s.queueSeq;
  }

  // Список, очередь и карточка читаются каждый в свой срок (refresh): медленный ответ одного не держит остальные.
  const reader = readShown(root, () => { void refresh(); }, { every: interval, fresh: true });
  redrawColumns();
  if (ctx.params?.requestFilters) aim(ctx.params);
  else turn(0);
  return { aim, refresh: ({ keepInput } = {}) => refresh(!keepInput), dispose };
}
