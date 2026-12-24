/** Журнал правил: что заметили правила Офиса, чем это кончилось и кто менял сами правила. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { agentName, plural } from "../ui.js";
import { liveView } from "../view.js";
import { cardLink, exactTime, facts, journalHead, journalTable } from "./journal-table.js";
import { guardSettings, rollback, word } from "./settings.js";

// Подсказки сторожа карточек (vera_shared.office.janitor.rules)
const HINTS = {
  janitor_propose_close: "Работа выкачена, карточку можно закрыть",
  janitor_set_waiting: "Карточка ждёт решения, а срок не указан",
  janitor_return_to_pool: "Исполнитель пропал, вернуть в очередь",
};
const ACTIONS = {
  deploy: "выкат", git_push: "отправка кода", branch_delete: "удаление ветки", db_delete: "удаление данных из базы",
  db_drop: "удаление таблицы", file_delete: "удаление файла", volume_delete: "удаление тома",
  payment: "платёж", secret_read: "чтение секрета", credential_change: "смена паролей и ключей",
  send_message: "отправка сообщения",
};
const cardKey = (item) => `${item.room}/${item.task_id}`;

function about(items) {
  const active = items.filter((g) => g.mode === "enforce").map((g) => `«${g.title}»`);
  const end = active.length ? `сами действуют только ${active.join(", ")}`
    : items.some((g) => g.mode === "observe") ? "сами правила ничего не меняют" : "сейчас все правила выключены";
  return "Правила Офиса подсказывают, какую карточку пора закрыть или вернуть в очередь и какое действие агента опасно; "
    + end + ".";
}

/** Режим правила в момент записи: последняя смена режима до неё. История новыми вперёд. */
const modeAt = (history, hit) => history.find((c) => c.guard_key === hit.guard_key && c.at <= hit.at)?.mode;

/** Чем кончилась подсказка о карточке. cards — незакрытые карточки, null — узнать не удалось. */
function cardOutcome(hit, cards) {
  if (!cards || !hit.task_id) return { result: null };
  const card = cards[cardKey(hit)];
  if (!card) return { result: "Карточка закрыта", tone: "good" };
  if (hit.action === "janitor_return_to_pool" && card.held) return { result: "Исполнитель есть", tone: "good" };
  if (hit.action === "janitor_set_waiting" && card.waits) return { result: "Срок указан", tone: "good" };
  return { result: "Ещё открыта", tone: "warning", attention: true };
}

function hitEntry(hit, { items, history, cards }) {
  const mode = modeAt(history, hit);
  const title = items.find((g) => g.guard_key === hit.guard_key)?.title ?? hit.guard_key;
  const outcome = HINTS[hit.action] ? cardOutcome(hit, cards)
    : mode === "enforce" ? { result: "Остановлено", tone: "critical" }
      : { result: mode ? "Только записано" : null };
  return {
    at: hit.at, who: hit.who, ...outcome,
    what: HINTS[hit.action] ?? `Правило «${title}» против: ${ACTIONS[hit.action] ?? "действие агента"}`,
    card: hit.room && hit.task_id ? () => cardLink(hit.room, hit.task_id, hit.title) : null, cardId: hit.task_id,
    details: () => [facts(["Точное время", exactTime(hit.at)], ["Причина", hit.reason], ["Правило", title],
      ["Режим правила", mode && word(mode)], ["Карточка", hit.title], ["Номер карточки", hit.task_id],
      ["Коды", [hit.guard_key, hit.action, hit.actor].join(" · ")])],
  };
}

function changeEntry(change, { items }, reload) {
  const current = items.find((g) => g.guard_key === change.guard_key);
  const title = current?.title ?? change.guard_key;
  return {
    at: change.at, who: agentName(change.changed_by), result: word(change.mode),
    what: `${change.rollback_of ? "Возвращён прежний режим правила" : "Изменён режим правила"} «${title}»`,
    details: () => [facts(["Точное время", exactTime(change.at)], ["Причина", change.reason],
      ["Было", change.prev_mode && word(change.prev_mode)], ["Стало", word(change.mode)],
      ["Коды", `${change.guard_key} · версия ${change.version}`]), rollback(change, current, reload)].filter(Boolean),
  };
}

/** Одинаковые записи подряд становятся одной строкой; нерешённые остаются отдельными. */
function fold(entries) {
  const groups = [];
  for (const entry of entries) {
    const last = groups.at(-1)?.[0];
    const same = last && !entry.attention && ["what", "who", "result"].every((name) => last[name] === entry[name]);
    if (same) groups.at(-1).push(entry);
    else groups.push([entry]);
  }
  return groups;
}

