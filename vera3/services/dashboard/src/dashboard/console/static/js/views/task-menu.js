/** «•••» в правом верхнем углу карточки: все действия с задачей. */
import { h } from "../dom.js";

export function menu(...parts) {
  return h("details", { class: "task-menu", "data-key": "menu" },
    h("summary", { "aria-label": "Действия с задачей", title: "Действия с задачей" }, "•••"), h("div", { class: "task-menu-body" }, ...parts));
}

/** Нажатие мимо меню и Esc закрывают его, набранный текст остаётся в полях. Возвращает отписку.
 * Esc слушает документ: после перерисовки фокуса в меню уже нет, и клавиша закрыла бы всю карточку. */
export function closeMenuOutside(root) {
  const opened = () => root.querySelector(".task-menu[open]");
  const press = (event) => {
    const open = opened();
    if (open && !open.contains(event.target)) open.open = false;
  };
  const escape = (event) => {
    const open = event.key === "Escape" && opened();
    if (!open) return;
    event.stopPropagation();
    event.preventDefault();
    open.open = false;
    open.querySelector("summary").focus();
  };
  root.addEventListener("pointerdown", press);
  document.addEventListener("keydown", escape, true);
  return () => {
    root.removeEventListener("pointerdown", press);
    document.removeEventListener("keydown", escape, true);
  };
}
