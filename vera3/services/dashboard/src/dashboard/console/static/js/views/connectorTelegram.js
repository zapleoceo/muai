import { api } from "../api.js";
import { connectorLabel, connectorStatus } from "../connector-states.js";
import { accountItem } from "./connectorAccounts.js";
import { connectLink } from "./connectorCard.js";
import { deviceFacts } from "./connectorDevices.js";

export function telegramAccounts(row, view) {
  const connect = (id, text) => row.connect && connectLink(text, row.connect + "/" + id, "telegram", view);
  const items = row.accounts.map(({name, state, active, id, revision}) => accountItem(
    {id, name, status:connectorStatus(state), text:connectorLabel(state), facts:deviceFacts({key:"telegram"}),
      extra:[state !== "connected" && connect(id, "Подключить заново")]},
    active && {key:"telegram", title:"Отключить «" + name + "» в Вере?",
      text:"История сохранится. Другие аккаунты продолжат работать. Завершить сеанс в Telegram можно в разделе «Устройства».",
      run:() => api.telegramRevoke(id, revision).then(() => "Аккаунт «" + name + "» отключён в Вере. История сохранена.",
        () => "Отключение не подтверждено. Проверьте состояние аккаунта.")}, view));
  return {body:items, actions:[connect("new", "Добавить ещё Telegram")]};
}