function row(group) {
  const [first] = group;
  const cards = new Set(group.map((entry) => entry.cardId).filter(Boolean));
  return {
    ...first, count: group.length,
    // ключ по самой старой записи: новое повторение не закрывает раскрытую строку
    key: `${group.at(-1).at}|${first.what}|${group.at(-1).cardId ?? ""}`,
    card: cards.size > 1 ? `${cards.size} ${plural(cards.size, "карточка", "карточки", "карточек")}` : first.card?.(),
    details: () => group.length === 1 ? first.details() : group.map((entry) =>
      h("section", {}, entry.card ? h("p", {}, entry.card()) : null, ...entry.details())),
  };
}

/** Состояние карточек берётся с доски Офиса: на ней стоят все незакрытые. */
async function openCards(hits) {
  if (!hits.some((hit) => hit.task_id && HINTS[hit.action])) return {};
  const wanted = new Set(hits.map(cardKey));
  try {
    const { items } = await api.boardQueue();
    return Object.fromEntries(items.filter((item) => wanted.has(cardKey(item)))
      .map((item) => [cardKey(item), { held: Boolean(item.holder), waits: Boolean(item.waiting_until) }]));
  } catch {
    return null; // без доски журнал всё равно читается: итог подсказок останется пустым
  }
}

export function guardLogView(root) {
  let onlyOpen = false;
  let setup = false;
  const opened = new Set();
  return liveView(root, async () => {
    const guards = await api.guards();
    return { ...guards, cards: guards.available ? await openCards(guards.hits) : null };
  }, (data, reload) => {
    if (!data.available) {
      return [h("div", { class: "page jr-page" }, journalHead("Журнал правил"),
        h("p", { class: "muted" }, `Правила появятся с этапом ${data.stage}.`))];
    }
    // первые версии правил создаёт сама система: владельцу они ничего не говорят
    const changes = data.history.filter((change) => change.changed_by !== "system")
      .map((change) => changeEntry(change, data, reload));
    let hits = data.hits.map((hit) => hitEntry(hit, data));
    let boardFailed = !data.cards;
    let next = data.hits_next;
    let loading = false;
    let failure = null;
    const table = journalTable({ label: "Журнал правил", opened, more: () => void older() });
    const settings = guardSettings(data.items, reload);
    const filter = h("button", { type: "button", class: "plain", onclick: () => { onlyOpen = !onlyOpen; paint(); } });
    const tune = h("button", { type: "button", class: "text", onclick: () => { setup = !setup; paint(); } },
      "Настроить правила");

    async function older() {
      if (loading || !next) return;
      loading = true;
      failure = null;
      try {
        const page = await api.guards(next);
        const cards = await openCards(page.hits);
        boardFailed ||= !cards;
        hits = [...hits, ...page.hits.map((hit) => hitEntry(hit, { ...data, cards }))];
        next = page.hits_next;
      } catch (error) {
        failure = error;
      }
      loading = false;
      paint();
    }

    function paint() {
      const entries = [...hits, ...changes].sort((a, b) => (a.at < b.at ? 1 : -1));
      const waiting = entries.filter((entry) => entry.attention);
      const shown = onlyOpen ? waiting : entries;
      // пока прочитаны не все записи, число неполное
      filter.textContent = `Требуют внимания: ${waiting.length}${next ? "+" : ""}`;
      filter.setAttribute("aria-pressed", String(onlyOpen));
      tune.setAttribute("aria-expanded", String(setup));
      settings.hidden = !setup;
      table.set(fold(shown).map(row));
      if (failure) {
        table.note(failure.message, " ", h("button", { type: "button", class: "text", onclick: () => void older() }, "Повторить"));
        return;
      }
      table.note(next ? "Загружаю ещё… "
        : !shown.length && (onlyOpen ? "Сейчас ничего не требует внимания. " : "Правила пока ничего не заметили. "),
      boardFailed && "Не удалось узнать, закрыты ли карточки. Обновите страницу.");
      if (next) table.watch();
    }
    paint();
    return [h("div", { class: "page jr-page" },
      journalHead("Журнал правил", h("p", {}, about(data.items)), h("div", { class: "jr-tools" }, filter, tune)),
      settings, table.root)];
  });
}
