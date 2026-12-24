/** Журнал работы: все действия с карточками Офиса, новые сверху, старые подгружаются при прокрутке. */
import { api, button, h } from "../kit.js";
import { cardLink, exactTime, facts, journalHead, journalTable } from "./journal-table.js";

const UNKNOWN = "Не зафиксировано";
const SEND = /^(?:prepared|checked|refused|started|sent|failed|unknown): /;
// Итог записи: подпись и цвет. Коды попыток разбора приходят с сервера как есть.
const RESULTS = {
  "Подтверждено": ["Готово", "good"], "Проблема": ["Проблема", "critical"],
  ok: ["Готово", "good"], timeout: ["Не хватило времени", "warning"], rate_limit: ["Лимит модели", "warning"],
  "skipped:subscription": ["Пропущено", "neutral"], error: ["Ошибка", "critical"], failed: ["Ошибка", "critical"],
};
const known = (value) => (value && value !== UNKNOWN ? value : null);

function row(item) {
  const ref = item.reference;
  const card = ref?.inbox ? h("a", { href: "#event:" + ref.inbox, title: item.title }, item.title || "Входящее")
    : ref?.task ? cardLink(ref.room, ref.task, item.title) : item.subject;
  const [result, tone] = RESULTS[item.result] ?? [null, "neutral"];
  const sent = SEND.test(item.reason ?? "");
  const following = item.following ?? [];
  return {
    key: [item.at, item.type, item.action, item.agent, ref?.task ?? ref?.inbox ?? ""].join("|"),
    at: item.at, what: item.action, card, who: item.who, result, tone,
    details: () => [
      facts(["Точное время", exactTime(item.at)], ["Карточка", item.title], ["Номер карточки", ref?.task],
        [sent ? "Кому" : "Пояснение", item.reason?.replace(SEND, "")], ["Ответ", item.answer], ["Роль", item.role],
        ["Модель", item.model], ["Агент", known(item.agent)],
        ["Код итога", item.type === "inbox" && item.result], ["Ошибка", item.error],
        ["Что было дальше", following.length
          && h("ol", {}, ...following.map((e) => h("li", {}, `${exactTime(e.at)} · ${e.action}`)))]),
    ],
  };
}

export function officeJournalView(root) {
  const table = journalTable({ label: "Журнал работы", more: () => void more() });
  const search = h("input", { type: "search", maxLength: 96, placeholder: "Найти: карточка, агент или действие",
    "aria-label": "Поиск по журналу работы" });
  let epoch = 0;
  let next = null;
  let loading = false;
  let seen = new Set();
  let timer = null;

  search.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(refresh, 300); });
  root.replaceChildren(h("div", { class: "page jr-page" }, journalHead("Журнал работы", search), table.root));

  const read = (before) => api("office/journal?" + new URLSearchParams(
    { period: "60d", summary: "false", q: search.value.trim(), before }));

  function take(items) {
    const rows = items.map(row);
    for (const { key } of rows) seen.add(key);
    return rows;
  }

  function finish() {
    table.note(next ? "Загружаю ещё…" : seen.size ? "Это все записи за 60 дней."
      : search.value.trim() ? "Ничего не нашлось." : "За 60 дней записей нет.");
    if (next) table.watch();
  }

  async function load(before, show) {
    const mine = ++epoch;
    loading = true;
    try {
      const data = await read(before);
      if (mine !== epoch) return;
      show(data);
      loading = false;
      finish();
    } catch (error) {
      if (mine !== epoch) return;
      loading = false;
      table.note(error.message, " ", button("Повторить", () => load(before, show), "text"));
    }
  }

  function replace(data) {
    seen = new Set();
    next = data.next;
    table.set(take(data.items));
  }

  /** Возврат на экран: новые записи встают сверху, прочитанные страницы остаются. */
  function merge(data) {
    const first = data.items.findIndex((item) => seen.has(row(item).key));
    if (first < 0) replace(data);
    else table.prepend(take(data.items.slice(0, first)));
  }

  function more() {
    if (loading || !next) return undefined;
    return load(next, (data) => { next = data.next; table.append(take(data.items)); });
  }

  function refresh({ keepInput = false } = {}) {
    if (keepInput && loading) return undefined;
    clearTimeout(timer);
    if (keepInput && seen.size) return load("", merge);
    table.note("Загружаю…");
    return load("", replace);
  }

  refresh();
  return { refresh };
}
