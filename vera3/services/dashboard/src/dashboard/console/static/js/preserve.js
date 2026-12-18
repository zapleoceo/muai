/** Сохранение состояния экрана вокруг фоновой перерисовки: живое обновление меняет только
 * данные, а прокрутка, фокус с выделением, набранное и раскрытые <details> остаются как были.
 * Узлы сопоставляются по адресу от корня: data-key, id, иначе тег и номер среди одноимённых. */

// Пользователь трогал поле или раскрывал блок: только такое состояние принадлежит ему.
const USER = Symbol("user");
for (const type of ["input", "change"]) {
  document.addEventListener(type, (event) => { event.target[USER] = true; }, true);
}
document.addEventListener("click", (event) => {
  const summary = event.target.closest?.("summary");
  if (summary?.parentElement) summary.parentElement[USER] = true;
}, true);
// После отправки формы поле пустое: прежнее значение возвращать нельзя.
document.addEventListener("submit", (event) => {
  for (const field of event.target.elements ?? []) field[USER] = false;
}, true);

const FIELDS = "input, textarea, select";

function address(node, root) {
  const parts = [];
  for (let el = node; el && el !== root; el = el.parentElement) {
    const key = el.dataset?.key ?? (el.id ? "#" + el.id : null);
    if (key !== null) parts.push("k:" + key);
    else parts.push(el.tagName + [...el.parentElement.children].filter((s) => s.tagName === el.tagName).indexOf(el));
  }
  return parts.join("/");
}

function scrollers(root) {
  const found = [];
  // Прокручиваемые предки: окно сжимается и клампит прокрутку, когда содержимое пересобирают.
  for (let el = root.parentElement; el; el = el.parentElement) {
    if (el.scrollTop || el.scrollLeft) found.push({ node: el, top: el.scrollTop, left: el.scrollLeft });
  }
  for (const el of [root, ...root.querySelectorAll("*")]) {
    if (el.scrollTop || el.scrollLeft) found.push({ node: el, addr: address(el, root), top: el.scrollTop, left: el.scrollLeft });
  }
  return found;
}

/** Снимок состояния под `root`. `fields: "all"` берёт все поля, иначе только тронутые пользователем. */
export function capture(root, { fields = "user" } = {}) {
  const snap = { scroll: scrollers(root), fields: [], details: [], focus: null };
  for (const el of root.querySelectorAll(FIELDS)) {
    if (fields !== "all" && !el[USER]) continue;
    snap.fields.push({ node: el, addr: address(el, root), value: el.value, checked: el.checked });
  }
  for (const el of root.querySelectorAll("details")) {
    if (el[USER]) snap.details.push({ addr: address(el, root), open: el.open });
  }
  const active = document.activeElement;
  if (active && active !== document.body && root.contains(active)) {
    snap.focus = { node: active, addr: address(active, root) };
    try { snap.focus.range = [active.selectionStart, active.selectionEnd, active.selectionDirection]; } catch { /* нет выделения */ }
  }
  return snap;
}

/** Вернуть снимок в новое дерево. `fire` повторяет oninput/onchange у замкнутых на поле фильтров. */
export function restore(root, snap, { fire = false } = {}) {
  if (!snap.scroll.length && !snap.fields.length && !snap.details.length && !snap.focus) return;
  const index = new Map();
  for (const el of [root, ...root.querySelectorAll("*")]) index.set(address(el, root) || "", el);
  const find = ({ node, addr }) => (node.isConnected && root.contains(node) ? node : index.get(addr));
  for (const saved of snap.details) {
    const el = index.get(saved.addr);
    if (el?.tagName === "DETAILS" && el.open !== saved.open) el.open = saved.open;
    if (el) el[USER] = true;
  }
  for (const saved of snap.fields) {
    const el = index.get(saved.addr);
    if (!el || el === saved.node || el.tagName !== saved.node.tagName) continue;
    const changed = el.type === "checkbox" || el.type === "radio" ? el.checked !== saved.checked : el.value !== saved.value;
    if (!changed) continue;
    el.value = saved.value;
    if (el.type === "checkbox" || el.type === "radio") el.checked = saved.checked;
    else if (el.tagName === "SELECT" && el.value !== saved.value) continue; // нового варианта нет в списке
    el[USER] = true;
    if (fire) el.dispatchEvent(new Event(el.tagName === "SELECT" || el.type === "checkbox" ? "change" : "input", { bubbles: true }));
  }
  if (snap.focus && !(snap.focus.node.isConnected && root.contains(snap.focus.node))) {
    const el = index.get(snap.focus.addr);
    if (el && el.matches?.("input, textarea, select, button, summary, a[href], [tabindex]")) {
      el.focus({ preventScroll: true });
      const range = snap.focus.range;
      if (range?.[0] != null) try { el.setSelectionRange(...range); } catch { /* тип поля без выделения */ }
    }
  }
  for (const saved of snap.scroll) {
    const el = saved.addr === undefined ? saved.node : find(saved);
    if (!el) continue;
    if (el.scrollTop !== saved.top) el.scrollTop = saved.top;
    if (el.scrollLeft !== saved.left) el.scrollLeft = saved.left;
  }
}

/** Выполнить перерисовку `change` и вернуть состояние. */
export function preserve(root, change, options) {
  const snap = capture(root, options);
  try {
    return change();
  } finally {
    restore(root, snap, options);
  }
}
