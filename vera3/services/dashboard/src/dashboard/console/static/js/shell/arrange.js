/** Перестановка значков дока и блоков рабочего стола мышью или долгим касанием.
 * Порядок хранится на сервере (`console_prefs`) и задаётся через CSS `order`: узлы не переносятся,
 * поэтому живое обновление экрана их не путает. Во время движения вид элемента не меняется. */
import { api } from "../api.js";

const SLOP = 6, HOLD_MS = 350, TOUCH_SLOP = 8, SLIDE_MS = 220;
const EASE = "cubic-bezier(.2,0,0,1)";
const KEEPS_POINTER = "input, textarea, select, [contenteditable], .ctl-pop";
const CONFLICT = "Порядок уже изменили в другой вкладке.";
const groups = new Set();
let lastRead;

/** Заново прочитать порядок: его поменяли на другом устройстве. */
export function reloadArrangement() {
  // Ответ, прочитанный до нашей новой перестановки, устарел: его порядок не берём.
  const asked = [...groups].map(group => [group, group.stamp()]);
  const read = api.prefs().catch(() => null).then(snapshot => {
    // Ожидающий готовности не должен начать запись, пока новое чтение ещё не применено.
    if (read !== lastRead) return lastRead;
    if (!snapshot) return;
    for (const [group, stamp] of asked) group.adopt(snapshot, stamp);
  });
  lastRead = read;
  return read;
}

/** «Сбросить размеры»: вернуть порядок по умолчанию и убрать настройку. */
export function resetArrangement() {
  for (const group of groups) group.reset();
}

/**
 * `handle` — за что можно взяться (иначе за весь элемент), `halves` — блоки в половину ширины.
 * @param {{name: string, container: HTMLElement, items: () => HTMLElement[],
 *          key: (el: HTMLElement) => string, handle?: string, halves?: string,
 *          fail?: (text: string) => void}} options
 */
