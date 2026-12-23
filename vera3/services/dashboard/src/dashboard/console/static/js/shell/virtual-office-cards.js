/** Раскрытый агент: его карточки и путь выбранной карточки по журналу. Только чтение. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { when } from "../format.js";
import { patchChildren } from "../patch.js";
import { taskData } from "../store.js";
import { agentName } from "../ui.js";
import { cardKey } from "../views/agents-now-model.js";
import { cardPath } from "./virtual-office-path.js";

const SHOWN = 8, STEP = 20, REREAD = 15_000;
const SERVICES = {dispatcher:"Диспетчер", "office-dispatcher":"Диспетчер", "office-qa":"ОТК", janitor:"Сторож", watchdog:"Сторож"};
const actorLabel = agent => SERVICES[agent] ?? agentName(agent);

/** Сервер отдаёт только канал и время. Текст и отправитель остаются в полной карточке. */
async function incoming({room, id}, area) {
  try {
    const {state, channel, at} = await api.taskOrigin(room, id, area);
    return state === "ready" ? {at, name:channel} : state === "none" ? null : undefined;
  } catch {
    return undefined;
  }
}

function pathView(path) {
  if (!path.steps.length) return h("p", {class:"vo-note"}, "В журнале карточки нет этапов.");
  const gap = [path.earlier ? "раньше ещё этапов: " + path.earlier : null, path.cut ? "начало журнала не загружено" : null,
    path.source, path.missing.length ? "нет записей: " + path.missing.join(", ") : null].filter(Boolean).join(" · ");
  return h("div", {class:"vo-path"},
    h("ol", {"aria-label":"Путь карточки"}, ...path.steps.map(step => h("li", {"data-key":String(step.id), "data-tone":step.tone},
      h("b", {}, step.word), h("small", {}, [when(step.at), step.name ?? (step.agent ? actorLabel(step.agent) : null)].filter(Boolean).join(" · "))))),
    gap ? h("p", {class:"vo-note"}, "Журнал карточки: " + gap) : null);
}

export function cardsPanel({area, close, openTask, changed}) {
  const title = h("h4", {tabIndex:-1, id:"vo-dept-title"});
  const search = h("input", {type:"search", class:"vo-search", placeholder:"Найти карточку", "aria-label":"Найти карточку",
    hidden:true, oninput:()=>{ limit = SHOWN; changed(); }});
  const body = h("div", {class:"vo-dept-body"});
  const root = h("section", {class:"vo-dept-detail", id:"vo-dept-detail", "data-vo-department-detail":"",
    "aria-labelledby":title.id, hidden:true,
    onkeydown:event=>{ if (event.key === "Escape") { event.stopPropagation(); close(); } }},
  h("header", {}, title, h("button", {type:"button", class:"plain vo-control", "data-vo-control":"department-close", onclick:close}, "Закрыть")), search, body);
  let opened = null, path = null, readAt = 0, limit = SHOWN, source;

  async function read(card, key) {
    readAt = Date.now();
    let next;
    try {
      const [data, from] = await Promise.all([taskData(card.room, card.id), source ?? incoming(card, area())]);
      if (opened !== key) return;
      source = from;
      next = {view:cardPath(data, from)};
    } catch {
      next = {error:true};
    }
    if (opened !== key) return;
    path = next;
    changed();
  }

  function toggle(card) {
    const key = cardKey(card.room, card.id);
    opened = opened === key ? null : key;
    path = null;
    source = undefined;
    if (opened) read(card, key);
    changed();
  }

  function row(card) {
    const key = cardKey(card.room, card.id), open = opened === key;
    const face = [h("i", {"data-s":card.stage}), h("span", {}, card.title || card.id), h("small", {}, card.word)];
    if (card.open) return h("li", {"data-key":key}, h("button", {type:"button", class:"vo-card", onclick:card.open}, ...face));
    if (open && Date.now() - readAt > REREAD) read(card, key);
    return h("li", {"data-key":key},
      h("button", {type:"button", class:"vo-card", "aria-expanded":String(open), onclick:()=>toggle(card)}, ...face),
      open ? h("div", {class:"vo-card-path"},
        !path ? h("p", {class:"vo-note"}, "Загружаю путь…")
          : path.error ? h("p", {class:"vo-note"}, "Журнал карточки сейчас недоступен.") : pathView(path.view),
        h("button", {type:"button", class:"vo-open", onclick:()=>openTask(card.room, card.id)}, "Открыть карточку ↗")) : null);
  }

  return {
    root,
    focus() { title.focus({preventScroll:true}); },
    hide() { root.hidden = true; root.dataset.voDepartmentDetail = ""; opened = path = null; limit = SHOWN;
      search.value = title.textContent = ""; body.replaceChildren(); },
    show(id, view) {
      root.hidden = false;
      root.dataset.voDepartmentDetail = id;
      title.textContent = view.title;
      search.hidden = !view.search;
      const words = search.value.trim().toLowerCase();
      const cards = words ? view.cards.filter(card => (card.title + " " + card.id).toLowerCase().includes(words)) : view.cards;
      if (opened && !cards.some(card => cardKey(card.room, card.id) === opened)) opened = path = null;
      const rest = cards.length - limit;
      const more = rest > 0 ? {label:"Показать ещё " + Math.min(rest, STEP) + " из " + rest, run:()=>{ limit += STEP; changed(); }}
        : view.more && {label:view.more.label, run:()=>{ limit += STEP; view.more.run(); }};
      patchChildren(body, [
        view.facts ? h("div", {class:"vo-passport-head", "data-key":"head:" + id}, view.portrait,
          h("div", {}, h("strong", {}, view.word), view.chart)) : null,
        view.facts ? h("dl", {class:"vo-facts", "data-key":"facts"},
          ...view.facts.flatMap(([name, value]) => [h("dt", {}, name), h("dd", {}, value)])) : null,
        view.people?.length ? h("ul", {class:"vo-people", "data-key":"people", "aria-label":"Сессии отдела"}, ...view.people) : null,
        view.fact ? h("p", {"data-key":"fact"}, view.fact) : null,
        cards.length ? h("ul", {class:"vo-dept-leases", "data-key":"cards", "aria-label":"Карточки"},
          ...cards.slice(0, limit).map(row))
          : h("p", {"data-key":"none"}, words ? view.more ? "Среди загруженных не найдено." : "Не найдено." : view.empty),
        more ? h("button", {type:"button", class:"plain vo-control", "data-key":"more", "data-vo-control":"more", onclick:more.run}, more.label) : null,
        h("p", {class:"vo-note", "data-key":"source"}, view.source),
        view.passport ? h("button", {type:"button", class:"vo-open", "data-key":"passport:" + id, "data-vo-control":"passport",
          onclick:view.passport}, "Паспорт и настройки ↗") : null,
        view.jump ? h("button", {type:"button", class:"vo-open", "data-key":"window:" + id, "data-vo-dept-window":id, disabled:!view.window,
          onclick:view.jump}, view.window ? "Открыть окно ↗" : "Отдельного окна для этой области нет") : null,
      ].filter(Boolean), true);
    },
  };
}
