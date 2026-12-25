/** «История доступа»: кто, кому и что открыл или закрыл. Читается, только когда раскрыта. */
import { api } from "../api.js";
import { box, errorPanel, h, stamp, sub } from "../kit.js";

const READ_MS = 15000, SHOWN = 100;  // столько отдаёт сервер, LOG_ROWS
const EVENTS = {created:"Агент добавлен", enabled:"Агент включён", disabled:"Агент выключен", token:"Выдан новый токен"};
const KINDS = [["Открыт доступ: ", row => row.was === "none" && row.level === "read"],
  ["Открыты чтение и запись: ", row => row.level === "write"], ["Осталось только чтение: ", row => row.was === "write" && row.level === "read"],
  ["Закрыт доступ: ", row => row.level === "none"]];

const author = by => by === "owner" ? "Владелец" : by === "cli" ? "Команда на сервере" : by.replace(/^hub\//, "");

function said({action, changes, future}) {
  const lines = KINDS.map(([text, fits]) => [text, changes.filter(fits).map(row => row.title)])
    .filter(([, titles]) => titles.length).map(([text, titles]) => text + titles.join(", "));
  if (future !== null) lines.push(future ? "Новые коннекторы будут открываться сами" : "Новые коннекторы больше не открываются сами");
  if (EVENTS[action]) lines.unshift(EVENTS[action]);
  return lines.length ? lines : ["Права изменены"];
}

function row(entry) {
  return h("li", {class:"aa-row"}, box("aa-copy", h("b", {}, entry.subject), ...said(entry).map(sub),
    sub(stamp(entry.at) + " · " + author(entry.by))));
}

export function accessLog() {
  const body = box("stack");
  let reads = 0;
  async function load() {
    const current = ++reads;
    if (!body.childElementCount) body.replaceChildren(sub("Загрузка…"));
    try {
      const {entries} = await api.hubAccessLog(AbortSignal.timeout(READ_MS));
      if (current !== reads) return;
      body.replaceChildren(entries.length ? h("ul", {class:"bare"}, ...entries.map(row)) : sub("Изменений пока нет."),
        ...(entries.length >= SHOWN ? [sub("Показаны последние " + SHOWN + " изменений.")] : []));
    } catch (error) {
      if (current === reads) body.replaceChildren(errorPanel(error, load));
    }
  }
  const node = h("details", {class:"tile", ontoggle:() => { if (node.open) void load(); }},
    h("summary", {}, "История доступа"), body);
  return {node, refresh:() => node.open ? load() : undefined};
}
