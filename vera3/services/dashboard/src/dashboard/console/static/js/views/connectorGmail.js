/** Ящики Gmail: что Вера может в каждом и повторный вход в этот же ящик. */
import { box as group, h, sub } from "../kit.js";
import { connectLink } from "./connectorCard.js";

const access = box => {
  if (box.state === "expired") return "Доступ закончился";
  if (box.state === "inactive") return "Не опрашивается";
  if (box.can_mark) return "Может помечать прочитанными";
  return box.work ? "Рабочий, только чтение" : "Только чтение";
};

export function gmailMailboxes(row, view) {
  return h("ul", {class:"cn-list", "aria-label":"Ящики Gmail"}, ...row.mailboxes.map(box => {
    const link = row.connect && box.reconnect && connectLink(box.state === "expired" ? "Войти" : "Переподключить",
      row.connect + "/" + box.id, row.key, view, box.state === "expired" && !view.pending ? "primary" : "plain");
    if (link) link.setAttribute("aria-label", "Переподключить " + box.name);
    return h("li", {class:"cn-entry", "data-mailbox":box.id},
      group("copy", h("b", {}, box.name), sub(access(box))), link);
  }));
}
