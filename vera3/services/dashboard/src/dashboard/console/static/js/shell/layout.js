/** Что стол помнит между заходами — только в этом браузере: место и размер окон,
 * какие окна открыты, в каком порядке, какие свёрнуты и развёрнуты. */
const STORE = "console.desktop.v3";
const SEEN = "console.seen";

export const clamp = (value, max) => Math.min(Math.max(value, 0), Math.max(max, 0));

export function loadDesk() {
  try {
    const saved = JSON.parse(localStorage.getItem(STORE)) ?? {};
    return { rects: saved.rects ?? {}, open: Array.isArray(saved.open) ? saved.open : [] };
  } catch {
    return { rects: {}, open: [] };
  }
}

export function saveDesk(memory) {
  localStorage.setItem(STORE, JSON.stringify(memory));
}

/** Первый заход в этом браузере — один раз: дальше пульт открывается таким, каким его оставили. */
export function firstVisit() {
  if (localStorage.getItem(SEEN)) return false;
  localStorage.setItem(SEEN, "1");
  return true;
}

export function drag(frame, handle, stage, { done, locked }) {
  handle.addEventListener("pointerdown", (start) => {
    if (start.button !== 0 || start.target.closest("button") || locked()) return;
    const dx = start.clientX - frame.offsetLeft;
    const dy = start.clientY - frame.offsetTop;
    const move = (event) => {
      frame.style.left = `${clamp(event.clientX - dx, stage.clientWidth - 80)}px`;
      frame.style.top = `${clamp(event.clientY - dy, stage.clientHeight - 40)}px`;
    };
    const up = () => {
      removeEventListener("pointermove", move);
      removeEventListener("pointerup", up);
      done();
    };
    addEventListener("pointermove", move);
    addEventListener("pointerup", up);
  });
}
