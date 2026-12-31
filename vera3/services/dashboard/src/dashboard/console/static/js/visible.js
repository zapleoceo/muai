/** Данные держатся за видимым блоком (docs/console-live-store.md): на экране — читает, скрыт, свёрнут,
 * прокручен далеко, закрыт развёрнутым окном или вкладка неактивна — не читает ничего. */
import { store } from "./store.js";

const EVERY_MS = 60_000;
const RETRY_MS = 10_000;
const watched = new WeakMap();  // корень блока → его наблюдатели
const near = new Set();         // корни рядом с экраном
const readers = new Set();      // чтения блоков, которые сейчас видны
const signals = new Map();      // тема → сколько раз она менялась

function sync(root) {
  const shown = near.has(root) && !document.hidden && !root.closest("[data-covered]");
  for (const watcher of [...watched.get(root)]) {
    if (watcher.shown === shown) continue;
    watcher.shown = shown;
    watcher.change(shown);
  }
}

const screen = new IntersectionObserver(entries => {
  for (const { target, isIntersecting } of entries) {
    if (isIntersecting) near.add(target);
    else near.delete(target);
    if (watched.has(target)) sync(target);
  }
}, { rootMargin: "200px" });
const syncAll = () => { for (const root of [...near]) sync(root); };
document.addEventListener("visibilitychange", syncAll);
new MutationObserver(syncAll).observe(document.documentElement, { subtree: true, attributeFilter: ["data-covered"] });

/** `change(true)` — блок появился на экране, `change(false)` — ушёл. Удалённый из страницы блок тоже ушёл. */
export function onScreen(root, change) {
  const watcher = { change, shown: false };
  if (!watched.has(root)) watched.set(root, new Set());
  watched.get(root).add(watcher);
  if (near.has(root)) queueMicrotask(() => watched.has(root) && sync(root));
  else screen.observe(root);
  return () => {
    const rest = watched.get(root);
    if (!rest?.delete(watcher)) return;
    if (watcher.shown) change(false);
    if (rest.size) return;
    watched.delete(root);
    near.delete(root);
    screen.unobserve(root);
  };
}

/** Подписка на ресурс хранилища, пока блок виден. Пропущенное догоняет одно чтение при показе. */
export function subscribeShown(root, key, listener) {
  let off = null;
  return onScreen(root, shown => {
    off?.();
    off = shown ? store.subscribe(key, listener) : null;
  });
}

const total = topics => topics.reduce((sum, topic) => sum + (signals.get(topic) ?? 0), signals.get("*") ?? 0);

/**
 * Чтение блока без ресурса в хранилище: сигнал темы, возраст `every` или сбой — и только на экране.
 * `pause` — не чаще. `fresh` — блок только что прочитан. `read` возвращает false или бросает при сбое.
 */
export function readShown(root, read, { topics = [], every = EVERY_MS, pause = 0, fresh = false } = {}) {
  const reader = { topics, plan };
  let at = fresh ? Date.now() : -Infinity, seen = total(topics), failed = false, shown = false, running = null, timer;

  function plan() {
    clearTimeout(timer);
    if (!shown || running) return;
    const wait = total(topics) !== seen ? pause : failed ? Math.max(pause, RETRY_MS) : every;
    const left = at + wait - Date.now();
    if (left > 0) timer = setTimeout(plan, left);
    else void run();
  }
  function run() {
    clearTimeout(timer);
    at = Date.now();
    seen = total(topics);
    running = Promise.resolve().then(read).then(done => done !== false, () => false).then(done => {
      failed = !done;
      running = null;
      plan();
      return done;
    });
    return running;
  }
  const stop = onScreen(root, now => {
    shown = now;
    if (now) readers.add(reader);
    else readers.delete(reader);
    plan();
  });
  /** `refresh` — по действию человека: идущее чтение началось раньше него, поэтому нужно ещё одно. */
  return { stop, refresh: () => (running ? running.then(run) : run()) };
}

/** Сигнал потока: будит только видимые блоки этой темы. "*" — всех видимых. */
export function wakeShown(topic) {
  signals.set(topic, (signals.get(topic) ?? 0) + 1);
  for (const reader of [...readers]) if (topic === "*" || reader.topics.includes(topic)) reader.plan();
}
