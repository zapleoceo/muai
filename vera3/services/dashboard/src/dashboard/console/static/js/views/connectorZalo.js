/** Только OA. Личный вход: connectorZaloPersonal.js. */
import { api } from "../api.js";
import { box, button, h } from "../kit.js";
import { facts, note } from "./connectorRow.js";

const link = (title, href) => h("a", {href, target:"_blank", rel:"noreferrer noopener"}, title);
const issues = {
  denied:"Zalo отклонил доступ. Проверьте права приложения и получите новый OA Access Token.",
  rejected:"Zalo не подтвердил доступ. Проверьте права на сведения об OA и повторите проверку.",
  timeout:"Zalo не ответил за 8 секунд. Повторите проверку.",
  unavailable:"Нет подтверждения от Zalo. Проверьте сеть и повторите попытку.",
  format:"Вставьте OA Access Token целиком, без кавычек и пробелов.",
  setup:"Для подключения нужно настроить шифрование на сервере.",
  conflict:"Подключение изменилось. Обновите статус перед повтором.",
  renew:"Для проверки нужен новый OA Access Token.",
};
const revokeNote = "Чтобы отозвать права у самого приложения, откройте OA Manager, выберите нужный OA и отмените доступ приложения в списке авторизованных приложений.";

export function zaloDetails(s, view) {
  const start = (text, mode, cls = "plain") => button(text, () => view.edit(mode, s), cls);
  let hint = "Подключить можно только официальный аккаунт организации. Нужны права администратора OA и приложения Zalo.";
  const actions = [];
  if (s.version == null) hint = "Не удалось прочитать состояние OA. Обновите статус.";
  else {
    if (s.state === "unknown") hint = "Сохранённый доступ недоступен. Замените его или удалите из Веры.";
    if (s.state === "connected") hint = "При последней проверке Zalo подтвердил доступ к сведениям об OA.";
    if (s.state === "stale") hint = "С последней проверки прошло более пяти минут. Проверьте доступ к OA заново.";
    if (s.state === "expired") hint = "Срок закончился. Получите новый OA Access Token.";
    if (s.state === "inactive") hint = "Доступ удалён из Веры. " + revokeNote;
    if (s.issue && (s.state === "error" || s.issue === "denied")) hint = issues[s.issue];
    if (!s.ready) hint = issues.setup;
    const usable = s.stored && !["expired", "unknown"].includes(s.state);
    if (s.ready) actions.push(usable && start("Проверить доступ", "check"),
      start(s.stored || s.state === "expired" ? "Переподключить OA" : "Подключить OA", "connect", usable ? "plain" : "primary"));
    if (s.stored) actions.push(start("Отключить", "revoke", "plain danger"));
  }
  const scope = note("Только проверка доступа. Сообщения не загружаются и не отправляются. " + (s.personal === "separate"
      ? "Личные чаты подключаются отдельно, в строке «Личный Zalo»."
      : "Личные чаты подключить нельзя: вход через Zalo Social не открывает переписку."));
  return {actions, body:[h("p", {}, hint), !s.stored && scope], details:[s.stored && scope,
    facts(s.last_seen ? [["Последняя проверка", new Date(s.last_seen).toLocaleString("ru-RU")]] : [])]};
}

function guide(input) {
  return h("div", {class:"connector-confirm"},
    h("p", {}, "1. В ", link("Zalo for Developers", "https://developers.zalo.me/tools/explorer"),
      " выберите «Công cụ & Hỗ trợ» → API Explorer. Нужны права администратора приложения и OA."),
    h("p", {}, "2. Выберите приложение → OA Access Token → нужный OA. Проверьте права. Для проверки нужна только информация об OA. Если не согласны, отмените вход."),
    h("p", {}, "3. После разрешения вставьте OA Access Token сюда. Не вводите пароль, код входа или Refresh Token. Не отправляйте токен в чат."),
    h("label", {}, "OA Access Token", input),
    note("Вера сохранит токен зашифрованным только после проверки. Он действует до 25 часов с выдачи. Для продления нужен новый токен."));
}

export function zaloForm(view) {
  const {mode, row} = view.editing;
  const connect = mode === "connect", revoke = mode === "revoke";
  const title = revoke ? "Отключить Zalo OA?" : connect ? "Подключение Zalo OA" : "Проверка доступа к Zalo OA";
  const label = revoke ? "Подтвердить отключение" : connect ? "Проверить и сохранить" : "Проверить сейчас";
  const input = h("input", {type:"password", autocomplete:"off", spellcheck:false, required:true, maxLength:4096});
  const submit = h("button", {type:"submit", class:revoke ? "plain danger" : "primary"}, label);
  const cancel = button("Отмена", () => { input.value = ""; view.edit(null); }, "plain");
  const error = h("p", {role:"alert", class:"error"});
  const form = h("form", {class:"connector-form", autocomplete:"off"},
    h("h3", {}, title), connect && guide(input),
    !connect && !revoke && note("Вера запросит у Zalo только сведения об OA. При отказе в доступе недействительный токен будет удалён."),
    revoke && h("p", {}, "Вера удалит сохранённый токен. Это не отменяет права приложения в Zalo."),
    revoke && note(revokeNote), revoke && link("Открыть OA Manager", "https://oa.zalo.me/manage/oa"),
    error, box("toolbar", submit, cancel));
  form.onsubmit = async event => {
    event.preventDefault();
    if (view.busy) return;
    view.busy = input.disabled = submit.disabled = cancel.disabled = true;
    submit.textContent = revoke ? "Удаляем…" : "Проверяем…";
    error.textContent = "";
    const data = {version:row.version};
    if (connect) data.token = input.value;
    if (revoke) data.confirmed = true;
    input.value = "";
    let result;
    try {
      ({result} = await api.zalo(mode, data));
    } catch {
      result = "network";
    } finally {
      view.busy = false;
      delete data.token;
    }
    if (result === "verified" || result === "revoked" || !connect || ["conflict","network"].includes(result)) {
      const success = result === "verified" ? "Доступ к Zalo OA проверен." :
        result === "revoked" ? "Доступ к Zalo OA удалён из Веры." : "";
      view.saved("zalo", success || issues[result] || "Операция не подтверждена. Проверьте статус Zalo OA.");
      return;
    }
    input.disabled = submit.disabled = cancel.disabled = false;
    error.textContent = (issues[result] || issues.unavailable) + " Токен не сохранён.";
    submit.textContent = "Повторить проверку";
    input.focus();
  };
  return form;
}
