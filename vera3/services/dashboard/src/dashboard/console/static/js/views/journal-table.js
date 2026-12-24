/** Общая таблица журналов Офиса: «Журнал правил» и «Журнал работы».
 * Строка — это время, фраза, карточка, кто и итог. Служебное показывается по нажатию на строку. */
import { fill, h } from "../dom.js";
import { parseUtc, when } from "../format.js";
import { agentName } from "../ui.js";

const HEADS = ["Время", "Что произошло", "Карточка", "Кто", "Итог"];
const EXACT = new Intl.DateTimeFormat("ru-RU", { dateStyle: "short", timeStyle: "medium" });
// Служебные участники. Поиск по этим именам знает и сервер: `_NAMES` в office_journal.py.
const SERVICES = {
  watchdog: "Диспетчер", janitor: "Сторож карточек", system: "Система", office_dashboard: "Пульт",
  "office-qa": "ОТК", "broker-claude": "Claude (брокер)", "broker-codex": "Codex (брокер)",
};
const OPAQUE = /[0-9a-f]{16}|[0-9a-f]{8}-[0-9a-f]{4}-/i;

export const actor = (name) => (name ? SERVICES[name] ?? agentName(name) : "—");
export const exactTime = (value) => EXACT.format(parseUtc(value));

/** Короткое имя карточки из её номера: без даты в конце; случайный номер не показываем. */
function cardName(id) {
  const inbox = /^vera-inbox-(\d+)$/.exec(id);
  if (inbox) return `Входящее ${inbox[1]}`;
  return OPAQUE.test(id) ? "Открыть карточку" : id.replace(/-20\d{6}$/, "");
}

export const cardLink = (room, id) =>
  h("a", { href: `#task:${encodeURIComponent(room)}:${encodeURIComponent(id)}`, title: id }, cardName(id));

/** Пары «название — значение» для раскрытой строки; пустые значения пропускаются. */
export function facts(...pairs) {
  return h("dl", { class: "jr-facts" }, ...pairs.filter(([, value]) => value)
    .flatMap(([name, value]) => [h("dt", {}, name), h("dd", {}, value)]));
}

export const journalHead = (title, ...rest) =>
  h("header", { class: "jr-head" }, h("h1", {}, title), ...rest);

/**
 * @typedef {{key: string, at: string, what: string, count?: number, card?: Node|string|null,
 *   who: string, result?: string|null, tone?: string, details: () => Node[]}} JournalRow
 * @param {{label: string, more?: () => void, opened?: Set<string>}} options more — дочитать следующую
 *   страницу; opened — раскрытые строки, если таблицу пересоздают вместе с экраном
 */
export function journalTable({ label, more, opened = new Set() }) {
  const body = h("tbody", {});
  const note = h("p", { class: "jr-note", role: "status" });
  const table = h("table", { class: "jr-table", "aria-label": label },
    h("thead", {}, h("tr", {}, ...HEADS.map((name) => h("th", { scope: "col" }, name)))), body);
  const root = h("div", { class: "jr" }, table, note);

  function line(row) {
    const button = h("button", { type: "button", class: "jr-open", title: row.what }, row.what);
    const node = h("tr", { class: "jr-row", "data-key": row.key },
      h("td", { class: "jr-at" }, h("time", { dateTime: row.at, title: exactTime(row.at) }, when(row.at))),
      h("td", { class: "jr-what" }, h("div", {}, button,
        row.count > 1 ? h("span", { class: "jr-count", title: `Подряд: ${row.count}` }, `×${row.count}`) : null)),
      h("td", { class: "jr-card" }, row.card ?? "—"),
      h("td", { class: "jr-who", title: row.who }, row.who),
      h("td", { class: `jr-result tone-${row.tone ?? "neutral"}` }, row.result ?? "—"));
    let extra = null;
    function show(open) {
      button.setAttribute("aria-expanded", String(open));
      extra?.remove();
      extra = open ? h("tr", { class: "jr-more" }, h("td", { colSpan: HEADS.length }, ...row.details())) : null;
      if (extra) node.after(extra);
      if (open) opened.add(row.key);
      else opened.delete(row.key);
    }
    button.setAttribute("aria-expanded", "false");
    node.addEventListener("click", (event) => {
      if (event.target.closest("a") || String(getSelection())) return;
      show(!extra);
    });
    return { node, restore: () => { if (opened.has(row.key)) show(true); } };
  }

  function put(rows, place) {
    const lines = rows.map(line);
    place(...lines.map((item) => item.node));
    for (const item of lines) item.restore();
  }

  // Подпись под таблицей стоит в конце списка: как только она близко к экрану, читаем дальше.
  const watcher = more && new IntersectionObserver((entries) => {
    if (entries.some((entry) => entry.isIntersecting)) more();
  }, { rootMargin: "600px" });

  return {
    root,
    set: (rows) => { table.hidden = !rows.length; put(rows, (...nodes) => body.replaceChildren(...nodes)); },
    append: (rows) => { table.hidden &&= !rows.length; put(rows, (...nodes) => body.append(...nodes)); },
    prepend: (rows) => { table.hidden &&= !rows.length; put(rows, (...nodes) => body.prepend(...nodes)); },
    note: (...content) => fill(note, ...content),
    /** Проверить заново, виден ли конец списка: после короткой страницы он мог остаться на экране. */
    watch: () => { watcher.unobserve(note); watcher.observe(note); },
  };
}
