/** Ящики Gmail: что Вера может в каждом и повторный вход в этот же ящик. */
import { h } from "../dom.js";

const access = box => {
  if (box.state === "expired") return "Доступ закончился";
  if (box.state === "inactive") return "Не опрашивается";
  if (box.can_mark) return "Может помечать прочитанными";
  return box.work ? "Рабочий, только чтение" : "Только чтение";
};

export function gmailMailboxes(row, view) {
  return h("ul", {class:"mailboxes", "aria-label":"Ящики Gmail"}, ...row.mailboxes.map(box =>
    h("li", {"data-mailbox":box.id},
      h("div", {}, h("strong", {}, box.name), h("span", {class:"muted"}, access(box))),
      row.connect && box.reconnect && h("a", {href:row.connect + "/" + box.id, target:"_blank", rel:"noreferrer",
        class:"connector-start", "aria-label":"Переподключить " + box.name,
        onclick:() => {
          view.pending = view.key = row.key;
          view.render();
        }}, "Переподключить"))));
}
