/** Положение и размер окон стола хранятся на сервере (`console_prefs`, ключ `windows`, K2).
 * Модуль без DOM: берёт и отдаёт настройку через переданные функции, поэтому его проверяет
 * тест без браузера. Без сохранённой настройки, при ошибке чтения или записи стол работает
 * с положением по умолчанию. Форма значения: `{v: 1, at, wins: {<окно>: {rect, max}}}`;
 * лишних полей нет, сервер их не примет. */
export const KEY = "windows";
export const APP_IDS = ["office", "team", "broker", "finance", "vera"];
const LIMIT = 20000;

const whole = (n) => Number.isFinite(n) && Math.abs(n) <= LIMIT;

/** Только известные окна и целые числа в пределах; остальное отбрасывается. */
export function clean(raw) {
  const wins = {};
  const source = raw && typeof raw === "object" ? raw.wins : null;
  for (const id of APP_IDS) {
    const item = source?.[id];
    if (!item || !Array.isArray(item.rect) || item.rect.length !== 4 || !item.rect.every(whole)) continue;
    wins[id] = { rect: item.rect.map(Math.round), max: item.max === true };
  }
  const at = Number.isInteger(raw?.at) && raw.at >= 0 ? raw.at : 0;
  return { v: 1, at, wins };
}

const same = (a, b) => JSON.stringify(a.wins) === JSON.stringify(b.wins);

/**
 * @param {{read: () => Promise<{prefs: object}>, write: (value: object|null) => Promise<unknown>,
 *          onRevert?: () => void, onRemote?: () => void, delay?: number, now?: () => number,
 *          fail?: (text: string) => void}} io
 */
export function createLayout({ read, write, onRevert, onRemote, delay = 500, now = Date.now, fail }) {
  let confirmed = clean(null);
  let local = clean(null);
  let timer = null;
  let sending = Promise.resolve();
  let touched = false;

  async function load() {
    try {
      const { prefs } = await read();
      confirmed = clean(prefs?.[KEY]);
    } catch {
      confirmed = clean(null);
    }
    // Опоздавшее чтение не затирает то, что владелец уже успел подвинуть.
    if (!touched) local = structuredClone(confirmed);
    return confirmed;
  }

  /** Другое устройство сохранило раньше нас и позже, чем знаем мы: берём его решение. */
  async function remote() {
    if (timer) return;
    let incoming;
    try {
      incoming = clean((await read()).prefs?.[KEY]);
    } catch {
      return;
    }
    if (incoming.at <= local.at || same(incoming, local)) return;
    confirmed = incoming;
    local = structuredClone(incoming);
    onRemote?.();
  }

  const get = (id) => local.wins[id] ?? null;

  function send() {
    timer = null;
    const value = { ...structuredClone(local), at: Math.max(now(), local.at + 1) };
    local.at = value.at;
    const empty = !Object.keys(value.wins).length;
    sending = sending.then(() => write(empty ? null : value)).then(() => {
      confirmed = structuredClone(local);
    }).catch(() => {
      // Не сохранилось: возвращаем подтверждённое положение и говорим об этом.
      if (timer) return;
      local = structuredClone(confirmed);
      fail?.("Положение окон не сохранилось, вернул прежнее.");
      onRevert?.();
    });
    return sending;
  }

  function set(id, patch) {
    if (!APP_IDS.includes(id)) return;
    const next = clean({ at: local.at, wins: { ...local.wins, [id]: { ...(local.wins[id] ?? {}), ...patch } } });
    if (!next.wins[id]) return;
    touched = true;
    local = { ...next, at: local.at };
    clearTimeout(timer);
    timer = setTimeout(send, delay);
  }

  /** «Сбросить размеры»: удаляет настройку на сервере, окна встают по умолчанию. */
  function reset() {
    clearTimeout(timer);
    timer = null;
    local = { v: 1, at: Math.max(now(), local.at + 1), wins: {} };
    sending = sending.then(() => write(null)).then(() => {
      confirmed = clean(null);
    }).catch(() => {
      local = structuredClone(confirmed);
      fail?.("Не удалось сбросить положение окон.");
      onRevert?.();
    });
    return sending;
  }

  const flush = () => (timer ? (clearTimeout(timer), send()) : sending);
  return { load, get, set, reset, remote, flush, state: () => structuredClone(local) };
}
