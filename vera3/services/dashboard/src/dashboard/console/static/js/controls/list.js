/** Список вариантов для любого `select`: стрелки, Enter, Escape, набор буквами, поиск в длинном
 * списке. Сам `select` остаётся хранителем значения, поэтому формы и обработчики не меняются. */
import { h } from "../dom.js";
import { closePopup, openPopup } from "./popup.js";

const SEARCH_FROM = 8, TYPE_PAUSE = 700;
let serial = 0;

const fold = text => text.toLocaleLowerCase("ru").replace(/ё/g, "е");

function nameOf(select) {
  return select.getAttribute("aria-label") || select.labels?.[0]?.querySelector("span")?.textContent || "Выбор";
}

/** `data-custom` на `select` — шаблон значения, которое можно набрать самому. */
function customRow(select, query) {
  const pattern = select.dataset.custom;
  if (!pattern || !query || !new RegExp("^(?:" + pattern + ")$").test(query)) return null;
  const taken = [...select.options].some(o => fold(o.value) === fold(query) || fold(o.text) === fold(query));
  return taken ? null : { value: query, text: "Добавить «" + query + "»", fresh: true };
}

export function openList(select) {
  const id = "ctl-list-" + ++serial;
  const searchable = select.options.length >= SEARCH_FROM || Boolean(select.dataset.custom);
  const list = h("div", { class: "ctl-options", id, role: "listbox", tabIndex: -1, "aria-label": nameOf(select) });
  const search = searchable && h("input", { type: "search", class: "ctl-search", placeholder: "Поиск",
    autocomplete: "off", role: "combobox", "aria-label": "Поиск: " + nameOf(select), "aria-expanded": "true",
    "aria-controls": id });
  const panel = h("div", { class: "ctl-list" }, search, list);
  const owner = search || list;
  let rows = [], active = -1, typed = "", typedAt = 0;

  function highlight(index, scroll = true) {
    rows[active]?.node.classList.remove("on");
    active = index;
    const row = rows[active];
    if (!row) { owner.removeAttribute("aria-activedescendant"); return; }
    row.node.classList.add("on");
    owner.setAttribute("aria-activedescendant", row.node.id);
    if (scroll) row.node.scrollIntoView({ block: "nearest" });
  }

  function pick(row) {
    if (!row || row.disabled) return;
    if (row.fresh) select.append(h("option", { value: row.value }, row.value));
    const before = select.value;
    select.value = row.value;
    closePopup(true);
    if (!row.fresh && before === row.value && !select.hasAttribute("data-reselect")) return;
    select.dispatchEvent(new Event("input", { bubbles: true }));
    select.dispatchEvent(new Event("change", { bubbles: true }));
  }

  function draw() {
    const query = search ? search.value.trim() : "";
    const needle = fold(query);
    rows = [];
    const nodes = [];
    let group = "";
    for (const option of select.options) {
      if (option.hidden || (needle && !fold(option.text + " " + option.value).includes(needle))) continue;
      const title = option.parentElement.tagName === "OPTGROUP" ? option.parentElement.label : "";
      if (title && title !== group) nodes.push(h("div", { class: "ctl-group", role: "presentation" }, title));
      group = title;
      add(nodes, { value: option.value, text: option.text, disabled: option.disabled, selected: option.selected });
    }
    const extra = customRow(select, query);
    if (extra) add(nodes, extra);
    if (!rows.length) nodes.push(h("div", { class: "ctl-none" }, "Ничего не найдено"));
    list.replaceChildren(...nodes);
    const chosen = needle ? -1 : rows.findIndex(row => row.selected);
    active = -1;
    highlight(chosen >= 0 ? chosen : rows.findIndex(row => !row.disabled), false);
  }

  function add(nodes, row) {
    const index = rows.length;
    row.node = h("div", { class: "ctl-option", id: id + "-" + index, role: "option",
      "aria-selected": String(Boolean(row.selected)), "aria-disabled": row.disabled ? "true" : null,
      onpointermove: () => { if (active !== index && !row.disabled) highlight(index, false); },
      onmousedown: event => event.preventDefault(),
      onclick: () => pick(row) }, h("span", {}, row.text));
    rows.push(row);
    nodes.push(row.node);
  }

  function step(from, by) {
    for (let i = from + by; i >= 0 && i < rows.length; i += by) if (!rows[i].disabled) return highlight(i);
  }

  function byLetters(key) {
    const now = Date.now();
    typed = now - typedAt > TYPE_PAUSE ? fold(key) : typed + fold(key);
    typedAt = now;
    const found = rows.findIndex(row => !row.disabled && fold(row.text).startsWith(typed));
    if (found >= 0) highlight(found);
  }

  panel.addEventListener("keydown", event => {
    const key = event.key;
    // Escape и стрелки принадлежат списку: иначе оболочка закроет карточку под ним.
    if (key === "Tab") { closePopup(true); return; }
    event.stopPropagation();
    if (key === "Escape") { event.preventDefault(); closePopup(true); }
    else if (key === "ArrowDown") { event.preventDefault(); step(active, 1); }
    else if (key === "ArrowUp") { event.preventDefault(); step(active, -1); }
    else if (key === "Home" && !search) { event.preventDefault(); step(-1, 1); }
    else if (key === "End" && !search) { event.preventDefault(); step(rows.length, -1); }
    else if (key === "Enter" || (key === " " && !search)) { event.preventDefault(); pick(rows[active]); }
    else if (!search && key.length === 1 && !event.ctrlKey && !event.metaKey) byLetters(key);
  });

  draw();
  const replace = openPopup(select, panel);
  if (search) search.addEventListener("input", () => { draw(); replace(); });
  // Каталог мог догрузиться, пока список открыт.
  const watch = new MutationObserver(() => {
    if (!panel.isConnected) return watch.disconnect();
    draw();
    replace();
  });
  watch.observe(select, { childList: true, subtree: true, characterData: true });
  // На сенсорном экране поиск сам не берёт фокус: клавиатура закрыла бы половину списка.
  const touch = matchMedia("(pointer: coarse)").matches;
  (search && !touch ? search : list).focus({ preventScroll: true });
  rows[active]?.node.scrollIntoView({ block: "nearest" });
}
