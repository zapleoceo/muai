/** Журнал вызовов хаба: читается, только когда владелец его раскрыл. */
import { api, box, errorPanel, h, input, stamp, sub } from "../kit.js";
import { callStatus, lastCallNote } from "./hub-status.js";

function row(call) {
  return box("record vera-call", box("copy", h("b", {}, [call.agent, call.tool || call.method].join(" → ")),
    sub([stamp(call.created_at), call.project, call.upstream].filter(Boolean).join(" · "))), callStatus(call.status),
    sub((call.duration_ms ?? "—") + " мс"));
}

export function hubLog() {
  const body = box("stack");
  const search = input("Агент, метод, инструмент", {type:"search", "aria-label":"Поиск по вызовам"});
  const list = box("stack");
  let events = [];
  function paint() {
    const text = search.value.trim().toLowerCase();
    const found = events.filter(call => JSON.stringify(call).toLowerCase().includes(text));
    list.replaceChildren(...(found.length ? found.map(row) : [sub(text ? "Совпадений нет" : "Записей нет")]));
  }
  search.oninput = paint;
  async function load() {
    if (!body.childElementCount) body.replaceChildren(sub("Загрузка…"));
    try {
      const data = await api("studio/hub");
      events = data.events;
      body.replaceChildren(box("note", lastCallNote(events, data.members, stamp)),
        sub("Последние 150 вызовов без аргументов и ответов"), search, list);
      paint();
    } catch (error) { body.replaceChildren(errorPanel(error, load)); }
  }
  const title = h("summary", {}, "Журнал вызовов");
  const node = h("details", {class:"vera-page tile", "data-section":"hublog", ontoggle:() => { if (node.open) void load(); }},
    title, body);
  return {node, refresh:() => node.open ? load() : undefined, reveal() {
    node.open = true;
    title.focus({preventScroll:true});
    node.scrollIntoView({block:"start"});
  }};
}
