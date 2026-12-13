/** Живые обновления: поток `api/stream`, при сбоях — опрос раз в 10 с, а поток пробуется дальше. */

const POLL_MS = 10000;
const FIRST_RETRY_MS = 1000;
const MAX_RETRY_MS = 30000;
const FAILS_BEFORE_POLL = 3;
const SETTLE_MS = 250;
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
  state = next;
  document.documentElement.dataset.live = next;
  paintStatus();
}

/**
 * @param {() => void} onChange перечитать видимые экраны; вызывается не чаще раза в SETTLE_MS
 */
let stop = () => {};

/** Выход: закрыть поток и опрос в этой вкладке сразу, без переподключения. */
export function stopLive() {
  stop();
}

export function startLive(onChange) {
  let stopped = false;
  let source = null;
  let cursor = null;
  let fails = 0;
  let poller = null;
  let settle = null;
  let missed = false;

  const changed = () => {
    if (document.hidden) {
      missed = true;
      return;
    }
    clearTimeout(settle);
    settle = setTimeout(onChange, SETTLE_MS);
  };

  const polling = (on) => {
    if (on && !poller) poller = setInterval(changed, POLL_MS);
    if (!on && poller) {
      clearInterval(poller);
      poller = null;
    }
    if (on) setState("polling");
  };

  function receive(event) {
    if (event.lastEventId) cursor = event.lastEventId;
    if (event.type !== "hello") changed();
  }

  function connect() {
    if (stopped) return;
    const url = cursor === null ? "api/stream" : `api/stream?after=${encodeURIComponent(cursor)}`;
    source = new EventSource(url);
    source.addEventListener("hello", (event) => {
      const resumed = fails > 0 || poller !== null;
      fails = 0;
      polling(false);
      setState("online");
      receive(event);
      if (resumed) changed();
    });
    source.addEventListener("change", receive);
    source.addEventListener("resync", receive);
    source.onerror = () => {
      source.close();
      fails += 1;
      if (fails >= FAILS_BEFORE_POLL) polling(true);
      else setState("reconnecting");
      const delay = Math.min(MAX_RETRY_MS, FIRST_RETRY_MS * 2 ** (fails - 1));
      setTimeout(connect, delay * (0.5 + Math.random() / 2));
    };
  }

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && missed) {
      missed = false;
      changed();
    }
  });
  stop = () => {
    stopped = true;
    source?.close();
    polling(false);
    clearTimeout(settle);
  };
  setState(state);
  if (typeof EventSource === "function") connect();
  else polling(true);
}
