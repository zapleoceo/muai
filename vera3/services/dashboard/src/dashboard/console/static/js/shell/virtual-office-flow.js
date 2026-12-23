/** Списки сводки: весь поток карточек от неразобранных до закрытых. Закрытые подгружаются страницами. */
import { api } from "../api.js";
import { cardView, flowStage, openCards } from "./virtual-office-model.js";

export const FLOW = {
  total:{label:"открыто", title:"Все открытые карточки"},
  new:{label:"никто не взял", title:"Никто не взял", group:"new"},
  work:{label:"в работе", title:"В работе", group:"work"},
  wait:{label:"ждут", title:"Ждут", group:"waiting"},
  problems:{label:"проблемы", title:"Проблемы", group:"stuck"},
  closed:{label:"закрыто за сутки", title:"Закрытые, новые сверху", group:"done"},
};

export const flowCards = (board, key) =>
  openCards(board).filter(item => key === "total" || flowStage(item) === key).map(cardView);

export function closedCards(changed) {
  let items = new Map(), next = null, state = "idle", run = 0;
  async function load(area) {
    if (state === "loading") return;
    const id = run;
    state = "loading";
    changed();
    try {
      const page = await api.queueCompleted(next, area === "all" ? {} : {area});
      if (id !== run) return;
      for (const item of page.items) items.set(JSON.stringify([item.room, item.task_id]), cardView(item));
      next = page.next ?? null;
      state = "ready";
    } catch {
      if (id !== run) return;
      state = "error";
    }
    changed();
  }
  return {
    load,
    reset() { run++; items = new Map(); next = null; state = "idle"; },
    view(area) {
      return {
        cards:[...items.values()],
        empty:state === "error" ? "Закрытые карточки сейчас недоступны." : state === "ready" ? "Закрытых карточек нет." : "Загружаю…",
        more:state === "error" || next !== null ? {label:state === "error" ? "Повторить загрузку" : "Загрузить более ранние", run:()=>load(area)} : null,
      };
    },
  };
}
