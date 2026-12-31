import { store } from "../store.js";

/** Пока экран скрыт, store запоминает сигналы без чтения. Подписка при показе догоняет их разом. */
export function visibleInbox(key, root, listener) {
  let stop;
  function sync() {
    if (document.hidden || root.closest("[hidden], [data-covered]")) {
      stop?.();
      stop = null;
    } else {
      stop ??= store.subscribe(key, listener);
    }
  }
  const observer = new MutationObserver(sync);
  const attributes = { attributeFilter: ["hidden", "data-covered"] };
  observer.observe(root, attributes);
  const win = root.closest(".win");
  if (win) observer.observe(win, attributes);
  document.addEventListener("visibilitychange", sync);
  sync();
  return () => {
    document.removeEventListener("visibilitychange", sync);
    observer.disconnect();
    stop?.();
  };
}
