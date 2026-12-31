import { store } from "../store.js";

/** Заменяем DOM после снятия выделения, оставляя только последнюю отрисовку. */
export function selectionSafeRender(root) {
  let pending;
  const document = root.ownerDocument;
  function selected() {
    const selection = document.getSelection();
    return selection && !selection.isCollapsed && selection.getRangeAt(0).intersectsNode(root);
  }
  function cancel() {
    pending = null;
    document.removeEventListener("selectionchange", flush);
  }
  function flush() {
    if (selected()) return;
    const draw = pending;
    cancel();
    if (root.isConnected) draw?.();
  }
  function render(draw, immediate = false) {
    if (!immediate && selected()) {
      pending = draw;
      document.addEventListener("selectionchange", flush);
      return;
    }
    cancel();
    draw();
  }
  return { render, cancel };
}

/** Пока экран скрыт, store запоминает сигналы без чтения. Подписка при показе догоняет их разом. */
export function visibleInbox(key, root, listener) {
  let stop;
  let shownParams;
  const selection = selectionSafeRender(root);
  function receive(state) {
    const params = store.params(key);
    selection.render(() => {
      shownParams = params;
      listener(state);
    }, params !== shownParams);
  }
  function sync() {
    if (document.hidden || root.closest("[hidden], [data-covered]")) {
      stop?.();
      stop = null;
      selection.cancel();
    } else {
      stop ??= store.subscribe(key, receive);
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
    selection.cancel();
  };
}
