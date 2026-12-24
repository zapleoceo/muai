/** Отметка «личное»: одна кнопка для карточки и для входящего. */
import { h } from "../dom.js";

export function personalMark(personal, save) {
  const status = h("span", {class: "muted"}, personal
    ? "Личное: видят только вы, Дуэт и DOT." : "Видят все агенты Офиса.");
  const button = h("button", {type: "button", class: "plain", "data-action": "personal"},
    personal ? "Открыть всем агентам" : "Сделать личным");
  const error = h("span", {class: "error", role: "alert"});
  button.onclick = async () => {
    error.textContent = "";
    button.disabled = true;
    try {
      await save(!personal);
    } catch (failure) {
      error.textContent = failure.message;
      button.disabled = false;
    }
  };
  return h("div", {class: "toolbar", "data-key": "personal-mark", "data-local": String(personal)}, status, button, error);
}
