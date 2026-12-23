/** Модели, о которых сообщает сам аккаунт подписки, рядом с каталогом Брокера. */
import { box, h, stamp, sub } from "../kit.js";

const STATES = { ready: "Подключены", unverified: "В каталоге, не проверены", new: "Нет в каталоге" };
const bare = id => id.slice(id.indexOf("/") + 1);

const line = (title, ids) => ids.length > 0 && h("p", { class: "bam-line" },
  h("b", {}, title), " ", h("span", {}, ids.map(bare).join(", ")));

export function accountModels(account) {
  const listed = account.account_models;
  // An older Broker sends no list; a failed first read has none either.
  if (!Array.isArray(listed?.models)) return sub("Аккаунт ещё не сообщил свои модели.");
  const missing = Array.isArray(listed.missing) ? listed.missing : [];
  return h("section", { class: "bam", "aria-label": "Модели аккаунта" },
    box("row between wrap", h("h3", {}, "Модели аккаунта"), sub("Проверено " + stamp(listed.checked_at))),
    ...Object.entries(STATES).map(([state, title]) =>
      line(title, listed.models.filter(model => model.state === state).map(model => model.id))),
    line("В каталоге, но аккаунт не предлагает", missing),
    sub("Список сообщает сама подписка. Модель заработает после проверки в «Моих моделях»."));
}
