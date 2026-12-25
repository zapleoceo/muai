import { api } from "../api.js";
import { h } from "../dom.js";

const origins = {
  gmail:["Облако", "Google API"], slack:["Облако", "Slack Web API"],
  trello:["Облако", "Trello REST API"], instagram:["Сервер", "Клиент Instagram"],
  telegram:["Сервер", "Telegram MTProto"], whatsapp:["Сервер", "Связанное устройство WhatsApp"],
  zalo_personal:["Сервер", "Неофициальный клиент zca-js"],
};
const muted = text => h("p", {class:"muted"}, text);
const button = (label, onclick) => h("button", {type:"button", onclick}, label);

export function deviceInfo(s) {
  const [place, source] = origins[s.key] || [s.name || "Без привязки", "Клиент Listener"];
  const facts = [["Устройство", place], ["Источник", source]];
  const receiver = ["whatsapp", "zalo_personal"].includes(s.key);
  if (receiver && s.server && s.state !== "unknown") {
    facts.push(["Передано Вере", s.delivered], ["В очереди", s.pending]);
    if (s.earliest) facts.push(["Самое раннее сообщение", new Date(s.earliest).toLocaleString("ru-RU")]);
    if (s.latest) facts.push(["Самое новое сообщение", new Date(s.latest).toLocaleString("ru-RU")]);
  }
  if (s.key === "listener") {
    facts.push(["Доверие", !s.id ? "Устройство не подтверждено" : s.trusted ? "Подтверждено владельцем" : s.state === "inactive"
      ? "Отозвано" : "Нет подтверждённого сигнала"]);
    if (s.os) facts.push(["Система",s.os]);
    if (s.model) facts.push(["Модель",s.model]);
    if (s.client) facts.push(["Версия клиента",s.client]);
  }
  const seenAt = s.last_seen ? new Date(s.last_seen).toLocaleString("ru-RU") : null;
  const anonymousSignal = s.key === "listener" && !s.id && seenAt;
  if (seenAt && !anonymousSignal) {
    const label = s.key === "listener" ? "Последний сигнал" :
      receiver ? "Последняя связь" : "Последний опрос";
    facts.push([label, seenAt]);
  }
  return h("details", {class:"connector-device"},
    h("summary", {}, anonymousSignal ? "Последний сигнал · " + seenAt : place + " · " + source),
    h("dl", {}, ...facts.flatMap(([k,v]) => [h("dt", {}, k), h("dd", {}, v)])));
}

export function deviceActions(s, view) {
  if (!s.id) return s.state === "unknown" ? null :
    h("div", {class:"connector-line"}, button("Подтвердить устройство", () => view.edit("approve")),
      button("Проверить сигнал", () => view.check("listener")));
  const edit = (label, mode) => button(label, () => view.edit(mode, s));
  return h("div", {class:"connector-line"},
    edit("Переименовать", "rename"),
    s.state === "inactive" ? edit("Переподключить", "approve") : edit("Отключить от пульта", "disable"));
}

export function deviceForm(view) {
  const {mode, row} = view.editing;
  const approve = mode === "approve", disable = mode === "disable";
  const input = (value = "", required = true) => h("input", {value, required, maxLength:40, autocomplete:"off"});
  const name = input(row?.name), model = input(row?.model, false), code = input();
  const title = disable ? "Отключить от пульта" : approve ? "Подтвердить устройство" : "Сохранить название";
  const submit = h("button", {type:"submit", class:disable ? "danger" : "primary"}, title);
  const cancel = button("Отмена", () => view.edit(null));
  const error = h("p", {role:"alert", class:"error"});
  const form = h("form", {class:"connector-confirm connector-form"},
    h("strong", {}, row?.title || "Добавить Listener"),
    disable && muted("Пульт перестанет принимать сигнал этой установки. Передача голоса и другие устройства сохранятся."),
    approve && muted("На своём ноутбуке откройте PowerShell. Если Listener установлен в стандартную папку, выполните команду ниже."),
    approve && h("code", {}, '& "$HOME\\.vera\\listener\\venv\\Scripts\\python.exe" -m vera_listener --device-code'),
    approve && muted("Введите код только со своего компьютера. Не отправляйте его в чат."),
    approve && muted("Голосовые поручения с этого компьютера Вера будет принимать как ваши, без вопроса об авторстве."),
    approve && h("label", {}, "Код установки", code),
    !disable && h("label", {}, "Имя устройства", name),
    !disable && h("label", {}, "Модель (необязательно)", model),
    !disable && muted("Используйте короткое название без серийного номера и личных данных."),
    error, h("div", {class:"connector-line"}, cancel, submit));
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
      view.saved(result.id, approve ? "Ждём сигнал Listener. Обновите статус через две минуты." :
        disable ? "Устройство отключено от пульта." : "Название сохранено.");
    } catch (err) {
      error.textContent = err.message.startsWith("Ошибка") ? "Проверьте код и название устройства." : err.message;
      view.busy = submit.disabled = cancel.disabled = false;
    }
  };
  return form;
}
