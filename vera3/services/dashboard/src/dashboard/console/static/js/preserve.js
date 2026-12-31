/** Сохранение состояния экрана вокруг фоновой перерисовки: живое обновление меняет только
 * данные, а прокрутка, фокус с выделением, набранное и раскрытые <details> остаются как были.
 * Состояние записи (поле, фокус, details) возвращается только узлу с тем же устойчивым адресом:
 * звено адреса — ключ объекта (data-key, data-id, id…), имя самого поля или единственный узел
 * своего тега и класса. Узел, найденный лишь по порядку среди одинаковых, состояния не получает. */
import { noteScrolled, scrolledIn } from "./scrolling.js";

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

/** Значение изменено кодом от имени пользователя (кнопка-фильтр): считать его набранным. */
export function touched(field) {
  field[USER] = true;
}

const FIELDS = "input, textarea, select";
const IDENTITY = ["key", "id", "task", "connector", "registration", "session", "agent", "profile"];
const SECRET = /token|secret|key|password/i;

function secret(el) {
  return el.type === "file" || el.type === "password" || el.hasAttribute("data-secret")
    || SECRET.test(`${el.name} ${el.autocomplete} ${el.id}`);
}

const shape = (node) => node.tagName + "." + node.className;

/** Звено адреса или null, если узел нельзя отличить от соседей. */
function segment(el) {
  let id = null;
  for (const name of IDENTITY) {
    const value = el.dataset?.[name];
    if (value) { id = `${name}:${value}`; break; }
  }
  if (id === null && el.id) id = "#" + el.id;
  if (id === null && el.matches?.(FIELDS)) {
    const name = el.name || el.getAttribute("aria-label") || el.placeholder;
    if (name) id = "f:" + name;
  }
  const peers = [...el.parentElement.children];
  if (id !== null) return peers.filter((s) => s !== el && segment1(s) === id).length ? null : id;
  return peers.filter((s) => shape(s) === shape(el)).length === 1 ? shape(el) : null;
}

function segment1(el) {
  for (const name of IDENTITY) if (el.dataset?.[name]) return `${name}:${el.dataset[name]}`;
  if (el.id) return "#" + el.id;
  if (el.matches?.(FIELDS)) {
    const name = el.name || el.getAttribute("aria-label") || el.placeholder;
    if (name) return "f:" + name;
  }
  return null;
}

/** Адрес узла: звенья от корня к узлу; null, если на пути есть неотличимый узел. */
function address(node, root) {
  const parts = [];
  for (let el = node; el && el !== root; el = el.parentElement) {
    const part = segment(el);
    if (part === null) return null;
    parts.unshift(part);
  }
  return parts;
}

/** Прокрутке адрес нужен только как подсказка: контейнеры без ключа сопоставляются по порядку. */
function looseAddress(node, root) {
  const parts = [];
  for (let el = node; el && el !== root; el = el.parentElement) {
    parts.unshift(segment1(el) ?? el.tagName + [...el.parentElement.children].filter((s) => s.tagName === el.tagName).indexOf(el));
  }
  return parts;
}

/** Узел по адресу: спуск от корня. Адреса всего дерева не считаются: на списке в сотни строк это секунды. */
function follow(root, parts, step) {
  let el = root;
  for (const part of parts) if (!(el = step([...el.children], part))) return null;
  return el;
}

const strictStep = (children, part) => {
  const found = children.find((el) => (segment1(el) ?? shape(el)) === part);
  return found && segment(found) === part ? found : null;
};

const looseStep = (children, part) => {
  const seen = {};
  return children.filter((el) => {
    const index = seen[el.tagName] = (seen[el.tagName] ?? -1) + 1;
    return (segment1(el) ?? el.tagName + index) === part;
  }).at(-1);
};

const within = (root, node) => node.isConnected && root.contains(node);

