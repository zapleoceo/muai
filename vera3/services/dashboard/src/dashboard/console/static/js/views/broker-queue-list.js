/** Брокер → Цепочки: список цепочек и архив. */
import { button, h } from "../kit.js";
import { chainName } from "./broker-labels.js";
import { KIND, activeSettings, archived, named, requestName } from "./broker-queue-calc.js";

/** Рисует список из `screen.state`; выбор строки идёт через `screen.select`. */
export function renderList(screen) {
  const { state, list } = screen;
  if (screen.fixed) return;
  const archivedCount = state.queues.filter(archived).length;
  const visible = state.showArchive ? state.queues : state.queues.filter(q => !archived(q));
  list.replaceChildren(...visible.map(q => {
    const active = activeSettings(q);
    return h("button", { type: "button", class: "bq-row" + (state.current?.name === q.name ? " bq-on" : ""),
      onclick: () => screen.select(q.name) },
      h("strong", {}, chainName(q.name)),
      h("small", {}, named(q.name) && h("span", { class: "bq-key" }, q.name), named(q.name) && " · ",
        !active ? "Выключена" : q.kind === "agent" ? KIND.agent : requestName(active.capability)));
  }));
  if (archivedCount) list.append(button(state.showArchive ? "Скрыть архив" : "Архив · " + archivedCount, () => {
    state.showArchive = !state.showArchive;
    if (!state.showArchive && state.current && archived(state.current)) void screen.select(visible.find(q => !archived(q))?.name);
    else renderList(screen);
  }, "plain bq-archive"));
}
