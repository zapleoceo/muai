import { store } from "../store.js";
import { subscribeShown } from "../visible.js";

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

/** Подписка видимого экрана, которая не стирает выделенный текст. */
export function visibleInbox(key, root, listener) {
  let shownParams;
  const selection = selectionSafeRender(root);
  function receive(state) {
    const params = store.params(key);
    selection.render(() => {
      shownParams = params;
      listener(state);
    }, params !== shownParams);
  }
  const stop = subscribeShown(root, key, receive);
  return () => {
    stop();
    selection.cancel();
  };
}
