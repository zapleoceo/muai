/** Поиск человека по имени или нику: подсказки, стрелки, Enter. */
import { api, box, button, h, sub } from "../kit.js";

const WAIT_MS = 220;
const MIN_LETTERS = 2;

/** @param {(person:{id:number,name:string}) => void} choose */
export function peopleSearch(choose) {
  const query = h("input", { type: "search", maxLength: 80, placeholder: "Найти человека", "aria-label": "Найти человека" });
  const matches = box("vera-map-matches");
  const element = box("vera-map-search", query, matches);
  let turn = 0, timer, found = [];
  matches.hidden = true;

  function close() {
    turn++;
    clearTimeout(timer);
    matches.hidden = true;
  }

  function use(person) {
    close();
    query.value = person.name;
    choose(person);
  }

  async function find() {
    const mine = ++turn, name = query.value.trim();
    if (name.length < MIN_LETTERS) return [];
    try {
      const { people } = await api("vera/people/search?" + new URLSearchParams({ q: name }));
      if (mine !== turn || !element.isConnected) return [];
      found = people;
      matches.replaceChildren(...people.map(p => {
        const row = button(p.name, () => use(p));
        if (p.username) row.append(sub("@" + p.username));
        return row;
      }), ...(people.length ? [] : [sub("Совпадений нет.")]));
    } catch (error) {
      if (mine !== turn) return [];
      found = [];
      matches.replaceChildren(sub(error.message));
    }
    matches.hidden = false;
    return found;
  }

  query.oninput = () => {
    close();
    found = [];
    if (query.value.trim().length >= MIN_LETTERS) timer = setTimeout(find, WAIT_MS);
  };
  element.onkeydown = async e => {
    if (e.key === "Escape" && !matches.hidden) { e.stopPropagation(); close(); query.focus(); return; }
    const rows = [...matches.querySelectorAll("button")], at = rows.indexOf(document.activeElement);
    if (!matches.hidden && (e.key === "ArrowDown" || e.key === "ArrowUp")) {
      e.preventDefault();
      (rows[at + (e.key === "ArrowDown" ? 1 : -1)] ?? (e.key === "ArrowUp" ? query : rows.at(-1)))?.focus();
      return;
    }
    if (e.key !== "Enter" || e.target !== query) return;
    e.preventDefault();
    clearTimeout(timer);
    const [first] = found.length ? found : await find();
    if (first) use(first);
  };
  element.onfocusout = e => { if (!element.contains(e.relatedTarget)) close(); };
  return element;
}
