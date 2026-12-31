/** Карточка аккаунта: состояние, что с ним делать, подробности и кнопки. Синяя кнопка одна — главная. */
import { connectorLabel, connectorStatus } from "../connector-states.js";
import { box, button, h, icon } from "../kit.js";
import { deviceActions, deviceFacts } from "./connectorDevices.js";
import { gmailMailboxes } from "./connectorGmail.js";
import { more, note, question, statusMark } from "./connectorRow.js";
import { telegramAccounts } from "./connectorTelegram.js";
import { refusedNote, whatsappAccounts } from "./connectorWhatsApp.js";
import { zaloDetails } from "./connectorZalo.js";
import { PERSONAL_ZALO, personalZaloDetails } from "./connectorZaloPersonal.js";

/** Источники экрана и их суть одной строкой. */
export const PURPOSE = {
  listener:"Голос с ноутбука", whatsapp:"Личные и групповые чаты", telegram:"Личные диалоги",
  gmail:"Почта Google", slack:"Каналы и обсуждения", zalo:"Официальный аккаунт", [PERSONAL_ZALO]:"Личные и групповые чаты",
};
/** Проверку OA запускает владелец, поэтому давняя проверка не сбой. */
export const statusOf = s => s.key === "zalo" && s.state === "stale" ? "ok" : connectorStatus(s.state);
const guides = {
  listener:"Для старых установок без кода статус устройства неизвестен. Голосовой сервис работает отдельно.",
  whatsapp:"Подключите WhatsApp с телефона через QR-код. Приём идёт на сервере, даже когда ноутбук выключен.",
  telegram:"Введите номер основного аккаунта в защищённой форме. После входа можно добавить другие аккаунты.",
  gmail:"Выберите нужный ящик в Google и разрешите доступ. Если вход отменён или срок подтверждения истёк, откройте форму заново.",
  slack:"Используйте пользовательский доступ в защищённой форме Веры. Доступ бота не подходит.",
};

function hint(s) {
  const guide = guides[s.key];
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
    if (s.state === "connected") return "Для отключения выйдите из связанного устройства на телефоне.";
    if (s.state === "connecting") return "Устанавливаем связь. Обновите статус через несколько секунд.";
    if (s.linked) return "Проверьте связанные устройства на телефоне и обновите статус.";
    return guide;
  }
  if (!s.connect) return "Вход недоступен. Для подключения нужна настройка сервера.";
  if (s.state === "partial") return "Работают " + s.usable + " из " + s.active + ". Войдите ещё раз в ящики, которым нужен доступ.";
  if (s.state === "error") return "Последний опрос завершился ошибкой. Проверьте доступ и обновите статус.";
  if (s.state === "connected") return s.key === "gmail" ? null : "В Вере включён доступ. Доставка сообщений проверяется отдельно.";
  return guide;
}

/** Вход идёт в новой вкладке. Карточка ждёт, пока владелец вернётся и проверит результат. */
export function connectLink(text, href, key, view, cls = "plain") {
  return h("a", {href, target:"_blank", rel:"noreferrer", class:cls, onclick:() => {
    view.pending = key;
    if (view.body()) view.render();
    else view.open(key);
  }}, text, icon("external", 14));
}

/** Кнопка на строке: сразу форма входа, если понятно, какой аккаунт её ждёт, иначе карточка. */
export function loginLink(s, view, title) {
  const lost = s.mailboxes?.filter(box => box.reconnect && box.state === "expired")
    ?? s.accounts?.filter(account => account.active && account.state !== "connected");
  const id = lost?.length === 1 ? "/" + lost[0].id : "";
  const link = s.connect && (id || !lost?.length) ? connectLink("Войти", s.connect + id, s.key, view)
    : button("Войти", () => view.open(s.key), "plain");
  link.replaceChildren("Войти");
  link.setAttribute("aria-label", "Войти: " + title);
  return link;
}

/** Источник без списка аккаунтов: один вход и одно отключение. */
function catalogDetails(s, view) {
  const actions = [], calm = view.pending || s.state === "connected" || s.state === "partial";
  if (s.key === "whatsapp" && s.server && !s.linked && s.state !== "unknown") {
    actions.push(button("Подключить WhatsApp", () => view.edit("whatsapp", s), "primary"));
  }
  if (s.connect && s.state !== "unknown") {
    const text = s.mailboxes?.length ? "Добавить ящик" : s.state === "new" ? "Подключить" : "Переподключить";
    actions.push(connectLink(text, s.connect, s.key, view, calm || s.mailboxes?.length ? "plain" : "primary"));
  }
  const text = hint(s);
  return {actions, body:[text && h("p", {}, text), s.key === "whatsapp" && refusedNote(s),
    s.mailboxes?.length > 0 && gmailMailboxes(s, view)], details:[deviceFacts(s)],
  danger:s.disconnect && {title:"Отключить " + s.title + "?", run:() => view.stop(s),
    text:"Все активные подключения в Вере (" + s.active + ") будут выключены. История сохранится. Доступ у провайдера не отзывается." +
      (s.key === "slack" ? " Серверный доступ Slack, если он задан отдельно, сохранится." : "")}};
}

function detailsOf(s, view) {
  if (s.key === "zalo") return zaloDetails(s, view);
  if (s.key === PERSONAL_ZALO) return personalZaloDetails(s, view);
  if (s.key === "telegram" && s.accounts?.length) return telegramAccounts(s, view);
  if (s.key === "whatsapp" && s.accounts?.length) return whatsappAccounts(s, view);
  if (s.key === "listener") return {body:[h("p", {}, hint(s))], details:[deviceFacts(s)], ...deviceActions(s, view)};
  return catalogDetails(s, view);
}

/** Порядок один для всех: состояние, итог последнего действия, суть, кнопки, «Подробнее».
 * @param server узлы сервера для агентов, если он есть; fault и status — его сбой
 * @returns {Node[]} */
export function connectorDetails(s, view, server) {
  const {body, details = [], actions = [], danger} = detailsOf(s, view);
  const key = s.id ? s.key + "-" + s.id : s.key, pending = view.pending === key;
  const off = {disabled:view.busy}, status = statusOf(s), risky = actions.filter(node => node?.classList?.contains("danger"));
  const label = connectorLabel(s.state), plain = status === "unknown" || status === "ok" && s.state !== "online" || status === "off" && s.state !== "unlisted" && s.state !== "unsupported";
  return [statusMark(server?.status ?? status), server?.fault, !plain && h("p", {}, label + "."),
    view.message && h("p", {role:"status", class:"connector-notice"}, view.message), ...body,
    pending && note("Завершите вход в открытой вкладке. Если отказались или срок истёк, начните заново. Существующий доступ сохранится."),
    danger && view.confirming === key
      ? question(danger.title, danger.text, Object.assign(button("Отмена", () => view.confirm(null), "plain"), off),
        Object.assign(button("Подтвердить отключение", danger.run, "plain danger"), off))
      : box("toolbar", ...actions.filter(node => !risky.includes(node)),
        button(pending ? "Продолжить проверку" : "Проверить", () => view.check(key), pending ? "primary" : "plain"),
        ...risky, danger && button("Отключить", () => view.confirm(key), "plain danger")),
    more([...details, ...(server?.details ?? [])], Boolean(server?.fault))];
}
