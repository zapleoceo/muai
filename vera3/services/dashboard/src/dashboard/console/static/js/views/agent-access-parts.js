/** Кирпичи экрана «Доступ агентов»: строка с переключателями, список выбора, предупреждения. */
import { box, dialogSheet, form, h, span, sub } from "../kit.js";
import { accessOf, stateOf } from "./agent-access-model.js";

/** Кнопка не блокируется на время записи, чтобы не терять фокус клавиатуры: повтор отсеивает экран. */
function toggle({key, name, text, on, busy, act}) {
  return h("button", {type:"button", role:"switch", class:"aa-switch", "data-key":key, "aria-checked":String(on),
    "aria-label":name, "aria-disabled":busy ? "true" : null, onclick:act}, span(text), span("", "aa-track"));
}

/** Одна пара «агент — коннектор». `title` — то, что меняется от строки к строке на этом виде. */
export function accessRow({model, subject, connector, title, detail, busy, set}) {
  const access = accessOf(model, subject, connector);
  const on = access.level !== "none";
  const pair = `${connector.title} · ${subject.label}`;
  const can = access.change;
  return h("li", {class:"aa-row", "data-key":subject.key + "|" + connector.id, "data-allowed":String(on)},
    box("aa-copy", h("b", {}, title), detail, access.how && sub(access.how), access.why && sub(access.why)),
    box("aa-switches",
      can && connector.separate_write && subject.kind === "client" && on && toggle({key:"write", busy,
        name:"Чтение и запись · " + pair, text:access.level === "write" ? "Чтение и запись" : "Только чтение",
        on:access.level === "write", act:() => set(subject, connector, access.level === "write" ? "read" : "write")}),
      can ? toggle({key:"read", busy, name:"Доступ · " + pair, text:on ? "Есть доступ" : "Нет доступа", on,
        act:() => set(subject, connector, on ? "none" : "read")})
        : span(on ? "Есть доступ" : "Нельзя включить", "aa-fixed")));
}

export function stateTag(connector) {
  const [text, tone] = stateOf(connector);
  const tag = span(text, "tag " + tone);
  if (connector.error) tag.title = connector.error;
  return tag;
}

/** Список слева: группы кнопок, выбранная отмечена. */
export function pickList(groups, chosen, pick) {
  return groups.map(({id, title, items}) => h("section", {"data-key":id}, h("h2", {}, title), h("ul", {class:"bare"},
    ...items.map(({key, label, note}) => h("li", {"data-key":key}, h("button", {type:"button", class:"aa-pick",
      "aria-current":key === chosen ? "true" : null, onclick:() => pick(key)}, h("b", {}, label), sub(note)))))));
}

/** У агента с общим правом отзыв одного коннектора меняет и будущее: об этом говорим до записи. */
export function warnBroad(subject, connector, via, apply) {
  const scope = via === "all" ? "ко всем коннекторам" : via === "role" ? "по роли «Разработчик»" : `ко всему проекту ${connector.project}`;
  dialogSheet(`Забрать доступ к «${connector.title}»?`, form("Забрать доступ", async close => { close(); await apply(); },
    h("p", {}, `Сейчас у «${subject.label}» общий доступ ${scope}, и новые коннекторы он получает сам.`),
    h("p", {}, "После этого останется список нынешних коннекторов без этого. Новые коннекторы придётся включать вручную. Вернуть общий доступ отсюда нельзя."),
    h("p", {}, "Сообщения Telegram, которые агент подготовил, но ещё не отправил, ему придётся готовить заново.")));
}

export function confirmAll(subject, rows, apply) {
  dialogSheet("Включить все нынешние коннекторы?", form("Включить", async close => { close(); await apply(); },
    h("p", {}, `«${subject.label}» получит доступ к этим коннекторам:`),
    h("ul", {}, ...rows.map(row => h("li", {}, row.title))),
    h("p", {}, "Запись там, где она выдаётся отдельно, не включается. Коннекторы, которые появятся позже, нужно будет включить вручную.")));
}
