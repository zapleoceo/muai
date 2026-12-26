/** Карточка задачи: предложение передать задачу другому исполнителю с оценкой работы в часах. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { handedOff } from "../outcome.js";
import { invalidate } from "../store.js";
import { agentName } from "../ui.js";
import { newest, reread } from "./task-reread.js";

const hours = (n) => n.toLocaleString("ru-RU", {useGrouping: false, maximumSignificantDigits: 17});
export const effort = (n) => n == null ? "Не задана" : hours(n) + " ч";

export function handoff(card, reload) {
  const options = card.handoff;
  if (!options) return null;
  const {room, task_id: id} = card.item;
  const target = h("select", {required: true}, h("option", {value: ""}, "Выберите исполнителя"),
    ...options.recipients.map((to) => h("option", {value: to}, agentName(to))));
  const estimate = h("input", {inputMode: "decimal", required: true, placeholder: "Например, 1,5",
    value: card.estimate_hours == null ? "" : hours(card.estimate_hours)});
  const submit = h("button", {type: "submit", class: "primary"}, "Предложить передачу");
  const error = h("span", {class: "error", role: "alert"});
  const form = h("form", {class: "form"},
    h("label", {class: "field"}, h("span", {}, "Кому"), target),
    h("label", {class: "field"}, h("span", {}, "Оценка работы агента, ч"), estimate), submit, error);
  form.oninput = () => { error.textContent = ""; };
  form.onsubmit = async (event) => {
    event.preventDefault();
    if (submit.disabled) return;
    const raw = estimate.value.trim();
    const number = Number(raw.replace(",", "."));
    if (!/^[0-9]+([,.][0-9]+)?$/.test(raw) || !Number.isFinite(number) || number <= 0) {
      error.textContent = "Укажите положительное число часов, например 1,5";
      estimate.focus();
      return;
    }
    error.textContent = "";
    const to = target.value;
    const after = newest.get(room + "\n" + id);
    target.disabled = estimate.disabled = submit.disabled = true;
    try {
      await api.handoff(room, id, to, raw, options.version);
      invalidate();
      form.replaceChildren(h("p", {role: "status"}, "Предложение отправлено. Ждём приёма."));
      await reload(true);
    } catch (failure) {
      error.textContent = failure.message;
      target.disabled = estimate.disabled = submit.disabled = false;
      if (failure.unknown) await reread(form.parentElement, (fresh) => handedOff(fresh, to, after), reload);
    }
  };
  return h("details", {"data-key": "handoff", "data-local": JSON.stringify([options, card.estimate_hours])},
    h("summary", {}, "Передать задачу"),
    h("p", {class: "muted"}, "Укажите, сколько времени потребуется выбранному агенту. Прогноз не меняет срок задачи. До приёма задача остаётся у PM."), form);
}
