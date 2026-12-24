import { api } from "../api.js";
import { h } from "../dom.js";
import { deviceInfo } from "./connectorDevices.js";

const note = text => h("p", {class:"muted"}, text);
const button = (text, onclick, cls = "") => h("button", {type:"button", class:cls, onclick}, text);

export function telegramAccounts(row, view, states) {
  const connect = (id, label) => h("a", {class:"connector-start", href:row.connect + "/" + id,
    target:"_blank", rel:"noreferrer", onclick:() => { view.key = "telegram"; }}, label);
  const items = row.accounts.map(({name, state, active, id, revision}) => {
    const info = deviceInfo({key:"telegram"});
    info.classList.add("wa-account");
    info.dataset.tone = state === "connected" ? "ok" : "off";
    info.querySelector("summary").replaceChildren(h("span", {}, name), h("span", {}, states[state] || states.unknown));
    if (row.connect && state !== "connected") info.append(connect(id, "Подключить заново"));
    if (!active) return info;
    const question = h("div", {class:"connector-confirm", hidden:true});
    const stop = button("Отключить", () => {
      stop.hidden = true;
      question.hidden = false;
      cancel.focus();
    }, "danger");
    const cancel = button("Отмена", () => { question.hidden = true; stop.hidden = false; stop.focus(); });
    const yes = button("Подтвердить отключение", async () => {
      if (view.busy) return;
      view.busy = cancel.disabled = yes.disabled = true;
      try {
        await api.telegramRevoke(id, revision);
        view.saved("telegram", "Аккаунт «" + name + "» отключён в Вере. История сохранена.");
      } catch {
        view.saved("telegram", "Отключение не подтверждено. Проверьте состояние аккаунта.");
      }
    }, "danger");
    question.append(h("strong", {}, "Отключить «" + name + "» в Вере?"),
      note("История сохранится. Другие аккаунты продолжат работать. Завершить сеанс в Telegram можно в разделе «Устройства»."),
      h("div", {class:"connector-line"}, cancel, yes));
    info.append(stop, question);
    return info;
  });
  return [note("Вход открывается в отдельной вкладке. После входа обновите статус."),
    ...items, h("div", {class:"connector-line"}, row.connect && connect("new", "Добавить ещё Telegram"),
      button("Проверить статус", () => view.check("telegram")))];
}
