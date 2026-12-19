/** Окно события: заголовки, текст и дословная стенограмма. Секреты скрывает сервер. */
import { api, box, button, h, modal, stamp, sub } from "../../studio/ui.js";

const HEADER_NAMES = { From: "От", Author: "Автор", To: "Кому", Cc: "Копия", Subject: "Тема", Chat: "Чат",
  Where: "Где", Direction: "Направление" };

function clock(seconds) {
  const s = Math.floor(seconds);
  return String(Math.floor(s / 60)).padStart(2, "0") + ":" + String(s % 60).padStart(2, "0");
}

export function eventBody(event, openPerson) {
  const facts = [["Источник", event.source_title], ["Когда", stamp(event.occurred_at)],
    ["Состояние", event.status_label], ["Проект", event.project], ["Ящик или аккаунт", event.account],
    ...Object.entries(event.headers).map(([key, value]) => [HEADER_NAMES[key] ?? key, value])]
    .filter(([, value]) => value);
  const people = event.people.length > 0 && box("toolbar", sub("В графе:"), ...event.people.map((p) =>
    button(p.name, () => openPerson(p.entity_id), "plain")));
  const transcript = event.transcript.length > 0 && h("details", {},
    h("summary", {}, `Стенограмма (${event.transcript.length} реплик)`),
    h("table", { class: "counts" }, h("tbody", {}, ...event.transcript.map((u) => h("tr", {},
      h("td", {}, clock(u.at)), h("td", {}, u.who), h("td", {}, u.text))))));
  return [h("dl", { class: "facts" }, ...facts.flatMap(([key, value]) => [h("dt", {}, key), h("dd", {}, String(value))])),
    people, h("div", { class: "story-text" }, event.body || "Текста нет"), transcript];
}

/** @param {number|string} id @param {(entityId: number) => void} [openPerson] */
export async function eventWindow(id, openPerson = () => {}) {
  const root = modal(`Событие ${id}`, h("p", { class: "muted" }, "Загрузка…"));
  try {
    const event = await api(`vera/events/${encodeURIComponent(id)}`);
    root.replaceChildren(...eventBody(event, openPerson).filter(Boolean));
  } catch (error) {
    root.replaceChildren(h("p", { class: "error", role: "alert" }, error.message));
  }
}
