/** Прокрутка под рукой: фоновое обновление её ждёт (`scrollEnd`) и возвращает на место (`scrolledIn`). */
const QUIET_MS = 200;
let last = -Infinity;
const moved = new Set();
document.addEventListener("scroll", ({ target }) => {
  last = performance.now();
  if (target instanceof Element) moved.add(target);
}, { capture: true, passive: true });

/** Перерисовка посреди прокрутки видна как рывок. */
export async function scrollEnd() {
  for (let left; (left = last + QUIET_MS - performance.now()) > 0;) await new Promise((resolve) => setTimeout(resolve, left));
}

/** Прокрученные узлы под `root`. Опрос всех узлов экрана заставлял браузер раскладывать и невидимые строки. */
export function scrolledIn(root) {
  for (const node of moved) if (!node.isConnected) moved.delete(node);
  return [...moved].filter((node) => root.contains(node) && (node.scrollTop || node.scrollLeft));
}

/** Прокрутку вернул код: событие придёт только со следующим кадром, а обновление может случиться раньше. */
export const noteScrolled = (node) => { moved.add(node); };
