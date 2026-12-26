import { h } from "../dom.js";
import { icon } from "../kit.js";
import { deviceActions, deviceInfo } from "./connectorDevices.js";
import { zaloDetails } from "./connectorZalo.js";
import { PERSONAL_ZALO, personalZaloDetails } from "./connectorZaloPersonal.js";
import { gmailMailboxes } from "./connectorGmail.js";
import { telegramAccounts } from "./connectorTelegram.js";
import { refusedNote, whatsappAccounts } from "./connectorWhatsApp.js";

import { rowKey, descriptions, states, attention, connected, btn, line, note } from "./connectorCatalog.js";

function hint(s, guide) {
  if (s.state === "unknown") return "Не удалось прочитать состояние. Обновите статус, прежде чем менять доступ.";
  if (s.key === "listener") {
    if (s.state === "online") return "Имя устройства появится после подтверждения установки.";
    if (s.state === "silent") return "Больше пяти минут без сигнала. Проверьте сеть и запуск Listener, затем обновите статус.";
    if (s.state === "unlisted" && s.last_received) return "Последние данные Listener получены " +
      new Date(s.last_received).toLocaleString("ru-RU") +
      ". Они могли прийти из очереди. Для проверки связи нужен Listener 0.1.2 или новее.";
    if (s.state === "unlisted") return "Пульт ещё не получал сигнал. Проверьте запуск Listener версии 0.1.2 или новее и обновите статус через две минуты.";
    if (s.state === "inactive") return "Для повторного подключения нужен код этой же установки.";
    if (s.state === "stale") return "Проверьте сеть и запустите Listener. Устройство восстановит связь автоматически.";
    if (s.state === "unverified") return "Запустите Listener на этом устройстве и обновите статус через две минуты.";
    return s.trusted ? "Подпись установки проверена." : guide;
  }
  if (s.key === "whatsapp") {
    if (!s.server) return "Серверная привязка пока недоступна.";
    if (s.delivery_error) return "Доставка задерживается. Приёмник повторит попытку автоматически.";
    if (s.state === "connected") return "Сведения о доступной истории — в данных устройства. Для отключения выйдите из связанного устройства на телефоне.";
    if (s.state === "connecting") return "Устанавливаем связь. Обновите статус через несколько секунд.";
    if (s.linked) return "Проверьте связанные устройства на телефоне и обновите статус.";
    return guide;
  }
  if (!s.connect) return "Вход недоступен. Для подключения нужна настройка сервера.";
  if (s.state === "partial") return "Работают " + s.usable + " из " + s.active + ". Войдите ещё раз в ящики, которым нужен доступ.";
  if (s.state === "error") return "Последний опрос завершился ошибкой. Проверьте доступ и обновите статус.";
  if (s.state === "connected") return s.key === "gmail" ? "Активных ящиков — " + s.usable + "." : "В Вере включён доступ. Доставка сообщений проверяется отдельно.";
  return guide;
}

export function connectorCard(s, view) {
  const selected = view.key === rowKey(s);
  const heading = h("h2", {}, s.title);
  const status = h("span", {class:"connector-state"}, states[s.state] || states.unknown);
  const panel = h("article", {"data-connector":rowKey(s), tabIndex:-1, class:selected ? "chosen" : "",
    "data-tone":attention(s) ? "warn" : connected(s) ? "ok" : "off", "aria-label":s.title},
    line(heading, status));
  if (s.key === "zalo") {
    status.textContent = "OA · " + (states[s.state] || states.unknown);
    panel.append(...zaloDetails(s, view));
    return panel;
  }
  if (s.key === PERSONAL_ZALO) {
    panel.append(...personalZaloDetails(s, view));
    return panel;
  }
  if (s.key === "telegram" && s.accounts?.length) {
    panel.append(...telegramAccounts(s, view, states));
    return panel;
  }
  if (s.key === "whatsapp" && s.accounts?.length) {
    panel.append(...whatsappAccounts(s, view, states));
    return panel;
  }
  const [type, purpose, guide] = descriptions[s.key];
  panel.append(deviceInfo(s),
    ...(s.key === "listener" ? [] : [h("div", {}, h("strong", {}, type), note(purpose))]), h("p", {}, hint(s, guide)));
  if (s.key === "whatsapp" && s.rejected > 0) panel.append(refusedNote(s));
  if (s.key === "listener") {
    const actions = deviceActions(s, view);
    if (actions) panel.append(actions);
    return panel;
  }
  if (s.mailboxes?.length) panel.append(gmailMailboxes(s, view));
  const actions = line();
  if (s.key === "whatsapp" && s.server && !s.linked && s.state !== "unknown") {
    actions.append(btn("Подключить WhatsApp", () => view.edit("whatsapp", s), "primary"));
  }
  const showForm = s.connect && s.state !== "unknown";
  if (showForm) {
    const title = s.mailboxes?.length ? "Добавить ящик" : s.state === "new" ? "Подключить" : "Переподключить";
    const link = h("a", {href:s.connect, target:"_blank", rel:"noreferrer", class:"connector-start",
      onclick:() => {
        view.pending = view.key = s.key;
        view.render();
      }}, title, icon("external", 14));
    actions.append(link);
  }
  if (s.disconnect) actions.append(btn("Отключить", () => view.confirm(s.key), "danger"));
  if (view.pending === s.key) {
    panel.append(note("Завершите вход в открытой вкладке. Если отказались или срок истёк, начните заново. Существующий доступ сохранится."));
    actions.append(btn("Продолжить проверку", () => view.check(s.key), "primary"));
  } else if (attention(s) || s.state === "connecting") {
    actions.append(btn("Проверить статус", () => view.check(s.key)));
  }
  if (view.confirming === s.key) {
    const extra = s.key === "slack" && "Серверный доступ Slack, если он задан отдельно, сохранится.";
    const yes = btn("Подтвердить отключение", () => view.stop(s), "danger");
    const cancel = btn("Отмена", () => view.confirm(null));
    yes.disabled = cancel.disabled = view.busy;
    panel.append(h("div", {class:"connector-confirm", role:"group", "aria-label":"Отключение"},
      h("strong", {}, "Отключить " + s.title + "?"),
      h("p", {}, "Все активные подключения в Вере (" + s.active + ") будут выключены. История сохранится. Доступ у провайдера не отзывается."),
      extra && note(extra), line(cancel, yes)));
  } else if (actions.childElementCount) panel.append(actions);
  return panel;
}
