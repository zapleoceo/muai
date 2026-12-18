/** Синхронизация экрана Офиса с новым деревом из h(). У интерактивных строк
 * ключ задаёт адрес действия, поэтому обработчик остаётся на исходном узле. */
function key(node) {
  return node.dataset?.key ?? (node.nodeName === "OPTION" ? node.value : null);
}

/** Привести узел к новому дереву на месте: обработчики, фокус и раскрытые блоки остаются. */
export function patchNode(node, next, studio = false) {
  sync(node, next, studio);
}

function sync(node, next, studio) {
  if (node === next) return;
  if (node.nodeType === Node.TEXT_NODE) {
    if (node.data !== next.data) node.data = next.data;
    return;
  }
  // Виджет со своим состоянием (график, подтверждение действия) обновляется целиком
  // только при смене его параметров. Открытый details и поля формы принадлежат пользователю.
  if (next.hasAttribute("data-draft")) return;
  if (next.renderKey !== undefined || next.hasAttribute("data-local")) {
    if (node.renderKey !== next.renderKey || node.dataset.local !== next.dataset.local) {
      const focused = node.contains(document.activeElement);
      const target = focused && document.activeElement.tagName === "SUMMARY" && next.querySelector("summary");
      node.replaceWith(next);
      if (target) target.focus({ preventScroll: true });
    }
    return;
  }
  if (studio) {
    // Кнопки Studio замыкают свежие данные даже при неизменном тексте.
    if (node.onclick || next.onclick) node.onclick = next.onclick;
  } else if (node.matches("input, textarea, form button, form .error") || node.isEqualNode(next)) return;
  const local = (name) => name === "open" && node.tagName === "DETAILS";
  for (const name of node.getAttributeNames()) {
    if (!local(name) && !next.hasAttribute(name)) node.removeAttribute(name);
  }
  for (const { name, value } of next.attributes) {
    if (!local(name) && node.getAttribute(name) !== value) node.setAttribute(name, value);
  }
  patchChildren(node, [...next.childNodes], studio);
  if (node.matches("select[data-value]") && node.value !== next.dataset.value) node.value = next.dataset.value;
}

export function patchChildren(parent, children, studio = false) {
  const keyed = new Map();
  const plain = new Map();
  for (const child of parent.childNodes) {
    const id = key(child);
    if (id !== null) keyed.set(id, child);
    else {
      if (!plain.has(child.nodeName)) plain.set(child.nodeName, []);
      plain.get(child.nodeName).push(child);
    }
  }
  const pairs = children.map((next) => {
    const id = key(next);
    const node = id === null ? plain.get(next.nodeName)?.shift() : keyed.get(id);
    if (id !== null) keyed.delete(id);
    return [node?.nodeName === next.nodeName ? node : null, next];
  });
  const keep = new Set(pairs.map(([node]) => node));
  for (const child of [...parent.childNodes]) if (!keep.has(child)) child.remove();
  let before = parent.firstChild;
  for (const [node, next] of pairs) {
    if (!node) {
      parent.insertBefore(next, before);
      continue;
    }
    if (node !== before) {
      if (parent.moveBefore) parent.moveBefore(node, before);
      else {
        const focus = node.contains(document.activeElement) && document.activeElement;
        parent.insertBefore(node, before);
        if (focus) focus.focus({ preventScroll: true });
      }
    }
    before = node.nextSibling;
    sync(node, next, studio);
  }
}
