/** Сессии исполнителей: полоса лимита и карточка сессии. */
import { h } from "../dom.js";
import { when } from "../format.js";
import { icon } from "../kit.js";
import { avatar, ownFace } from "../portraits.js";
import { missingLine } from "./agent-accounts.js";
import { presenceWord } from "./agent-presence.js";
import { facts } from "./agent-record.js";
import { accountTitle, ago } from "./agents-screen-data.js";

export function bar(w) {
  const used = w.percent_used;
  return h("div", { class: "ag-window", "data-mismatch": w.mismatch ? "1" : null },
    h("span", {}, w.window), used != null && h("progress", { max:100, value:Math.max(0,100-used), "aria-label":w.window+" · остаток" }),
    h("small", {}, (used == null ? "Остаток неизвестен" : "Осталось " + Math.max(0, 100 - Math.round(used)) + "% · использовано " + Math.round(used) + "%")
      + (w.resets_at ? " · сброс " + when(w.resets_at) : "")
      + (w.mismatch ? " · сбросы у сессий расходятся" : "")));
}

export function sessionCard(s, now, open) {
  const g = s.account;
  const environment = [s.runtime, s.machine].filter(Boolean).join(" · ");
  return h("details", { class: "ag-node ag-session", "data-key": s.reference, "data-alive": String(s.alive) },
    h("summary", { class: "ag-node-head" }, avatar(ownFace(s.actor?.agent), s.model),
      h("span", { class: "ag-node-copy" }, h("strong", {}, s.label),
        s.currentTask && h("small", {}, s.currentTask.label),
        h("small", {}, environment || "Окружение не указано"),
        h("small", { class: "ag-state", "data-alive": String(s.alive) },
          presenceWord(s))),
      icon("next", 14)),
    h("div", { class: "ag-node-body" }, facts([
      ["Сессия", s.session_name || "Не передана"],
      ["Модель или версия клиента", s.model ? [s.model, s.effort].filter(Boolean).join(" · ") : "Не передана"],
      ["Машина", s.machine || "Не указана"],
      ["Среда", s.runtime || "Не указана"],
      ["Аккаунт", accountTitle(g) || "Не подтверждён"],
      ...(!g?.windows?.length ? [["Остаток лимита", "Нет данных"]] : []),
      ["Карточки в работе", String(s.cards_in_work ?? 0)],
      ...(s.room_at ? [["Активность в Офисе", ago(s.room_at, now)]] : []),
      ...(g ? [["Субагенты", s.stale || s.subagents == null ? "Не сообщены" : String(s.subagents)]] : []),
    ]),
    s.work?.length ? h("ul", { class: "bare ag-work" }, ...s.work.map(t => h("li", { "data-key": `${t.room}:${t.task_id}` },
      h("button", { class: "text", type: "button", onclick: () => open("task", { room: t.room, taskId: t.task_id }) }, t.title)))) : null,
    missingLine(s)));
}
