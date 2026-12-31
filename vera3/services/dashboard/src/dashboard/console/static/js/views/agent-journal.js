/** Лента событий по выбранному участнику или всей команде. */
import { h } from "../dom.js";
import { when } from "../format.js";
import { icon } from "../kit.js";
import { identity, registeredId } from "./agents-participants.js";

export function activityFor(events, actors, current) {
  if(!current)return events;
  const same = a => a && (a.reference ? registeredId(a.reference) : identity(a)) === current.id;
  const match = id => current.id === id || actors.get(id)?.parent === current.id;
  return current.stateName ? events.filter(e => same(e.source) || same(e.target))
    : events.filter(e => match(e.from) || match(e.to));
}

export function journal(items, actors, selected, data, open) {
  if (!items.length) {
    return h("p", { class:"am-empty muted" }, data.activity === null ? "Журнал взаимодействий недоступен."
      : data.activity === undefined ? "Загружаем журнал взаимодействий…"
      : selected ? "За последние 6 часов у этого сотрудника нет подтверждённых событий." : "Пока нет подтверждённых событий.");
  }
  return h("ol", { class:"am-history bare", "aria-label":"События взаимодействия" },
    ...items.map(e => {
      const source = actors.get(e.from)?.label || e.sourceLabel;
      const target = actors.get(e.to)?.label || e.targetLabel;
      const content = [h("span", { class:"am-event-main" },
        h("strong", {}, e.label), h("time", { dateTime:e.at }, when(e.at))),
      h("small", { class:"am-direction" }, source, target && h("span", {class:"am-to"}, "→"), target),
      e.title && h("small", { class:"am-event-task" }, e.title)];
      return h("li", { "data-key":e.id }, e.room && e.task_id
        ? h("button", { type:"button", class:"am-event", onclick:() => open("task", { room:e.room, taskId:e.task_id }) },
            ...content, icon("external", 13))
        : h("div", { class:"am-event" }, ...content));
    }));
}
