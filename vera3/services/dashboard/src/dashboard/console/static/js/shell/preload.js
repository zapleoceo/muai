/** Предзагрузка только статики. Модули не выполняются, стили не применяются. */
export function preloadCode(assetsFor) {
  const warmed = new Set();
  let hovered, focused, idle, running, enabled = false;

  function stop() {
    if (idle !== undefined) {
      if (window.cancelIdleCallback) window.cancelIdleCallback(idle);
      else clearTimeout(idle);
      idle = undefined;
    }
    running?.abort();
  }

  const target = node => node instanceof Element
    ? node.closest("#dock button[data-id], .win button[data-section], .win button[data-tab]")
    : null;

  function schedule() {
    if (!enabled || document.hidden || running || idle !== undefined) return;
    const url = assetsFor(focused || hovered).find(asset => !warmed.has(asset));
    if (!url) return;
    const read = async () => {
      idle = undefined;
      const controller = new AbortController();
      running = controller;
      try {
        const response = await fetch(url, {cache: "force-cache", priority: "low",
          signal: AbortSignal.any([controller.signal, AbortSignal.timeout(5000)])});
        if (!response.ok) throw new Error("Статика недоступна");
        await response.arrayBuffer();
        warmed.add(url);
      } catch {
        // Не ждём второй попытки за счёт навигации и не считаем ошибку загруженным файлом.
        if (!controller.signal.aborted) reset();
      } finally {
        running = undefined;
        schedule();
      }
    };
    idle = window.requestIdleCallback ? window.requestIdleCallback(read) : setTimeout(read, 100);
  }

  function hint(kind, node) {
    const next = target(node);
    if (kind === "focus") {
      if (focused === next) return;
      focused = next;
    } else {
      if (hovered === next) return;
      hovered = next;
      if (focused) return;
    }
    stop();
    schedule();
  }
  function reset() {
    focused = hovered = null;
    stop();
  }

  document.addEventListener("pointerover", event => hint("hover", event.target));
  document.addEventListener("pointerout", event => hint("hover", event.relatedTarget));
  document.addEventListener("focusin", event => hint("focus", event.target));
  document.addEventListener("focusout", event => hint("focus", event.relatedTarget));
  document.addEventListener("pointerdown", reset, true);
  document.addEventListener("keydown", reset, true);
  document.addEventListener("visibilitychange", () => { if (document.hidden) reset(); });
  window.addEventListener("pagehide", reset);
  return {
    enable() { enabled = true; schedule(); },
    pause() { enabled = false; reset(); },
  };
}
