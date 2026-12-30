import { api } from "../api.js";
import { box, button, h } from "../kit.js";
import { facts, note } from "./connectorRow.js";

const origins = {
  gmail:["Облако", "Google API"], slack:["Облако", "Slack Web API"],
  telegram:["Сервер", "Telegram MTProto"], whatsapp:["Сервер", "Связанное устройство WhatsApp"],
  zalo_personal:["Сервер", "Неофициальный клиент zca-js"],
};

export function deviceFacts(s) {
  const [place, source] = origins[s.key] || [s.name || "Без привязки", "Клиент Listener"];
  const rows = [["Устройство", place], ["Источник", source]];
  const receiver = ["whatsapp", "zalo_personal"].includes(s.key);
  if (receiver && s.server && s.state !== "unknown") {
    rows.push(["Передано Вере", s.delivered], ["В очереди", s.pending]);
    if (s.earliest) rows.push(["Самое раннее сообщение", new Date(s.earliest).toLocaleString("ru-RU")]);
    if (s.latest) rows.push(["Самое новое сообщение", new Date(s.latest).toLocaleString("ru-RU")]);
  }
  if (s.key === "listener") {
    rows.push(["Доверие", !s.id ? "Устройство не подтверждено" : s.trusted ? "Подтверждено владельцем" : s.state === "inactive"
      ? "Отозвано" : "Нет подтверждённого сигнала"]);
    if (s.os) rows.push(["Система",s.os]);
    if (s.model) rows.push(["Модель",s.model]);
    if (s.client) rows.push(["Версия клиента",s.client]);
  }
  if (s.last_seen) rows.push([s.key === "listener" ? "Последний сигнал" : receiver ? "Последняя связь" : "Последний опрос",
    new Date(s.last_seen).toLocaleString("ru-RU")]);
  return facts(rows);
}

export function deviceActions(s, view) {
  const edit = (label, mode, cls = "plain") => button(label, () => view.edit(mode, s), cls);
  const add = button("Добавить ещё Listener", () => view.edit("approve"), "plain");
  if (!s.id) return {actions:s.state === "unknown" ? [] : [edit("Подтвердить устройство", "approve", "primary")]};
  return {actions:s.state === "inactive" ? [edit("Переподключить", "approve", "primary"), edit("Переименовать", "rename"), add]
    : [edit("Переименовать", "rename"), add, edit("Отключить от пульта", "disable", "plain danger")]};
}

export function deviceForm(view) {
  const {mode, row} = view.editing;
  const approve = mode === "approve", disable = mode === "disable";
  const input = (value = "", required = true) => h("input", {value, required, maxLength:40, autocomplete:"off"});
  const name = input(row?.name), model = input(row?.model, false), code = input();
  const title = disable ? "Отключить от пульта" : approve ? "Подтвердить устройство" : "Сохранить название";
  const submit = h("button", {type:"submit", class:disable ? "plain danger" : "primary"}, title);
  const cancel = button("Отмена", () => view.edit(null), "plain");
  const error = h("p", {role:"alert", class:"error"});
  const form = h("form", {class:"connector-form", "data-draft":""},
    h("h3", {}, row?.id ? row.title : "Добавить Listener"),
    disable && note("Пульт перестанет принимать сигнал этой установки. Передача голоса и другие устройства сохранятся."),
    approve && note("На своём ноутбуке откройте PowerShell. Если Listener установлен в стандартную папку, выполните команду ниже."),
    approve && h("code", {}, '& "$HOME\\.vera\\listener\\venv\\Scripts\\python.exe" -m vera_listener --device-code'),
    approve && note("Введите код только со своего компьютера. Не отправляйте его в чат."),
    approve && note("Голосовые поручения с этого компьютера Вера будет принимать как ваши, без вопроса об авторстве."),
    approve && h("label", {}, "Код установки", code),
    !disable && h("label", {}, "Имя устройства", name),
    !disable && h("label", {}, "Модель (необязательно)", model),
    !disable && note("Используйте короткое название без серийного номера и личных данных."),
    error, box("toolbar", submit, cancel));
  form.onsubmit = async event => {
    event.preventDefault();
    if (view.busy) return;
    const data = disable ? {confirmed:true} : {name:name.value.trim(), model:model.value.trim()};
    if (approve) {
      data.confirmed = true;
      data.code = code.value.trim().toLowerCase().replaceAll("-", "");
      if (!/^[0-9a-f]{32}$/.test(data.code)) {
        error.textContent = "Проверьте код установки.";
        return;
      }
    }
    error.textContent = "";
    view.busy = submit.disabled = cancel.disabled = true;
    try {
      const result = await api.listener(mode, row?.id, data);
      view.saved("listener-" + result.id, approve ? "Ждём сигнал Listener. Обновите статус через две минуты." :
        disable ? "Устройство отключено от пульта." : "Название сохранено.");
    } catch (err) {
      error.textContent = err.message.startsWith("Ошибка") ? "Проверьте код и название устройства." : err.message;
      view.busy = submit.disabled = cancel.disabled = false;
    }
  };
  return form;
}
