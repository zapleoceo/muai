/** «Люди»: карта по близости и кругам, поиск, карточка рядом и возврат по шагам. */
import { api, box, button, h, sub, tabs } from "../kit.js";
import { plural } from "../ui.js";
import { createMap } from "./vera-map.js";
import { circleTokens } from "./vera-map-paint.js";
import { agoText, RING_NAMES } from "./vera-map-text.js";
import { peopleSearch } from "./vera-people-search.js";
import { showPerson } from "./vera-person.js";

const PERIODS = [["0", "За всё время"], ["365", "За год"], ["31", "За месяц"]];
const NEAREST_SHOWN = 15;

export function peopleView(root) {
  const title = h("h1", {}, "Люди"), status = h("small", { class: "muted", role: "status" }, "Загрузка…");
  const back = button("Назад", () => goBack(), "plain vera-map-back", "next");
  const home = button("Мои люди", () => go({ center: null, selected: null, circle: null }), "plain", "team");
  const circles = h("div", { class: "vera-map-circles", role: "group", "aria-label": "Круги общения" });
  const periods = box("vera-map-periods");
  const panel = h("aside", { class: "vera-map-panel", "aria-label": "Карточка человека" });
  const note = box("vera-map-note");
  const map = createMap({ pick: id => pick(id), center: id => go({ center: id, selected: null, circle: null }), back: () => goBack() });
  const search = peopleSearch(person => pick(person.id));
  let state = { center: null, selected: null, circle: null }, data, period = "0", asked = 0, drawn;
  const trail = [];

  const person = id => data?.people.find(p => p.id === id);
  const same = (a, b) => a.center === b.center && a.selected === b.selected && a.circle === b.circle;

  function go(next) {
    if (next.center === data?.owner_id) next = { ...next, center: null };
    if (same(next, state)) return;
    trail.push(state);
    apply(next);
  }

  /** @returns {boolean} было ли куда возвращаться */
  function goBack() {
    if (!trail.length) return false;
    apply(trail.pop());
    return true;
  }

  /** Сосед есть на карте — показываем его здесь; нет — карта строится вокруг него. */
  function pick(id) {
    if (!Number.isSafeInteger(id) || id < 1) return;
    if (id === data?.center?.id) go({ ...state, selected: null });
    else if (person(id)) {
      const circle = state.circle === null || person(id).circle === state.circle ? state.circle : null;
      go({ ...state, circle, selected: id });
    } else go({ center: id, selected: null, circle: null });
  }

  async function apply(next, { reload = false } = {}) {
    const mine = ++asked, before = state;
    state = next;
    back.hidden = !trail.length;
    home.hidden = next.center === null;
    if (reload || !data || before.center !== next.center) {
      status.textContent = "Загрузка…";
      try {
        const fresh = await api("vera/people/map" + (next.center ? "?center=" + next.center : ""));
        if (mine !== asked || !root.isConnected) return;
        data = fresh;
        drawn = undefined;
      } catch (error) {
        if (mine === asked) status.textContent = error.message;
        return;
      }
    }
    if (next.selected && !person(next.selected)) state = next = { ...next, selected: null };
    if (next.circle !== null && !data.circles[next.circle]) state = next = { ...next, circle: null };
    paintMap(next);
    paintPanel(next);
  }

  function paintMap(next) {
    const count = data.people.length;
    title.textContent = next.center === null ? "Люди" : data.center.name;
    status.textContent = count ? `${count} ${plural(count, "человек", "человека", "человек")} · `
      + `${data.circles.length} ${plural(data.circles.length, "круг", "круга", "кругов")}` : "";
    stage.hidden = !count;
    blank.hidden = Boolean(count);
    paintCircles(next);
    if (!count) return;
    const key = `${data.center.id}/${next.circle}`;
    const sameCenter = drawn?.data === data;
    if (drawn?.key !== key || !sameCenter) map.show(data, next.circle, sameCenter || drawn?.center === data.center.id);
    drawn = { key, data, center: data.center.id };
    map.select(next.selected);
    if (next.selected) map.reveal(next.selected);
  }

  function paintCircles(next) {
    const tokens = circleTokens(data.circles);
    circles.replaceChildren(...(data.circles.length > 1 ? data.circles.map((c, i) => {
      const chip = button("", () => go({ ...state, circle: state.circle === i ? null : i, selected: null }), "plain vera-map-chip");
      chip.append(h("i", { "aria-hidden": "true" }), h("span", {}, c.name), sub(String(c.count)));
      chip.style.setProperty("--chip", `var(${tokens[i]})`);
      chip.setAttribute("aria-pressed", String(next.circle === i));
      return chip;
    }) : []));
  }

  function paintPeriods() {
    periods.replaceChildren(tabs(PERIODS, period, id => { period = id; map.since(Number(id)); paintPeriods(); }));
  }

  function personButton(p) {
    const row = button("", () => pick(p.id), "plain vera-map-near");
    row.append(h("b", {}, p.name), sub([data.circles[p.circle].name, agoText(p.last_at)].join(" · ")));
    return h("li", {}, row);
  }

  /** Никто не выбран: те же близкие словами — ответ без карты и для чтения с экрана. */
  function overview() {
    const shown = data.people.filter(p => state.circle === null || p.circle === state.circle).slice(0, NEAREST_SHOWN);
    const parts = RING_NAMES.flatMap((name, ring) => {
      const near = shown.filter(p => p.ring === ring);
      return near.length ? [h("h3", {}, name), h("ul", { class: "rows" }, ...near.map(personButton))] : [];
    });
    return box("vera-person", h("h2", {}, state.circle === null ? "Кто ближе всех" : data.circles[state.circle].name), ...parts);
  }

  function paintPanel({ selected, center }) {
    const id = selected ?? center;
    if (id === null) { panel.replaceChildren(overview()); return; }
    const card = box("vera-person"), known = person(id);
    panel.replaceChildren(card);
    panel.scrollTop = 0;
    showPerson(card, id, {
      known: known && { ...known, circleName: data.circles[known.circle].name },
      around: center === id ? null : () => go({ center: id, selected: null, circle: null }),
      focus: pick,
      connected: connections => {
        if (state.selected !== id) return;
        map.select(id, connections.map(c => [c.other_id, Math.max(0, Math.min(1, c.weight ?? 0))]));
      },
      done: () => apply(state, { reload: true }),
    });
    if (getComputedStyle(panel).getPropertyValue("--vera-map-stacked").trim() === "yes") {
      panel.scrollIntoView({ block: "nearest" });
    }
  }

  const stage = box("vera-map-frame", map.element, note);
  const blank = box("vera-map-empty", "Здесь появятся люди, с которыми есть переписка или записанная связь.");
  blank.hidden = true;
  note.append(periods, h("span", {}, "Чем ближе к центру, тем чаще и недавнее общение. Бледные точки — давно не общались."));
  back.hidden = home.hidden = true;
  root.replaceChildren(h("div", { class: "page vera-map-page" },
    box("vera-map-header", back, box("vera-map-title", title, status), home, search),
    circles,
    box("vera-map-deck", box("vera-map-main", stage, blank), panel)));
  paintPeriods();
  apply(state);
  return {
    refresh: ({ keepInput = true } = {}) => { if (!keepInput) return apply(state, { reload: true }); },
    aim: params => { if (params?.focus) aim(Number(params.focus)); },
  };

  /** Переход из другого раздела может прийти раньше первой загрузки карты. */
  async function aim(id) {
    if (!data) await apply(state);
    pick(id);
  }
}
