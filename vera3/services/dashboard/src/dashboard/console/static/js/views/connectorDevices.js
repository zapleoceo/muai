import { api } from "../api.js";
import { h } from "../dom.js";

const origins = {
  gmail:["Облако", "Google API"], slack:["Облако", "Slack Web API"],
  trello:["Облако", "Trello REST API"], instagram:["Сервер", "Клиент Instagram"],
  telegram:["Сервер", "Telegram MTProto"], whatsapp:["Acer", "Связанное устройство WhatsApp"],
  zalo:["Не определено", "Нет интеграции"],
};
const muted = text => h("p", {class:"muted"}, text);
const button = (label, onclick) => h("button", {type:"button", onclick}, label);

export function deviceInfo(s) {
  const [place, source] = origins[s.key] || [s.name || "Устройство не указано", "Клиент Listener"];
  const facts = [["Устройство", place], ["Источник", source]];
  if (s.key === "listener") {
    facts.push(["Доверие", s.trusted ? "Подтверждено владельцем" : s.state === "inactive"
      ? "Отозвано" : "Нет подтверждённого сигнала"]);
    if (s.os) facts.push(["Система",s.os]);
    if (s.model) facts.push(["Модель",s.model]);
    if (s.client) facts.push(["Версия клиента",s.client]);
  }
  if (s.last_seen) facts.push([s.key === "listener" || s.key === "whatsapp" ? "Последняя связь" : "Последний опрос",
    new Date(s.last_seen).toLocaleString("ru-RU")]);
  return h("details", {class:"connector-device"},
    h("summary", {}, place + " · " + source),
    h("dl", {}, ...facts.flatMap(([k,v]) => [h("dt", {}, k), h("dd", {}, v)])));
}

export function deviceActions(s, view) {
  if (!s.id) return null;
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
    approve && muted("На своём компьютере запустите vera-listener --device-code. Введите код только с этого компьютера. Подтверждение относится к статусу устройства в пульте."),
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
