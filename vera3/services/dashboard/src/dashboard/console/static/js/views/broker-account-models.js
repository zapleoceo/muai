/** Модели, о которых сообщает сам аккаунт подписки, рядом с каталогом Брокера. */
import { box, h, stamp, sub } from "../kit.js";

const bare = id => id.slice(id.indexOf("/") + 1);

const line = (title, ids) => ids.length > 0 && h("p", { class: "bam-line" },
  h("b", {}, title), " ", h("span", {}, ids.map(bare).join(", ")));

export function accountModels(account) {
  const listed = account.account_models;
  // An older Broker sends no list; a new sign-in has none until its first read.
  if (!Array.isArray(listed?.models)) return sub("Для текущего входа списка моделей пока нет.");
  const current = listed.current === true;
  const ids = test => listed.models.filter(test).map(model => model.id);
  const missing = Array.isArray(listed.missing) ? listed.missing : [];
  return h("section", { class: "bam", "aria-label": "Модели аккаунта" },
    box("row between wrap", h("h3", {}, current ? "Модели аккаунта" : "Последний известный список"),
      sub((current ? "Проверено " : "От ") + stamp(listed.checked_at))),
    !current && sub("Доступность сейчас не подтверждена."),
    // Only this account's own run counts as a proof; the catalog status is common to all accounts.
    line("Проверены запуском на этом аккаунте", ids(model => model.proven_at)),
    line(current ? "Предлагает аккаунт, запуском не проверены" : "Предлагал аккаунт, запуском не проверены",
      ids(model => !model.proven_at && model.catalog !== "absent")),
    line("Нет в каталоге Брокера", ids(model => model.catalog === "absent")),
    line(current ? "В каталоге, но аккаунт не предлагает" : "В каталоге, но в том списке не было", missing));
}