/** Тот же узел, если он остался на своём месте, иначе узел нового дерева с тем же адресом. */
function heir(root, { node, addr }) {
  if (within(root, node) && address(node, root)?.join("\n") === addr.join("\n")) return node;
  return follow(root, addr, strictStep);
}

function scrollers(root) {
  const found = [];
  // Прокручиваемые предки: окно сжимается и клампит прокрутку, когда содержимое пересобирают.
  for (let el = root.parentElement; el; el = el.parentElement) {
    if (el.scrollTop || el.scrollLeft) found.push({ node: el, top: el.scrollTop, left: el.scrollLeft });
  }
  for (const el of scrolledIn(root)) {
    found.push({ node: el, addr: looseAddress(el, root), top: el.scrollTop, left: el.scrollLeft });
  }
  return found;
}

/** Снимок состояния под `root`: только то, что менял пользователь, и только у узлов с устойчивым адресом. */
export function capture(root) {
  const snap = { scroll: scrollers(root), fields: [], details: [], focus: null };
  for (const el of root.querySelectorAll(FIELDS)) {
    if (!el[USER] || secret(el)) continue;
    const addr = address(el, root);
    if (addr !== null) snap.fields.push({ node: el, addr, value: el.value, checked: el.checked });
  }
  for (const el of root.querySelectorAll("details")) {
    const addr = el[USER] ? address(el, root) : null;
    if (addr !== null) snap.details.push({ node: el, addr, open: el.open });
  }
  const active = document.activeElement;
  if (active && active !== document.body && root.contains(active) && !secret(active)) {
    const addr = address(active, root);
    if (addr !== null) {
      snap.focus = { node: active, addr };
      try { snap.focus.range = [active.selectionStart, active.selectionEnd, active.selectionDirection]; } catch { /* нет выделения */ }
    }
  }
  return snap;
}

/** Вернуть снимок в новое дерево. `fire` повторяет oninput/onchange у замкнутых на поле фильтров. */
export function restore(root, snap, { fire = false } = {}) {
  for (const saved of snap.details) {
    const el = heir(root, saved);
    if (el?.tagName !== "DETAILS") continue;
    if (el.open !== saved.open) el.open = saved.open;
    el[USER] = true;
  }
  for (const saved of snap.fields) {
    const el = heir(root, saved);
    if (!el || el === saved.node || el.tagName !== saved.node.tagName || el.type !== saved.node.type) continue;
    if (el.type === "checkbox" || el.type === "radio") {
      if (el.checked === saved.checked) continue;
      el.checked = saved.checked;
    } else {
      if (el.value === saved.value) continue;
      // Выбранного варианта больше нет: остаётся значение нового дерева.
      if (el.tagName === "SELECT" && ![...el.options].some((o) => o.value === saved.value)) continue;
      el.value = saved.value;
    }
    el[USER] = true;
    if (fire) el.dispatchEvent(new Event(el.tagName === "SELECT" || el.type === "checkbox" ? "change" : "input", { bubbles: true }));
  }
  if (snap.focus && !within(root, snap.focus.node)) {
    const el = follow(root, snap.focus.addr, strictStep);
    if (el?.matches("input, textarea, select, button, summary, a[href], [tabindex]") && !secret(el)) {
      el.focus({ preventScroll: true });
      const range = snap.focus.range;
      if (range?.[0] != null) try { el.setSelectionRange(...range); } catch { /* тип поля без выделения */ }
    }
  }
  for (const saved of snap.scroll) {
    const el = saved.addr === undefined || within(root, saved.node) ? saved.node : follow(root, saved.addr, looseStep);
    if (!el) continue;
    noteScrolled(el);
    if (el.scrollTop !== saved.top) el.scrollTop = saved.top;
    if (el.scrollLeft !== saved.left) el.scrollLeft = saved.left;
  }
}

/** Выполнить перерисовку `change` и вернуть состояние. */
export function preserve(root, change, options) {
  const snap = capture(root);
  try {
    return change();
  } finally {
    restore(root, snap, options);
  }
}
