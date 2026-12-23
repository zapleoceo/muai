/** Положение и размер окон стола хранятся на сервере (`console_prefs`, ключ `windows`, K2).
 * Модуль без DOM: берёт и отдаёт настройку через переданные функции, поэтому его проверяет
 * тест без браузера. Без сохранённой настройки, при ошибке чтения или записи стол работает
 * с положением по умолчанию. Форма значения: `{v: 1, rev, at, wins: {<окно>: {rect, max}}}`;
 * лишних полей нет, сервер их не примет. `rev` назначает сервер (+1 за принятую запись),
 * `at` — отметка клиента: правка с меньшей отметкой сервер не принимает.
 *
 * «Подтверждено» — только то, что сервер вернул в ответе на запись или при чтении: ответ 200
 * на отвергнутую (устаревшую) правку не делает своё положение подтверждённым, а ещё не
 * отправленные правки не подтверждены никогда. Сброс — запись пустой раскладки с новой `rev`:
 * другие устройства видят его как обычную правку. */
export const KEY = "windows";
export const APP_IDS = ["office", "team", "broker", "finance", "vera"];
const LIMIT = 20000;

const whole = (n) => Number.isFinite(n) && Math.abs(n) <= LIMIT;
const copy = (x) => JSON.parse(JSON.stringify(x));

/** Только известные окна и целые числа в пределах; остальное отбрасывается. */
export function clean(raw) {
  const wins = {};
  const source = raw && typeof raw === "object" ? raw.wins : null;
  for (const id of APP_IDS) {
    const item = source?.[id];
    if (!item || !Array.isArray(item.rect) || item.rect.length !== 4 || !item.rect.every(whole)) continue;
    wins[id] = { rect: item.rect.map(Math.round), max: item.max === true };
  }
  const natural = (n) => (Number.isInteger(n) && n >= 0 ? n : 0);
  return { v: 1, rev: natural(raw?.rev), at: natural(raw?.at), wins };
}

const same = (a, b) => JSON.stringify(a.wins) === JSON.stringify(b.wins);

/**
 * @param {{read: () => Promise<{prefs: object}>, write: (value: object) => Promise<{prefs?: object}>,
 *          onRevert?: () => void, onRemote?: () => void, delay?: number, now?: () => number,
 *          fail?: (text: string) => void}} io
 */
export function createLayout({ read, write, onRevert, onRemote, delay = 500, now = Date.now, fail }) {
  let confirmed = clean(null);
  let local = clean(null);
  let timer = null;
  let sending = Promise.resolve();
  let pending = 0;
  let touched = false;

  async function load() {
    try {
      const { prefs } = await read();
      confirmed = clean(prefs?.[KEY]);
    } catch {
      confirmed = clean(null);
    }
    // Опоздавшее чтение не затирает то, что владелец уже успел подвинуть.
    if (!touched) local = copy(confirmed);
    return confirmed;
  }

  /** Есть то, чего сервер ещё не подтвердил: не отправленная правка или запись в пути. */
  const unsettled = () => timer !== null || pending > 0;

  /** Сервер сказал, что у него теперь `server`. Своё положение берём, только если оно не новее. */
  function adopt(server) {
    const moved = !same(server, local);
    confirmed = server;
    if (unsettled() || !moved) return;
    local = copy(server);
    onRemote?.();
  }

  /** Другое устройство записало после нас (в том числе сброс): берём его решение. */
  async function remote() {
    let incoming;
    try {
      incoming = clean((await read()).prefs?.[KEY]);
    } catch {
      return;
    }
    if (incoming.rev <= confirmed.rev) return;
    adopt(incoming);
  }

  const get = (id) => local.wins[id] ?? null;

  function push() {
    timer = null;
    const value = { v: 1, rev: confirmed.rev, at: Math.max(now(), local.at + 1, confirmed.at + 1), wins: copy(local.wins) };
    local.at = value.at;
    pending += 1;
    sending = sending.then(() => write(value)).then((body) => {
      pending -= 1;
      // Подтверждено ровно то, что вернул сервер; отвергнутая правка вернёт чужое положение.
      adopt(clean(body?.prefs?.[KEY]));
    }, () => {
      pending -= 1;
      if (unsettled()) return;
      local = copy(confirmed);
      fail?.("Положение окон не сохранилось, вернул прежнее.");
      onRevert?.();
    });
    return sending;
  }

  function set(id, patch) {
    if (!APP_IDS.includes(id)) return;
    const next = clean({ wins: { ...local.wins, [id]: { ...(local.wins[id] ?? {}), ...patch } } });
    if (!next.wins[id]) return;
    touched = true;
    local = { ...local, wins: next.wins };
    clearTimeout(timer);
    timer = setTimeout(push, delay);
  }

  /** «Сбросить размеры»: пустая раскладка с новой `rev`; окна встают по умолчанию. */
  function reset() {
    clearTimeout(timer);
    touched = true;
    local = { ...local, wins: {} };
    return push();
  }

  const flush = () => (timer ? (clearTimeout(timer), push()) : sending);
  return { load, get, set, reset, remote, flush, state: () => copy(local), confirmed: () => copy(confirmed) };
}