export function arrange({ name, container, items, key, handle, halves, fail }) {
  let saved = [];
  let active = null;
  let version;
  let writeGeneration = 0, recovering = false, reloadPending = false;
  let changes = 0, writing = 0, queue = Promise.resolve();

  /** Ключи в показанном порядке; новых в сохранённом списке ставим на их обычные места. */
  function order() {
    const present = items().map(key);
    const result = saved.filter(id => present.includes(id));
    present.forEach((id, at) => { if (!result.includes(id)) result.splice(at, 0, id); });
    return result;
  }

  function apply(ids = order()) {
    container.classList.toggle("arranged", saved.length > 0);
    for (const el of items()) el.style.order = saved.length ? String(ids.indexOf(key(el)) + 1) : "";
    fill();
    reachable();
  }

  /** Половинный блок без пары в своей строке растягивается, чтобы не оставалось пустоты. */
  function fill() {
    if (!halves) return;
    const half = items().filter(el => el.matches(halves) && el !== active?.el);
    for (const el of half) el.classList.remove("alone");
    if (!saved.length) return;
    const all = items().filter(el => el.matches(halves));
    const tops = all.map(el => el.offsetTop);
    for (const el of half) el.classList.toggle("alone", tops.filter(top => top === el.offsetTop).length === 1);
  }

  function readVersion({ versions }) {
    if (versions) version = versions[name] ?? null;
  }

  function applySnapshot(snapshot) {
    readVersion(snapshot);
    const next = snapshot.prefs?.[name]?.order;
    saved = Array.isArray(next) ? next.filter(id => typeof id === "string") : [];
    // В старом порядке после удаления двух виджетов могла остаться одна плитка.
    if (name === "desk" && items().filter(el => saved.includes(key(el))).length < 2) saved = [];
    apply();
  }

  function discardConflictingEdits() {
    writeGeneration++;
    changes++;
    if (active) finish(true, true);
  }

  async function reloadAfterConflict() {
    discardConflictingEdits();
    recovering = true;
    try {
      const snapshot = await api.prefs();
      if (!snapshot) throw new Error("Preferences refresh returned no snapshot");
      applySnapshot(snapshot);
      fail?.(CONFLICT);
    } catch {
      fail?.(`${CONFLICT} Не удалось обновить порядок.`);
    } finally {
      recovering = false;
    }
  }

  /** Запись берёт версию при отправке, когда завершилась предыдущая запись этой вкладки. */
  function store(value, problem = "Порядок не сохранился.") {
    changes++;
    writing++;
    const generation = writeGeneration;
    queue = queue.then(async () => {
      if (generation !== writeGeneration) return;
      const snapshot = await api.setPref(name, value, { updatedAt: version });
      if (!snapshot) return;
      // Сервер мог прочитать новую правку другой вкладки уже после нашей записи.
      if (snapshot.prefs && JSON.stringify(snapshot.prefs[name]?.order ?? []) !== JSON.stringify(value?.order ?? [])) {
        discardConflictingEdits();
        applySnapshot(snapshot);
        fail?.(CONFLICT);
      } else readVersion(snapshot);
    }).catch(error => error?.status === 409 ? reloadAfterConflict() : fail?.(problem)).finally(() => {
      writing--;
      if (!writing && reloadPending) {
        reloadPending = false;
        void reloadArrangement();
      }
    });
  }

  /** Перестановка с клавиатуры: элемент меняется местами с соседним видимым. */
  function step(el, by) {
    const shown = items().filter(item => item.getClientRects().length);
    const ids = order();
    const row = ids.filter(id => shown.some(item => key(item) === id));
    const other = row[row.indexOf(key(el)) + by];
    if (other === undefined) return;
    const from = ids.indexOf(key(el)), to = ids.indexOf(other);
    ids.splice(to, 0, ...ids.splice(from, 1));
    slide(() => { saved = ids; apply(ids); });
    el.scrollIntoView({ block: "nearest", inline: "nearest" });
    store({ order: saved });
  }

  /** Заголовок без своих кнопок тоже должен получать фокус, иначе блок с клавиатуры не взять. */
  function reachable() {
    for (const el of items()) {
      const grip = !handle || el.matches(handle) ? el : el.querySelector(handle);
      if (!grip) continue;
      if (!grip.matches("button, summary, [tabindex]")) grip.tabIndex = 0;
      grip.setAttribute("aria-keyshortcuts", "Control+Shift+ArrowUp Control+Shift+ArrowDown");
    }
  }

  function slide(change, skip) {
    const moving = items().filter(el => el !== skip);
    const before = new Map(moving.map(el => [el, el.getBoundingClientRect()]));
    change();
    if (matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    for (const el of moving) {
      const from = before.get(el), to = el.getBoundingClientRect();
      if (from.x === to.x && from.y === to.y) continue;
      el.animate([{ translate: `${from.x - to.x}px ${from.y - to.y}px` }, { translate: "0 0" }],
        { duration: SLIDE_MS, easing: EASE });
    }
  }

  function follow(point) {
    const { el, start, home } = active;
    el.style.translate = `${point.x - start.x - (el.offsetLeft - home.x)}px ${point.y - start.y - (el.offsetTop - home.y)}px`;
  }

  function reorder(point) {
    const target = items().find(el => {
      if (el === active.el) return false;
      const box = el.getBoundingClientRect();
      return point.x >= box.left && point.x <= box.right && point.y >= box.top && point.y <= box.bottom;
    });
    // Пока указатель не ушёл с только что обменянного блока, не меняем обратно: иначе дрожит.
    if (target === active.last) return;
    active.last = target;
    if (!target) return;
    const ids = order();
    const from = ids.indexOf(key(active.el)), to = ids.indexOf(key(target));
    ids.splice(to, 0, ...ids.splice(from, 1));
    slide(() => { saved = ids; apply(ids); }, active.el);
  }

  function lift() {
    const { el, id } = active;
    active.lifted = true;
    active.home = { x: el.offsetLeft, y: el.offsetTop };
    el.classList.add("lifted");
    el.dataset.dragging = "";
    el.setPointerCapture(id);
    getSelection()?.removeAllRanges();
  }

  /** Отпускание после перетаскивания — не нажатие. */
  function swallowClick() {
    const swallow = event => { event.preventDefault(); event.stopPropagation(); };
    addEventListener("click", swallow, { capture: true, once: true });
    setTimeout(() => removeEventListener("click", swallow, { capture: true }), 0);
  }

  /** `held` — кнопка ещё нажата (отмена по Escape): защита от нажатия ждёт отпускания. */
  function finish(cancelled, held = false) {
    if (!active) return;
    const { el, lifted, before, stop, timer } = active;
    clearTimeout(timer);
    stop.abort();
    active = null;
    if (!lifted) return;
    const from = el.getBoundingClientRect();
    el.classList.remove("lifted");
    delete el.dataset.dragging;
    el.style.translate = "";
    if (cancelled) slide(() => { saved = before; apply(); }, el);
    const to = el.getBoundingClientRect();
    if (!matchMedia("(prefers-reduced-motion: reduce)").matches) {
      el.animate([{ translate: `${from.x - to.x}px ${from.y - to.y}px` }, { translate: "0 0" }],
        { duration: SLIDE_MS, easing: EASE });
    }
    if (held) addEventListener("pointerup", swallowClick, { capture: true, once: true });
    else swallowClick();
    apply();
    if (!cancelled && saved.join() !== before.join()) store({ order: saved });
  }

  container.addEventListener("pointerdown", event => {
    if (active || recovering || event.button !== 0 || !event.isPrimary || event.target.closest(KEEPS_POINTER)) return;
    const el = items().find(item => item.contains(event.target));
    if (!el || items().length < 2) return;
    if (handle && !el.contains(event.target.closest(handle))) return;
    const stop = new AbortController();
    const touch = event.pointerType === "touch";
    const options = { capture: true, signal: stop.signal };
    active = { el, id: event.pointerId, start: { x: event.clientX, y: event.clientY }, before: [...saved], stop };
    if (touch) active.timer = setTimeout(lift, HOLD_MS);
    addEventListener("pointermove", move => {
      if (move.pointerId !== active.id) return;
      const point = { x: move.clientX, y: move.clientY };
      const far = Math.hypot(point.x - active.start.x, point.y - active.start.y);
      if (!active.lifted) {
        // Касание, поехавшее раньше срока, — это прокрутка.
        if (touch) { if (far > TOUCH_SLOP) finish(false); return; }
        if (far <= SLOP) return;
        lift();
      }
      follow(point);
      reorder(point);
      follow(point);
    }, options);
    addEventListener("pointerup", up => { if (up.pointerId === active.id) finish(false); }, options);
    addEventListener("pointercancel", () => finish(true), options);
    addEventListener("keydown", pressed => {
      if (pressed.key !== "Escape" || !active.lifted) return;
      pressed.preventDefault();
      pressed.stopPropagation();
      finish(true, true);
    }, options);
    addEventListener("selectstart", selecting => selecting.preventDefault(), options);
    addEventListener("dragstart", dragging => dragging.preventDefault(), options);
    addEventListener("touchmove", moving => { if (active.lifted) moving.preventDefault(); },
      { capture: true, passive: false, signal: stop.signal });
    addEventListener("contextmenu", menu => { if (active.lifted) menu.preventDefault(); }, options);
  });

  container.addEventListener("keydown", pressed => {
    if (!(pressed.ctrlKey || pressed.metaKey) || !pressed.shiftKey || active || recovering) return;
    const by = { ArrowUp: -1, ArrowLeft: -1, ArrowDown: 1, ArrowRight: 1 }[pressed.key];
    if (!by || pressed.target.closest(KEEPS_POINTER)) return;
    const el = items().find(item => item.contains(pressed.target));
    if (!el || (handle && !el.contains(pressed.target.closest(handle)))) return;
    pressed.preventDefault();
    step(el, by);
  });

  const group = {
    name,
    stamp() {
      if (!writing) return changes;
      reloadPending = true;
      return null;
    },
    adopt(snapshot, stamp) {
      if (writing) {
        reloadPending = true;
        return;
      }
      if (active || stamp !== changes) return;
      applySnapshot(snapshot);
    },
    reset() {
      if (recovering || (!saved.length && (writing || version == null))) return;
      saved = [];
      apply();
      store(null, "Порядок не сбросился.");
    },
  };
  groups.add(group);
  let width = 0;
  new ResizeObserver(([entry]) => {
    if (entry.contentRect.width === width || active) return;
    width = entry.contentRect.width;
    fill();
  }).observe(container);
  // Блоки появляются после загрузки данных: расставляем и новые.
  new MutationObserver(() => { if (!active) apply(); }).observe(container, { childList: true, subtree: true });
  return group;
}
