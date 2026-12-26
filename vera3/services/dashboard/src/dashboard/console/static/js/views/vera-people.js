/** «Люди»: карта по близости и кругам, поиск, карточка рядом и возврат по шагам. */
import { api, box, button, h, sub, tabs } from "../kit.js";
import { plural } from "../ui.js";
import { createMap } from "./vera-map.js";
import { circleTokens } from "./vera-map-paint.js";
import { agoText, KIN_NAME, RING_NAMES } from "./vera-map-text.js";
import { peopleSearch } from "./vera-people-search.js";
import { showPerson } from "./vera-person.js";

const PERIODS = [["0", "За всё время"], ["365", "За год"], ["31", "За месяц"]];
const NEAREST_SHOWN = 15;
const OWNER = { center: null, selected: null, circle: null };
const same = (a, b) => a.center === b.center && a.selected === b.selected && a.circle === b.circle;

/** Ближайший прежний шаг, который покажет не то же, что `now`, и не исчезнувшего человека `gone`. */
function earlier(step, now, gone) {
  while (step && (step.center === gone || step.selected === gone || same(step, now))) step = step.prev;
  return step;
}

export function peopleView(root) {
  const title = h("h1", {}, "Люди"), status = h("small", { class: "muted", role: "status" }, "Загрузка…");
  const back = button("Назад", () => goBack(), "plain vera-map-back", "next");
  const home = button("Мои люди", () => go(OWNER), "plain", "team");
  const circles = h("div", { class: "vera-map-circles", role: "group", "aria-label": "Круги общения" });
  const periods = box("vera-map-periods");
  const panel = h("aside", { class: "vera-map-panel", "aria-label": "Карточка человека" });
  const note = box("vera-map-note");
  const map = createMap({ pick: id => pick(id), center: id => go({ center: id, selected: null, circle: null }), back: () => goBack() });
  const search = peopleSearch(person => pick(person.id));
  /* Шаг помнит предыдущий (`prev`). `state` — куда идём, `shown` — что на экране: пока карта в пути, они
     расходятся. `loaded` — чей центр лежит в `data`; undefined — ещё ничей. */
  let state = { ...OWNER, prev: null }, shown, data, loaded;
  let period = "0", asked = 0, drawn, coming;

  const person = id => data?.people.find(p => p.id === id);

  /** Новый шаг от того, что человек видит, а не от карты, которая ещё грузится. */
  function go(next) {
    if (next.center === data?.owner_id) next = { ...next, center: null };
    const seen = shown ?? state;
    if (same(next, seen)) { if (state !== seen) apply(seen); return; }
    apply({ ...next, prev: seen });
  }

  /** @returns {boolean} было ли куда возвращаться */
  function goBack() {
    if (!state.prev) return false;
    apply(state.prev);
    return true;
  }

  /** Сосед есть на карте — показываем его здесь; нет — карта строится вокруг него. */
  function pick(id) {
    if (!Number.isSafeInteger(id) || id < 1) return;
    const seen = shown ?? state;
    if (id === data?.center?.id) go({ ...seen, selected: null });
    else if (person(id)) {
      const circle = seen.circle === null || person(id).circle === seen.circle ? seen.circle : null;
      go({ ...seen, circle, selected: id });
    } else go({ center: id, selected: null, circle: null });
  }

  function paintSteps() {
    back.hidden = !state.prev;
    home.hidden = state.center === null;
  }

  /** Карта того же центра уже в пути — ждём её, а не просим вторую; `again` просит заново. */
  function fetchMap(center, again) {
    if (!again && coming?.center === center) return coming.answer;
    const answer = api("vera/people/map" + (center ? "?center=" + center : ""));
    const clear = () => { if (coming?.answer === answer) coming = undefined; };
    coming = { center, answer };
    answer.then(clear, clear);
    return answer;
  }

  async function apply(next, { reload = false } = {}) {
    const mine = ++asked;
    state = next;
    paintSteps();
    if (reload) loaded = undefined; // после правки прежние данные устарели, даже если этот запрос обгонит другой шаг
    if (loaded !== next.center) {
      status.textContent = "Загрузка…";
      try {
        const fresh = await fetchMap(next.center, reload);
        if (mine !== asked || !root.isConnected) return;
        data = fresh;
        loaded = next.center;
      } catch (error) {
        if (mine !== asked || !root.isConnected) return;
        if (error.status === 404 && next.center !== null) {
          const past = instead(next);
          if (past) return apply(past);
        }
        // На экране прежняя карта: шаг не состоялся, повторное нажатие попробует снова.
        state = shown ?? state;
        paintSteps();
        status.textContent = error.message;
        return;
      }
    }
    const lost = person(next.selected) ? null : next.selected;
    if (lost) next = { ...next, selected: null };
    if (next.circle !== null && !data.circles[next.circle]) next = { ...next, circle: null };
    if (lost) {
      next.prev = earlier(next.prev, next, lost);
      if (next.prev && same(next, shown)) return apply(next.prev);
    }
    state = shown = next;
    paintMap(next);
    paintPanel(next);
  }

  /** Карточку в центре шага объединили с другой: куда идти вместо него. Новый шаг вперёд просто не состоится. */
  function instead({ center, prev }) {
    if (!shown || center === shown.center) return { ...OWNER, prev: earlier(prev, OWNER, center) };
    if (prev === shown) return null;
    return earlier(prev, shown, center) ?? { ...OWNER, prev: null };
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
      const chip = button("", () => go({ ...next, circle: next.circle === i ? null : i, selected: null }), "plain vera-map-chip");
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
  function overview({ circle }) {
    const shown = data.people.filter(p => circle === null || p.circle === circle).slice(0, NEAREST_SHOWN);
    const parts = [...RING_NAMES, KIN_NAME].flatMap((name, ring) => {
      const near = shown.filter(p => (p.lifted ? RING_NAMES.length : p.ring) === ring);
      return near.length ? [h("h3", {}, name), h("ul", { class: "rows" }, ...near.map(personButton))] : [];
    });
    return box("vera-person", h("h2", {}, circle === null ? "Ближе всех по общению" : data.circles[circle].name), ...parts);
  }

  function paintPanel(next) {
    const { selected, center } = next;
    const id = selected ?? center;
    if (id === null) { panel.replaceChildren(overview(next)); return; }
    const card = box("vera-person"), known = person(id);
    panel.replaceChildren(card);
    panel.scrollTop = 0;
    showPerson(card, id, {
      known: known && { ...known, circleName: data.circles[known.circle].name },
      around: center === id ? null : () => go({ center: id, selected: null, circle: null }),
      focus: pick,
      connected: connections => {
        if (shown.selected !== id) return;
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
  note.append(periods, h("span", {}, "Кольца — частота общения; бледные точки — давно не общались. Это расчёт, а не оценка отношений. Семья, друзья и коллеги — только подтверждённые вами связи. Проект или чат — общий контекст, не личная роль."));
  root.replaceChildren(h("div", { class: "page vera-map-page" },
    box("vera-map-header", back, box("vera-map-title", title, status), home, search),
    circles,
    box("vera-map-deck", box("vera-map-main", stage, blank), panel)));
  paintPeriods();
  apply(state);
  return {
    refresh: ({ keepInput = true } = {}) => { if (!keepInput) return apply(state, { reload: true }); },
    aim: params => { if (params?.focus) aim(Number(params.focus)); },
    dispose: map.dispose,
  };

  /** Переход из другого раздела может прийти раньше первой загрузки карты. */
  async function aim(id) {
    if (!data) await apply(state);
    pick(id);
  }
}
