/** Состояния коннекторов из /api/connectors: одни подписи для Офиса и Веры. */
export const CONNECTOR_STATES = {
  online: "На связи", silent: "Нет свежего сигнала", unlisted: "Нет привязки к пульту", unverified: "Ждём сигнал",
  new: "Не подключён", inactive: "Отключён", connected: "Подключён", partial: "Часть аккаунтов недоступна",
  expired: "Нужен повторный вход", error: "Сбой связи", unknown: "Статус недоступен",
  disconnected: "Нет связи", stale: "Нет свежего сигнала", pairing: "Ждёт привязки", connecting: "Идёт проверка",
  unsupported: "Пока недоступен",
  replaced: "Уступает Zalo в браузере",
};
const ATTENTION = ["expired", "error", "partial", "unknown", "stale", "disconnected", "pairing"];
const CONNECTED = ["connected", "partial", "online"];

export const connectorLabel = state => CONNECTOR_STATES[state] || CONNECTOR_STATES.unknown;
export const needsAttention = state => !(state in CONNECTOR_STATES) || ATTENTION.includes(state);
export const isConnected = state => CONNECTED.includes(state);
/** Класс метки: ok — работает, warn — проверить, пусто — выключено владельцем. */
export const connectorTone = state => needsAttention(state) ? "warn" : isConnected(state) ? "ok" : "";

/** Слово состояния в строке «Коннекторов». Порядок — место в группе: сначала то, что требует владельца. */
export const STATUS = {
  login: "Нужен вход", down: "Не отвечает", paused: "На паузе", checking: "Проверяется", unknown: "Нет данных", ok: "Подключён", off: "Выключен",
};
const WORD = {
  partial: "login", expired: "login", pairing: "login", connecting: "checking", unverified: "checking",
  connected: "ok", online: "ok", new: "off", inactive: "off", unlisted: "off", unsupported: "off", replaced: "paused",
  // Вера не успела прочитать состояние. О самом подключении это ничего не говорит.
  unknown: "unknown",
};
export const connectorStatus = state => WORD[state] || "down";
export const byStatus = (a, b) => Object.keys(STATUS).indexOf(a.status) - Object.keys(STATUS).indexOf(b.status);
