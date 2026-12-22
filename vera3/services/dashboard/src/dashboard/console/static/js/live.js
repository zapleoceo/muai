/** Живые обновления: поток `api/stream` с темами, при сбоях — опрос раз в 10 с, а поток пробуется дальше.
 * Кадр `change` с данными `{topic, cursor}` будит только эту тему; кадр без темы, resync и
 * опрос — все сразу (`onChange(null)`). Протокол — docs/console-live-store.md. */

const POLL_MS = 10000;
const FIRST_RETRY_MS = 1000;
const MAX_RETRY_MS = 30000;
const FAILS_BEFORE_POLL = 3;
// One refresh per burst. The timer starts on the first event, so a busy stream cannot starve it.
const SETTLE_MS = 350;
const TITLES = {
  online: "на связи",
  reconnecting: "переподключение…",
  polling: "обновление раз в 10 с",
};

let state = "reconnecting";

/** Состояние — в каждом `[data-live-status]`: и уже нарисованном, и появившемся позже. */
export function paintStatus(root = document) {
  for (const node of root.querySelectorAll("[data-live-status]")) {
    node.dataset.state = state;
    node.title = TITLES[state];
    node.setAttribute("aria-label", `Обновления: ${TITLES[state]}`);
  }
}

function setState(next) {
  if (document.documentElement.dataset.live === next) return;
  state = next;
  document.documentElement.dataset.live = next;
  paintStatus();
}

let stop = () => {};

/** Выход: закрыть поток и опрос в этой вкладке сразу, без переподключения. */
export function stopLive() {
  stop();
}

/** @param {(topics: Map<string,string>|null) => Promise<boolean>} onChange null — все темы;
 * false — повторить чтение даже без нового события. */
const parse = (data) => {
  try { return data ? JSON.parse(data) : null; } catch { return null; }
};

/** @param onHello курсоры всех тем из первого hello: ресурсы сверяют, не отстали ли. */
export function startLive(onChange, onHello = null) {
  stopLive();
  let stopped = false;
  let source = null;
  let cursor = null;
  let fails = 0;
  let poller = null;
  let settle = null;
  let missed = false;
  let reconnect;
  let retry;
  let revision = 0;
  // null — будить всё; иначе темы с последними курсорами за пачку
  let topics = new Map();

  async function flush() {
    settle = null;
    if (stopped || document.hidden) return;
    missed = false;
    const current = ++revision;
    const batch = topics;
    topics = new Map();
    const ok = await onChange(batch);
    // Курсор потока уже продвинулся. При сбое GET следующий сигнал может не прийти.
    if (ok === false && !stopped && current === revision && !missed) {
      retry = setTimeout(() => changed(), POLL_MS);
    }
  }

  function changed(topic = null, cursor = null) {
    if (stopped) return;
    if (topic === null) topics = null;
    else topics?.set(topic, cursor);
    missed = true;
    clearTimeout(retry);
    if (!document.hidden && settle === null) settle = setTimeout(flush, SETTLE_MS);
  }

  const polling = (on) => {
    if (on && !poller) poller = setInterval(() => changed(), POLL_MS);
    if (!on && poller) {
      clearInterval(poller);
      poller = null;
    }
    if (on) setState("polling");
  };

  function receive(event) {
    if (event.currentTarget !== source) return;
    // Поздний коммит внутри LOOKBACK даёт ещё один change с тем же id.
    if (event.lastEventId) cursor = event.lastEventId;
    // `lease` — только продления аренды: курсор для переподключения, экран не перечитывается.
    if (event.type === "hello" || event.type === "lease") return;
    const data = parse(event.data);
    if (event.type === "change" && typeof data?.topic === "string") changed(data.topic, String(data.cursor ?? ""));
    else changed();
  }

  function connect() {
    if (stopped) return;
    const url = cursor === null ? "api/stream" : `api/stream?after=${encodeURIComponent(cursor)}`;
    source = new EventSource(url);
    const stream = source;
    source.addEventListener("hello", (event) => {
      if (stream !== source) return;
      const resumed = fails > 0 || poller !== null;
      fails = 0;
      polling(false);
      setState("online");
      receive(event);
      const known = parse(event.data)?.topics;
      if (resumed) changed();
      else if (known && typeof known === "object") onHello?.(new Map(Object.entries(known)));
    });
    source.addEventListener("change", receive);
    source.addEventListener("resync", receive);
    source.addEventListener("lease", receive);
    source.onerror = () => {
      if (stream !== source) return;
      source = null;
      stream.close();
      fails += 1;
      if (fails >= FAILS_BEFORE_POLL) polling(true);
      else setState("reconnecting");
      const delay = Math.min(MAX_RETRY_MS, FIRST_RETRY_MS * 2 ** (fails - 1));
      reconnect = setTimeout(connect, delay * (0.5 + Math.random() / 2));
    };
  }

  const resume = () => { if (!document.hidden && missed) { topics = null; changed(); } };
  document.addEventListener("visibilitychange", resume);
  stop = () => {
    stopped = true;
    const stream = source;
    source = null;
    stream?.close();
    document.removeEventListener("visibilitychange", resume);
    clearTimeout(reconnect);
    clearTimeout(retry);
    polling(false);
    clearTimeout(settle);
  };
  setState("reconnecting");
  if (typeof EventSource === "function") connect();
  else polling(true);
}
