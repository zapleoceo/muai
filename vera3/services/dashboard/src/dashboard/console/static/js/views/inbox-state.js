/** Состояние экрана «Входящие»: единственное место, где живут изменяемые значения (фильтры, курсоры страниц,
 * таймер поиска, загруженные данные), определение ресурса `inbox` и чистые подписи. docs/console-inbox-view.md */
import { api } from "../api.js";
import { h } from "../dom.js";
import { store } from "../store.js";

export const ROW = Symbol("row");
export const UNDECIDED = "undecided";

store.define("inbox", {
  topics: ["inbox", "tasks"],
  keyOf: (row) => row.id,
  params: null,
  async load(params, etag) {
    const data = await api.inbox({ ...params, cards: "0", since: etag || "" });
    if (data.unchanged) return { unchanged: true, cursor: data.etag };
    const { items, etag: next, ...meta } = data;
    return { items, cursor: next, meta };
  },
});

export const div = (name, ...items) => h("div", {class:"inbox-" + name}, ...items);
export const button = (title, onclick, attrs = {}) => h("button", {type:"button", class:"plain", onclick, ...attrs}, title);

/** Одно состояние на открытый экран; другие модули только читают и пишут его поля. */
export function createState(ctx) {
  return {
    source: "", reaction: "", mineOnly: false, decision: UNDECIDED, timer: undefined, data: undefined,
    waiting: false, rendered: null, target: ctx.params?.question, listening: false,
    fresh: new Set(), cursors: [""], creating: new Set(),
  };
}

export const undecided = (s) => s.decision === UNDECIDED;

/** Строка видна под мгновенным фильтром: тот же смысл, что у запроса к серверу. */
export function matches(row, decision, q, reaction = "", waiting = false) {
  if (reaction && row.mark?.reaction !== reaction) return false;
  if (waiting && !row.waits) return false;
  if (q && !`${row.event_number ? "№" + row.event_number + " vera-inbox-" + row.event_number : ""} ${row.title ?? ""} ${row.text ?? ""} ${row.task?.title ?? ""}`.toLocaleLowerCase().includes(q)) return false;
  if (!decision || decision === "history") return true;
  if (decision === UNDECIDED) return !row.task && Boolean(row.waits || row.clarification || row.review || row.decision === "pending");
  return row.decision === decision;
}

/** Шапка: решения за сутки уложились в цель; `decision_ms` один источник для экрана и карточки агента. */
export function slaText(sla) {
  if (!sla || !(sla.total ?? sla.decided)) return "SLA решения за сутки: решений нет";
  if (!sla.decided) return "Решения за сутки просрочены · " + sla.pending_late;
  const share = Math.round(sla.in_time_share * 100);
  return `SLA решения за сутки: ${share}% за ${sla.target_ms / 1000} с · медиана ${(sla.median_ms / 1000).toFixed(1)} с` +
    (sla.late ? ` · опозданий ${sla.late}` : "");
}

export function titleMap(data) {
  const titles = new Map((data.sources || []).map(s => [s.id, s.title]));
  titles.set("office", "Офис");
  return titles;
}
