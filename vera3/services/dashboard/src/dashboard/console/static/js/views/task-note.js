/** Карточка задачи: замечание владельца в историю задачи; статус и сроки не меняются. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { noted } from "../outcome.js";
import { typed } from "../view.js";
import { reread, sentAndReread } from "./task-reread.js";

export function noteForm({room, task_id}, reload) {
  const field = h("textarea", {required: true, rows: 5, maxLength: 16000, "aria-label": "Замечание"});
  const submit = h("button", {type: "submit", class: "primary"}, "Сохранить замечание");
  const error = h("span", {class: "error", role: "alert"});
  const saved = h("span", {class: "muted", role: "status"});
  const form = h("form", {class: "form"}, field, submit, error, saved);
  let key, previous;
  form.oninput = () => { saved.textContent = ""; };
  form.onsubmit = async (event) => {
    event.preventDefault();
    if (submit.disabled) return;
    const snapshot = typed(form.parentElement);
    const raw = field.value;
    const text = raw.trim();
    if (!text) {
      error.textContent = "Введите замечание";
      field.focus();
      return;
    }
    if (previous !== text) {
      key = crypto.randomUUID().replaceAll("-", "");
      previous = text;
    }
    error.textContent = saved.textContent = "";
    submit.disabled = true;
    try {
      await api.addNote(room, task_id, text, key);
    } catch (failure) {
      error.textContent = failure.message;
      field.disabled = submit.disabled = false;
      if (failure.unknown) {
        const sent = key;
        await reread(form.parentElement, (fresh) => noted(fresh, sent), reload, snapshot);
      }
      return;
    }
    // Новое замечание — новый ключ, даже с тем же текстом.
    key = previous = undefined;
    field.disabled = submit.disabled = false;
    saved.textContent = "Замечание сохранено";
    await sentAndReread(form, raw, reload);
  };
  return h("details", {"data-key": "owner-note", "data-local": JSON.stringify([room, task_id])},
    h("summary", {}, "Добавить замечание"),
    h("p", {class: "muted"}, "Текст увидят в истории этой задачи. Статус и сроки останутся прежними."), form);
}
