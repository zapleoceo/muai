/** Списки сводки: каждое число открывает ровно те записи, которые посчитало. */
import { api } from "../api.js";
import { when } from "../format.js";
import { eventWindow } from "../views/vera-event.js";
import { channels } from "../views/inbox-questions.js";
import { cardView, flowStage, openCards } from "./virtual-office-model.js";

export const FLOW = {
  inbox:{label:"входящих ждут решения", title:"Входящие ждут решения"},
  total:{label:"открыто", title:"Все открытые карточки"},
  new:{label:"никто не взял", title:"Никто не взял", group:"new"},
  work:{label:"в работе", title:"В работе", group:"work"},
  wait:{label:"ждут", title:"Ждут", group:"waiting"},
  problems:{label:"проблемы", title:"Проблемы", group:"stuck"},
  closed:{label:"закрыто за сутки", title:"Закрыто за сутки", group:"done"},
};

const shortfall = (shown, total) => Number.isInteger(total) && total > shown
  ? `Показаны последние ${shown} из ${total}, остальные — в штатном окне.` : null;

export const flowCards = (board, key) =>
  openCards(board).filter(item => key === "total" || flowStage(item) === key).map(cardView);

/** Из ответа остаются только номер, заголовок, канал и время: текст письма виджету не нужен. */
export const inboxEntries = items => (items ?? []).filter(item => item.event_number)
  .map(({event_number, title, source, at}) => ({id:event_number, title, source, at}));

export function inboxList(inbox) {
  const cards = (inbox?.entries ?? []).map(({id, title, source, at}) => ({room:"inbox", id, title:title || "Входящее №" + id,
    word:[channels[source] ?? source, when(at)].filter(Boolean).join(" · "), stage:"waiting", open:() => eventWindow(id)}));
  return {cards, fact:shortfall(cards.length, inbox?.undecided),
    empty:!inbox ? "Неизвестно: входящие сейчас недоступны." : inbox.undecided ? "Список сейчас не получен." : "Все входящие разобраны."};
}

export function closedCards(changed) {
  let page = null, state = "idle", run = 0;
  async function load(area) {
    const id = ++run;
    state = "loading";
    changed();
    try {
      const view = await api.queue("done", area === "all" ? null : area);
      if (id !== run) return;
      page = {cards:view.items.filter(item => item.closed_24h).map(cardView), total:view.done_day?.[area], at:view.generated_at};
      state = "ready";
    } catch {
      if (id !== run) return;
      state = "error";
    }
    changed();
  }
  return {
    load,
    reset() { run++; page = null; state = "idle"; },
    view(area) {
      const cards = page?.cards ?? [];
      return {
        cards, fact:page && shortfall(cards.length, page.total),
        source:"Задачи · " + (page ? when(page.at) : "время неизвестно"),
        empty:state === "error" ? "Закрытые карточки сейчас недоступны." : state === "ready" ? "За сутки ничего не закрыто." : "Загружаю…",
        more:state === "error" ? {label:"Повторить загрузку", run:() => load(area)} : null,
      };
    },
  };
}
