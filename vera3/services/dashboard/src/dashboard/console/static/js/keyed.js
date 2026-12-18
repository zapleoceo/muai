/** Точечная правка списка по ключам (docs/console-live-store.md): новый узел — только для
 * новой записи, правка — только у записи с другой подписью, остальные узлы не трогаются.
 * Узел, с которым сейчас работает пользователь (ввод в фокусе, открытое меню, перетаскивание),
 * не правится: изменение ждёт, `reconcile` вернёт held=true, и экран повторит его позже. */
import { patchNode } from "./patch.js";

const SIG = Symbol("sig");

export function busy(node) {
  const active = document.activeElement;
  if (active && node.contains(active) && active.matches("input, textarea, select, [contenteditable]")) return true;
  return Boolean(node.querySelector("[aria-expanded=true], [data-dragging]") || node.matches("[data-dragging]"));
}

function place(parent, node, before) {
  if (node === before) return;
  if (parent.moveBefore && node.parentNode === parent) parent.moveBefore(node, before);
  else {
    const focus = node.contains(document.activeElement) && document.activeElement;
    parent.insertBefore(node, before);
    if (focus) focus.focus({ preventScroll: true });
  }
}

/**
 * @param {Element} parent контейнер: его дети с data-key — записи списка
 * @param {any[]} items записи в нужном порядке
 * @param {{key:(i)=>string, sig:(i)=>string, create:(i)=>Element,
 *   update?:(node, i)=>Element|void, hold?:(node)=>boolean}} spec
 *   update может вернуть новый узел — он встанет на место старого.
 * @returns {{held:boolean, created:number, updated:number, removed:number}}
 */
export function reconcile(parent, items, { key, sig, create, update = null, hold = busy }) {
  const stats = { held: false, created: 0, updated: 0, removed: 0 };
  const existing = new Map();
  for (const child of parent.children) if (child.dataset.key !== undefined) existing.set(child.dataset.key, child);
  const wanted = items.map((item) => {
    const id = key(item);
    const signature = sig(item);
    let node = existing.get(id);
    existing.delete(id);
    if (!node) {
      node = create(item);
      node.dataset.key = id;
      node[SIG] = signature;
      stats.created += 1;
    } else if (node[SIG] !== signature) {
      if (hold(node)) stats.held = true;
      else {
        const replaced = update ? update(node, item) : null;
        if (replaced && replaced !== node) {
          node.replaceWith(replaced);
          replaced.dataset.key = id;
          node = replaced;
        } else if (!update) {
          const next = create(item);
          next.dataset.key = id;
          patchNode(node, next);
        }
        node[SIG] = signature;
        stats.updated += 1;
      }
    }
    return node;
  });
  for (const node of existing.values()) {
    if (hold(node)) stats.held = true;
    else {
      node.remove();
      stats.removed += 1;
    }
  }
  let before = parent.firstElementChild;
  for (const node of wanted) {
    while (before && before.dataset.key === undefined && before !== node) before = before.nextElementSibling;
    if (node !== before) place(parent, node, before);
    before = node.nextElementSibling;
  }
  return stats;
}

/** Отложенная правка: повторить, когда пользователь закончит (фокус ушёл, отпустил, закрыл меню). */
export function whenFree(root, again) {
  const events = ["focusout", "pointerup", "keyup", "toggle", "dragend"];
  let timer = null;
  const retry = () => {
    clearTimeout(timer);
    timer = setTimeout(() => {
      for (const type of events) root.removeEventListener(type, retry, true);
      again();
    }, 50);
  };
  for (const type of events) root.addEventListener(type, retry, true);
}
