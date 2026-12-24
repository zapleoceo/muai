/** Состояния коннекторов из /api/connectors: одни подписи для Офиса и Веры. */
export const CONNECTOR_STATES = {
  online: "На связи", silent: "Нет свежего сигнала", unlisted: "Нет привязки к пульту", unverified: "Ждём сигнал",
  new: "Не подключён", inactive: "Отключён", connected: "Подключён", partial: "Часть ящиков недоступна",
  expired: "Нужен повторный вход", error: "Сбой связи", unknown: "Статус недоступен",
  disconnected: "Нет связи", stale: "Нет свежего сигнала", pairing: "Ждёт привязки", connecting: "Идёт проверка",
  manual: "Нет активных досок", boards: "Доски найдены", unsupported: "Пока недоступен",
  replaced: "Уступает Zalo в браузере",
};
const ATTENTION = ["expired", "error", "partial", "unknown", "stale", "disconnected", "pairing"];
const CONNECTED = ["connected", "partial", "online", "boards"];

export const connectorLabel = state => CONNECTOR_STATES[state] || CONNECTOR_STATES.unknown;
export const needsAttention = state => !(state in CONNECTOR_STATES) || ATTENTION.includes(state);
export const isConnected = state => CONNECTED.includes(state);
/** Класс метки: ok — работает, warn — проверить, пусто — выключено владельцем. */
export const connectorTone = state => needsAttention(state) ? "warn" : isConnected(state) ? "ok" : "";
