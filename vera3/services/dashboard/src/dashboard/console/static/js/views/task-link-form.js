/** Связь с другой карточкой: форма в меню и «Убрать» у готовой связи. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { invalidate } from "../store.js";

const KINDS = [["needs", "Блокирует эту карточку"], ["blocks", "Ждёт эту карточку"], ["related", "Связана с этой"],
  ["duplicate", "Эта карточка её дубль"]];

export function linkForm({ room, task_id: id }, reload) {
  const kind = h("select", { "aria-label": "Вид связи" }, ...KINDS.map(([value, name]) => h("option", { value }, name)));
  const number = h("input", { inputMode: "numeric", required: true, placeholder: "Например, 133718", "aria-label": "Номер задачи" });
  const submit = h("button", { type: "submit", class: "primary" }, "Связать");
  const error = h("span", { class: "error", role: "alert" });
  const form = h("form", { class: "form" }, h("label", { class: "field" }, h("span", {}, "Другая задача"), kind),
    h("label", { class: "field" }, h("span", {}, "Её номер"), number), submit, error);
  form.onsubmit = async (event) => {
    event.preventDefault();
    if (submit.disabled) return;
    const value = Number(number.value.replace(/[\s№]/g, ""));
    if (!Number.isInteger(value) || value < 1) {
      error.textContent = "Номер задачи состоит только из цифр";
      number.focus();
      return;
    }
    error.textContent = "";
    submit.disabled = true;
    try {
      await api.linkTask(room, id, { number: value, relation: kind.value });
      number.value = "";
      invalidate();
      await reload(true);
    } catch (failure) {
      error.textContent = failure.status === 404 ? "Задачи с таким номером нет" : failure.message;
    } finally {
      submit.disabled = false;
    }
  };
  return h("details", { "data-key": "link-form", "data-local": JSON.stringify([room, id]) }, h("summary", {}, "Связать с задачей"), form);
}

export function unlink({ room, task_id: id }, { number, relation }, reload) {
  const button = h("button", { type: "button", class: "plain task-unlink", "aria-label": `Убрать связь с задачей №${number}`, onclick: async () => {
    button.disabled = true;
    try {
      await api.linkTask(room, id, { number, relation, remove: true });
      invalidate();
      await reload(true);
    } catch (failure) {
      button.disabled = false;
      button.textContent = failure.message;
    }
  } }, "Убрать");
  return button;
}
