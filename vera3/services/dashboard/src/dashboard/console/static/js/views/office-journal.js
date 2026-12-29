/** Журнал работы: все действия с карточками Офиса, новые сверху, старые подгружаются при прокрутке. */
import { api, button, h } from "../kit.js";
import { cardLink, catchUp, exactTime, facts, journalHead, journalTable } from "./journal-table.js";
import { journalTimeline } from "./journal-timeline.js";

const UNKNOWN = "Не зафиксировано";
const SEND = /^(?:prepared|checked|refused|started|sent|failed|unknown): /;
// Итог записи: подпись и цвет. Коды попыток разбора приходят с сервера как есть.
const RESULTS = {
  "Подтверждено": ["Готово", "good"], "Проблема": ["Проблема", "critical"],
  ok: ["Готово", "good"], timeout: ["Не хватило времени", "warning"], rate_limit: ["Лимит модели", "warning"],
  "skipped:subscription": ["Пропущено", "neutral"], error: ["Ошибка", "critical"], failed: ["Ошибка", "critical"],
};
const known = (value) => (value && value !== UNKNOWN ? value : null);

const keyOf = ({ key, at, type, action, agent, reference }) =>
  key ?? [at, type, action, agent, reference?.task ?? reference?.inbox ?? ""].join("|");

function row(item) {
  const ref = item.reference;
  const card = ref?.inbox ? h("a", { href: "#event:" + ref.inbox, title: item.title }, item.title || "Входящее")
    : ref?.task ? cardLink(ref.room, ref.task, item.title) : item.subject;
  const [result, tone] = RESULTS[item.result] ?? [null, "neutral"];
  const report = item.type === "task" && item.action === "Отчёт о работе" && item.reason;
  const sent = !report && SEND.test(item.reason ?? "");
  const following = item.following ?? [];
  return {
    key: keyOf(item),
    at: item.at, what: item.action, card, who: item.who, result: result ?? (report ? "Есть отчёт" : null), tone,
    details: () => [
      facts(["Точное время", exactTime(item.at)], ["Карточка", item.title], ["Номер карточки", ref?.task],
        [sent ? "Кому" : report ? "Что сделано" : "Пояснение", sent ? item.reason.replace(SEND, "") : item.reason], ["Ответ", item.answer], ["Роль", item.role],
        ["Модель", item.model], ["Агент", known(item.agent)],
        ["Код итога", item.type === "inbox" && item.result], ["Ошибка", item.error],
        ["Что было дальше", following.length
          && h("ol", {}, ...following.map((e) => h("li", {}, `${exactTime(e.at)} · ${e.action}`)))]),
    ],
  };
}

export function officeJournalView(root) {
  const table = journalTable({ label: "Журнал работы", more: () => void more() });
  const timeline = journalTimeline((bucket) => { selected = bucket; void refresh({ graph: false }); });
  const search = h("input", { type: "search", maxLength: 96, placeholder: "Найти: карточка, агент или действие",
    "aria-label": "Поиск по журналу работы" });
  let epoch = 0;
  let known = { items: [], next: null };
  let query = null; // по какому поиску прочитаны записи
  let selected = null;
  let applied = null;
  let loading = false;
  let timer = null;

  search.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(refresh, 300); });
  root.replaceChildren(h("div", { class: "page jr-page" }, journalHead("Журнал работы", search), timeline.root, table.root));

  const read = (q, before, bucket) => api("office/journal?" + new URLSearchParams(
    { period: "60d", summary: "false", q, before: before ?? "",
      ...(bucket ? { from_at: bucket.from_at, until_at: bucket.until_at } : {}) }));

  function finish() {
    table.note(known.next ? "Загружаю ещё…" : known.items.length
      ? applied ? "Это все записи интервала." : "Это все записи за 60 дней."
      : query ? "Ничего не нашлось." : applied ? "В интервале записей нет." : "За 60 дней записей нет.");
    if (known.next) table.watch();
  }

  async function load(task) {
    const mine = ++epoch;
    loading = true;
    try {
      const show = await task();
      if (mine !== epoch) return;
      show();
      loading = false;
      finish();
    } catch (error) {
      if (mine !== epoch) return;
      loading = false;
      table.note(error.message, " ", button("Повторить", () => load(task), "text"));
    }
  }

  function more() {
    if (loading || !known.next) return undefined;
    return load(async () => {
      const page = await read(query, known.next, applied);
      return () => {
        known = { items: [...known.items, ...page.items], next: page.next };
        table.append(page.items.map(row));
      };
    });
  }

  /** Обновление ставит новые записи сверху, прочитанные страницы остаются. Новый поиск читается заново. */
  function refresh({ keepInput = false, graph = true } = {}) {
    if (keepInput && loading) return undefined;
    clearTimeout(timer);
    const asked = search.value.trim();
    const bucket = selected;
    if (graph) void timeline.refresh(asked);
    if (asked !== query || bucket !== applied) table.note("Загружаю…");
    return load(async () => {
      const fresh = await catchUp(asked === query && bucket === applied ? known : { items: [], next: null }, keyOf,
        (before) => read(asked, before, bucket));
      return () => {
        query = asked;
        applied = bucket;
        known = fresh;
        table.set(known.items.map(row));
      };
    });
  }

  refresh();
  return { refresh };
}
