/** Один из нескольких аккаунтов сервиса: состояние, подробности и отключение с подтверждением на месте. */
import { button, h } from "../kit.js";
import { question, statusMark } from "./connectorRow.js";

/** @param account id, name, status, text, facts, extra — узлы под подробностями
 * @param stop key — сервис, title, text, run() → итог для владельца; без него отключать нечего */
export function accountItem({id, name, status, text, facts, extra = []}, stop, view) {
  const item = h("details", {class:"cn-account", "data-key":id},
    h("summary", {}, h("b", {}, name), statusMark(status, text)), facts, ...extra);
  if (!stop) return item;
  const start = button("Отключить", () => ask(true), "plain danger");
  const cancel = button("Отмена", () => ask(false), "plain");
  const yes = button("Подтвердить отключение", async () => {
    if (view.busy) return;
    view.busy = cancel.disabled = yes.disabled = true;
    view.saved(stop.key, await stop.run());
  }, "plain danger");
  const asked = question(stop.title, stop.text, cancel, yes);
  asked.hidden = true;
  function ask(on) {
    start.hidden = on;
    asked.hidden = !on;
    (on ? cancel : start).focus();
  }
  item.append(start, asked);
  return item;
}
