/** «Подключить источник»: токен Slack проверяется до записи и не возвращается на экран. */
import { api, box, h, input, label, form, toast, sub } from "../kit.js";

const page = (source, title) => h("a", {
  href: `https://dima.veranda.my/api/${source}/start`, target: "_blank", rel: "noopener",
}, title);

export function connectView(root) {
  const token = input("xoxb-…", { type: "password", autocomplete: "off", maxLength: 300, required: true });
  root.replaceChildren(h("div", { class: "page" }, h("h1", {}, "Подключить источник"),
    h("section", {}, h("h2", {}, "Slack"), form("Проверить и подключить", async () => {
      const result = await api("vera/connect/slack", { token: token.value.trim() });
      token.value = "";
      toast(`Slack подключён: ${result.team || "рабочее пространство"}`);
    }, label("Токен бота", token, "Токен проверяется до сохранения и хранится в базе зашифрованным."))),
    box("stack", h("h2", {}, "Telegram и Instagram"),
      h("small", {}, "Вход по коду и паролю пока на прежних страницах: ", page("telegram", "Telegram"), " и ",
        page("instagram", "Instagram"), "."))));
  return { refresh: () => true };
}
