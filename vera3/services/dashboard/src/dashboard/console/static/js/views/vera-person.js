/** Карточка человека: сведения, связи с правкой, события. Правки подтверждает владелец и может вернуть. */
import { api, box, button, fill, form, h, label, modal, select, span, stamp, sub, tool } from "../kit.js";
import { eventWindow } from "./vera-event.js";
import { finished, mergeDialog } from "./vera-merge.js";
import { agoText, dateText, daysText, RING_NAMES, typeNames } from "./vera-map-text.js";

const roleName = (r) => `${r.label || r.predicate}${r.source === "history" ? " (из переписки)"
  : r.inferred ? (r.support ? " (+ общение)" : " (выведено)") : ""}`;
const editable = (r) => (r.rel_ids && r.rel_ids.length > 0) || r.inferred || r.source === "history";

function manageDialog(card, conn, done) {
  const pair = { entity_a: card.id, entity_b: conn.other_id };
  const roles = [conn.main, ...conn.also].filter(editable);
  modal(`Связь с ${conn.other_name}`, ...roles.map((r) => box("stack",
    h("b", {}, roleName(r)),
    box("toolbar",
      r.rel_ids?.length > 0 && button("Разорвать роль", async () => {
        const result = await api("vera/people/connection/break", { ...pair, predicate: r.predicate, rel_ids: r.rel_ids });
        finished("Роль разорвана", result.audit_ids, done);
      }, "plain"),
      (r.inferred || r.source === "history") && button("Отметить неверной", async () => {
        const body = r.source === "history" ? { ...pair, predicate: r.predicate } : pair;
        const result = await api("vera/people/connection/reject", body);
        finished("Связь отмечена неверной", result.audit_ids, done);
      }, "plain")))));
}

async function roleDialog(card, done) {
  const { roles } = await api("vera/people/roles");
  const anchors = [];
  if (card.owner_id && card.owner_id !== card.id) anchors.push([String(card.owner_id), `${card.owner_name || "Я"} (я)`]);
  for (const c of card.connections) if (c.other_id !== card.owner_id) anchors.push([String(c.other_id), c.other_name]);
  if (anchors.length === 0) { modal("Указать связь", h("p", {}, "Не с кем связывать: у карточки нет связей и не найден владелец.")); return; }
  const anchor = select(anchors, anchors[0][0]);
  const role = select(roles.map((r) => [r.key, r.text]), roles[0]?.key);
  modal(`Указать связь: ${card.name}`, form("Сохранить", async () => {
    const result = await api("vera/people/connection/set", { entity_a: card.id, entity_b: Number(anchor.value), role: role.value });
    finished("Связь указана", result.audit_ids, done);
  }, label("С кем", anchor), label("Кто для него", role)));
}

function connection(card, conn, focus, done) {
  const weight = Number.isFinite(conn.weight) ? Math.round(Math.max(0, Math.min(1, conn.weight)) * 100) : null;
  const activity = conn.interaction?.active_days;
  return h("li", {}, box("row between wrap",
    button(conn.other_name, () => focus(conn.other_id), "text"),
    weight !== null && box("row", h("progress", { max: 100, value: weight, "aria-label": "Вес связи" }), sub(weight + "%")),
    [conn.main, ...conn.also].some(editable) && tool(`Изменить связь: ${conn.other_name}`, "edit", () => manageDialog(card, conn, done))),
  box("toolbar", ...[conn.main, ...conn.also].map((r, i) => span(roleName(r), i === 0 ? "tag" : "faint"))),
  activity > 0 && sub(`${daysText(activity)}, последний раз ${agoText(conn.interaction.last_at)}`),
  ...(conn.possible_same ?? []).map((p) => sub(`возможно, тот же человек: ${p.name}`)));
}

/** Когда общались: сводка из карты, без чтения событий. */
function contact(known) {
  return box("vera-person-contact",
    box("toolbar", span(known.circleName, "tag"), span(RING_NAMES[known.ring], "tag"), known.role && span(known.role, "tag")),
    known.last_at ? h("p", {}, h("b", {}, "Последний раз " + agoText(known.last_at)), sub(
      `${daysText(known.days)}, с ${dateText(known.first_at || known.last_at)} по ${dateText(known.last_at)}`))
      : sub("Прямой переписки нет, связь известна из упоминаний."));
}

/** @param {HTMLElement} panel @param {number} id
    @param {{focus(id:number):void, done():void, known?:object, around?:(() => void)|null,
             connected?(list:object[]):void}} options `known` — строка карты, `connected` получает связи для линий */
export async function showPerson(panel, id, { focus, done, known, around, connected }) {
  panel.replaceChildren(h("p", { class: "muted" }, "Загрузка…"));
  let card;
  try { card = await api(`vera/people/${id}?all=true`); } catch (error) {
    panel.replaceChildren(h("p", { class: "error", role: "alert" }, error.message));
    return;
  }
  connected?.(card.connections);
  const events = box("stack");
  const more = button("Последние события", async () => {
    more.disabled = true;
    try {
      const data = await api(`vera/people/${id}/events`);
      events.replaceChildren(...data.events.map((e) => button(`${stamp(e.occurred_at)} · ${e.source} · ${e.subject || e.snippet}`, () => eventWindow(e.id), "text")),
        ...(data.events.length === 0 ? [sub("Событий нет")] : []), ...(data.partial ? [sub("Список неполный: поиск не уложился во время")] : []));
    } catch (error) { events.replaceChildren(h("p", { class: "error" }, error.message)); } finally { more.disabled = false; }
  }, "plain");
  const facts = [["Ник", card.username && "@" + card.username], ["Почта", card.email]]
    .filter(([, value]) => value);
  fill(panel,
    box("vera-person-hero", h("img", { src: `api/vera/people/${id}/avatar`, alt: "", width: 52, height: 52 }),
      box("vera-person-name", h("h2", {}, card.name), sub(typeNames[card.type] || card.type))),
    known && contact(known),
    around && button("Показать круги общения", around, "primary", "zones"),
    facts.length > 0 && h("dl", { class: "facts" }, ...facts.flatMap(([k, v]) => [h("dt", {}, k), h("dd", {}, String(v))])),
    ...card.profile.map(p => sub(p)),
    card.aliases.length > 0 && h("details", {}, h("summary", {}, "Идентификаторы"),
      ...card.aliases.map(a => h("div", {}, a.source + " · " + a.identifier))),
    box("toolbar", button("Это тот же человек…", () => mergeDialog(card, done), "plain"),
      button("Указать связь…", () => roleDialog(card, done).catch((error) => modal("Ошибка", h("p", { class: "error" }, error.message))), "plain")),
    h("h3", {}, `Связи: ${card.connections_total}`),
    h("ul", { class: "rows" }, ...card.connections.map((c) => connection(card, c, focus, done))),
    card.connections.length === 0 && sub("Связей нет"), more, events);
}
