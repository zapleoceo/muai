/** Комментарий владельца к задаче. Законченную задачу он может вернуть на доработку, новая не заводится. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { noted } from "../outcome.js";
import { typed } from "../view.js";
import { reread, sentAndReread } from "./task-reread.js";
import { finished } from "./task-state.js";

export function noteForm({room, task_id, state}, reload) {
  const closed = finished({state});
  const field = h("textarea", {required: true, rows: 5, "aria-label": "Комментарий"});
  const submit = h("button", {type: "submit", class: "primary"}, closed ? "Вернуть на доработку" : "Отправить");
  const only = closed ? h("button", {type: "submit", class: "plain"}, "Только комментарий") : null;
  const error = h("span", {class: "error", role: "alert"});
  const saved = h("span", {class: "muted", role: "status"});
  const form = h("form", {class: "form"}, field, h("div", {class: "toolbar"}, submit, only), error, saved);
  const lock = (on) => { for (const button of [submit, only]) if (button) button.disabled = on; };
  let key, previous;
  form.oninput = () => { saved.textContent = ""; };
  form.onsubmit = async (event) => {
    event.preventDefault();
    if (submit.disabled) return;
    const rework = closed && event.submitter !== only;
    const snapshot = typed(form.parentElement);
    const raw = field.value;
    const text = raw.trim();
    if (!text) {
      error.textContent = "Напишите комментарий";
      field.focus();
      return;
    }
    if (previous !== rework + text) {
      key = crypto.randomUUID().replaceAll("-", "");
      previous = rework + text;
    }
    error.textContent = saved.textContent = "";
    lock(true);
    try {
      await api.addNote(room, task_id, text, key, rework);
    } catch (failure) {
      error.textContent = failure.message;
      field.disabled = false;
      lock(false);
      if (failure.unknown) {
        const sent = key;
        await reread(form.parentElement, (fresh) => noted(fresh, sent), reload, snapshot);
      }
      return;
    }
    // Новый комментарий — новый ключ, даже с тем же текстом.
    key = previous = undefined;
    field.disabled = false;
    lock(false);
    saved.textContent = rework ? "Задача возвращена на доработку" : "Комментарий отправлен";
    await sentAndReread(form, raw, reload);
  };
  return h("details", {"data-key": "owner-note", "data-local": JSON.stringify([room, task_id, closed])},
    h("summary", {}, closed ? "Вернуть на доработку" : "Написать"),
    h("p", {class: "muted"}, closed ? "Напишите, что исправить. Эта же задача вернётся в работу." : "Исполнитель увидит комментарий в задании."), form);
}
