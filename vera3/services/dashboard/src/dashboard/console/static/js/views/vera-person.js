/** Карточка человека: сведения, связи с правкой, события. Правки подтверждает владелец и может вернуть. */
import { api, box, button, form, h, label, modal, select, span, stamp, sub } from "../../studio/ui.js";
import { eventWindow } from "./vera-event.js";
import { finished, mergeDialog } from "./vera-merge.js";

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
  const weight = Math.round(Math.max(0.04, Math.min(1, conn.weight)) * 100);
  return h("li", {}, box("row between wrap",
    button(conn.other_name, () => focus(conn.other_id), "text"),
    sub(`вес ${weight}%${conn.interaction?.active_days ? ` · ${conn.interaction.active_days} дн. общения` : ""}`)),
  box("toolbar", ...[conn.main, ...conn.also].map((r, i) => span(roleName(r), i === 0 ? "tag" : "faint"))),
  [conn.main, ...conn.also].some(editable) && button("Изменить связь", () => manageDialog(card, conn, done), "plain"),
  ...(conn.possible_same ?? []).map((p) => sub(`возможно, тот же человек: ${p.name}`)));
}

/** @param {HTMLElement} panel @param {number} id */
export async function showPerson(panel, id, { focus, done }) {
  panel.replaceChildren(h("p", { class: "muted" }, "Загрузка…"));
  let card;
  try { card = await api(`vera/people/${id}?all=true`); } catch (error) {
    panel.replaceChildren(h("p", { class: "error", role: "alert" }, error.message));
    return;
  }
  const events = box("stack");
  const more = button("Последние события", async () => {
    more.disabled = true;
    try {
      const data = await api(`vera/people/${id}/events`);
      events.replaceChildren(...data.events.map((e) => button(`${stamp(e.occurred_at)} · ${e.source} · ${e.subject || e.snippet}`, () => eventWindow(e.id), "text")),
        ...(data.events.length === 0 ? [sub("Событий нет")] : []), ...(data.partial ? [sub("Список неполный: поиск не уложился во время")] : []));
    } catch (error) { events.replaceChildren(h("p", { class: "error" }, error.message)); } finally { more.disabled = false; }
  }, "plain");
  const facts = [["Тип", card.type], ["Ник", card.username && "@" + card.username], ["Почта", card.email], ...card.profile.map((p) => ["", p])]
    .filter(([, value]) => value);
  panel.replaceChildren(
    box("row", h("img", { src: `api/vera/people/${id}/avatar`, alt: "", width: 48, height: 48, loading: "lazy" }), h("h2", {}, card.name)),
    h("dl", { class: "facts" }, ...facts.flatMap(([k, v]) => [h("dt", {}, k), h("dd", {}, String(v))])),
    card.aliases.length > 0 && sub("Идентификаторы: " + card.aliases.map((a) => `${a.source}: ${a.identifier}`).join("; ")),
    box("toolbar", button("Это тот же человек…", () => mergeDialog(card, done), "plain"),
      button("Указать связь…", () => roleDialog(card, done).catch((error) => modal("Ошибка", h("p", { class: "error" }, error.message))), "plain")),
    h("h3", {}, `Связи: ${card.connections_total}`),
    h("ul", { class: "rows" }, ...card.connections.map((c) => connection(card, c, focus, done))),
    card.connections.length === 0 && sub("Связей нет"), more, events);
}
