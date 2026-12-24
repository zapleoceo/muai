/** Коды хаба MCP по-русски. Сам код остаётся в подсказке: по нему ищут в журнале mcp-hub. */
import {parseUtc} from "../format.js";
import {span} from "../kit.js";

const SERVER = {
  ok: ["Доступен", "ok"], healthy: ["Доступен", "ok"], down: ["Не отвечает", "warn"],
  needs_secret: ["Нужен ключ", "warn"], needs_login: ["Нужно войти", "warn"], needs_config: ["Не настроен", "warn"],
  disabled: ["Отключён", ""], unknown: ["Нет проверки", ""],
};
const CALL = {
  ok: ["Успешно", "ok"], denied: ["Отказано", "warn"], timeout: ["Нет ответа вовремя", "warn"],
  busy: ["Сервер занят", "warn"], error: ["Сбой сервера", "warn"], tool_error: ["Ошибка инструмента", "warn"],
};

function badge(table, code) {
  const [text, tone] = table[code] || ["Неизвестно", "warn"];
  const tag = span(text, "tag " + tone);
  if (code) tag.title = code;
  return tag;
}

export function serverStatus(server) {
  if (!server.enabled) return badge(SERVER, "disabled");
  if (!server.health_at || !server.health) return badge(SERVER, "unknown");
  return badge(SERVER, server.health);
}

export const callStatus = code => badge(CALL, code);

/** Журнал пишет только tools/list и tools/call; initialize и ping видны лишь по last_seen клиента. */
export function lastCallNote(events, members, stamp) {
  const last = events[0]?.created_at;
  const probes = "Проверки серверов в журнал не попадают.";
  if (!last) return "Вызовов через хаб ещё не было. " + probes;
  const quiet = Date.now() - parseUtc(last).getTime() > 86400000;
  const seen = members.map(m => m.last_seen_at).filter(Boolean).map(parseUtc).sort((a, b) => a - b).at(-1);
  const later = seen && seen > parseUtc(last) ? " Клиент подключался позже, " + stamp(seen.toISOString()) +
    ", но инструменты не вызывал или запись журнала не сохранилась (см. логи mcp-hub)." : "";
  return "Последний вызов · " + stamp(last) + "." + (quiet ? " С тех пор вызовов через хаб не было." : "") + later + " " + probes;
}
