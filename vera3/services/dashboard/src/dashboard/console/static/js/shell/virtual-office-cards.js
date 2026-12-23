/** Раскрытый агент: его карточки и путь выбранной карточки по журналу. Только чтение. */
import { h } from "../dom.js";
import { when } from "../format.js";
import { patchChildren } from "../patch.js";
import { taskData } from "../store.js";
import { agentName } from "../ui.js";
import { cardKey } from "../views/agents-now-model.js";
import { cardPath } from "./virtual-office-path.js";

const SHOWN = 8, REREAD = 15_000;
const SERVICES = {dispatcher:"Диспетчер", "office-dispatcher":"Диспетчер", "office-qa":"ОТК", janitor:"Сторож", watchdog:"Сторож"};
const actorLabel = agent => SERVICES[agent] ?? agentName(agent);

function pathView(path) {
  if (!path.steps.length) return h("p", {class:"vo-note"}, "В журнале карточки нет этапов.");
  const gap = [path.earlier ? "раньше ещё этапов: " + path.earlier : null, path.cut ? "начало журнала не загружено" : null,
    path.missing.length ? "нет записей: " + path.missing.join(", ") : null].filter(Boolean).join(" · ");
  return h("div", {class:"vo-path"},
    h("ol", {"aria-label":"Путь карточки"}, ...path.steps.map(step => h("li", {"data-key":String(step.id), "data-tone":step.tone},
      h("b", {}, step.word), h("small", {}, [when(step.at), step.agent ? actorLabel(step.agent) : null].filter(Boolean).join(" · "))))),
    gap ? h("p", {class:"vo-note"}, "Журнал карточки: " + gap) : null);
}

export function cardsPanel({close, openTask, changed}) {
  const title = h("h4", {tabIndex:-1, id:"vo-dept-title"});
  const body = h("div", {class:"vo-dept-body"});
  const root = h("section", {class:"vo-dept-detail", id:"vo-dept-detail", "data-vo-department-detail":"",
    "aria-labelledby":title.id, hidden:true},
  h("header", {}, title, h("button", {type:"button", class:"vo-control", "data-vo-control":"department-close", onclick:close}, "Закрыть")), body);
  let opened = null, path = null, readAt = 0;

  async function read(card, key) {
    readAt = Date.now();
    let next;
    try {
      next = {view:cardPath(await taskData(card.room, card.id))};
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
    if (opened) read(card, key);
    changed();
  }

  function row(card) {
    const key = cardKey(card.room, card.id), open = opened === key;
    if (open && Date.now() - readAt > REREAD) read(card, key);
    return h("li", {"data-key":key},
      h("button", {type:"button", class:"vo-card", "aria-expanded":String(open), onclick:()=>toggle(card)},
        h("i", {"data-s":card.stage}), h("span", {}, card.title || card.id), h("small", {}, card.word)),
      open ? h("div", {class:"vo-card-path"},
        !path ? h("p", {class:"vo-note"}, "Загружаю путь…")
          : path.error ? h("p", {class:"vo-note"}, "Журнал карточки сейчас недоступен.") : pathView(path.view),
        h("button", {type:"button", class:"vo-open", onclick:()=>openTask(card.room, card.id)}, "Открыть карточку ↗")) : null);
  }

  return {
    root,
    focus() { title.focus({preventScroll:true}); },
    hide() { root.hidden = true; root.dataset.voDepartmentDetail = ""; opened = path = null; title.textContent = ""; body.replaceChildren(); },
    show(id, view) {
      root.hidden = false;
      root.dataset.voDepartmentDetail = id;
      title.textContent = view.title;
      if (opened && !view.cards.some(card => cardKey(card.room, card.id) === opened)) opened = path = null;
      patchChildren(body, [
        view.fact ? h("p", {"data-key":"fact"}, view.fact) : null,
        view.cards.length ? h("ul", {class:"vo-dept-leases", "data-key":"cards", "aria-label":"Карточки"},
          ...view.cards.slice(0, SHOWN).map(row)) : h("p", {"data-key":"none"}, view.empty),
        view.cards.length > SHOWN ? h("p", {class:"vo-note", "data-key":"more"}, "Показаны " + SHOWN + " из " + view.cards.length) : null,
        h("p", {class:"vo-note", "data-key":"source"}, view.source),
        h("button", {type:"button", class:"vo-open", "data-key":"window:" + id, "data-vo-dept-window":id, disabled:!view.window,
          onclick:view.jump}, view.window ? "Открыть окно ↗" : "Отдельного окна для этой области нет"),
      ].filter(Boolean), true);
    },
  };
}
