import { h } from "../dom.js";

export const rowKey = s => s.id ? s.key + "-" + s.id : s.key;
export const descriptions = {
  listener: ["Listener", "Статус устройства в пульте.", "Для старых установок без кода статус устройства неизвестен. Голосовой сервис работает отдельно."],
  whatsapp: ["Личный аккаунт", "Приём сообщений на сервере, даже когда ноутбук выключен.",
    "Подключите WhatsApp с телефона через QR-код в пульте."],
  telegram: ["Личный аккаунт", "Новые сообщения из диалогов Telegram.",
    "Введите номер основного аккаунта в защищённой форме. После входа можно добавить другие аккаунты."],
  gmail: ["Аккаунт Google", "Проверка почты в подключённых ящиках.",
    "Выберите нужный ящик в Google и разрешите доступ. Если вход отменён или срок подтверждения истёк, откройте форму заново."],
  slack: ["Участник рабочего пространства", "Каналы и ответы в обсуждениях Slack.",
    "Используйте пользовательский доступ в защищённой форме Веры. Доступ бота не подходит."],
};
export const states = {
  online:"На связи", silent:"Нет свежего сигнала", unlisted:"Нет привязки к пульту", unverified:"Ждём сигнал",
  new:"Не подключён", inactive:"Отключён", connected:"Подключён", partial:"Часть аккаунтов недоступна",
  expired:"Нужен повторный вход", error:"Сбой связи", unknown:"Статус недоступен",
  disconnected:"Нет связи", stale:"Нет свежего сигнала", pairing:"Ждёт привязки", connecting:"Идёт проверка",
  unsupported:"Пока недоступен",
  replaced:"Уступает Zalo в браузере",
};
export const attention = s => ["expired","error","partial","unknown","stale","disconnected","pairing"].includes(s.state);
export const connected = s => ["connected","partial","online"].includes(s.state);
export const btn = (title, onclick, cls = "") => h("button", {type:"button", class:cls, onclick}, title);
export const line = (...children) => h("div", {class:"connector-line"}, ...children);
export const note = text => h("p", {class:"muted"}, text);
