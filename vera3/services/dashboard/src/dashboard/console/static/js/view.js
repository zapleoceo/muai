/** Общий жизненный цикл экрана: загрузка, ошибка, перерисовка без потери набранного. */
import { h } from "./dom.js";

/** Набранный, но не отправленный текст не должен пропадать при автообновлении. */
function isEditing(root) {
  const fields = [...root.querySelectorAll("input, textarea")];
  return fields.some((f) => f.value !== "" || f === document.activeElement);
}

/**
 * @param {HTMLElement} root
 * @param {() => Promise<any>} load
 * @param {(data: any, reload: () => Promise<void>) => Node[]} draw
 */
export function liveView(root, load, draw) {
  let sequence = 0;
  async function refresh({ keepInput = false } = {}) {
    if (keepInput && isEditing(root)) return;
    const current = ++sequence;
    try {
      const data = await load();
      if (current !== sequence || (keepInput && isEditing(root))) return;
      const scroll = root.scrollTop;
      root.replaceChildren(...draw(data, () => refresh()));
      root.scrollTop = scroll;
    } catch (error) {
      if (current !== sequence) return;
      root.querySelector(":scope > .load-error")?.remove();
      root.prepend(h("p", { class: "error load-error", role: "alert" }, error.message));
    }
  }
  root.replaceChildren(h("p", { class: "muted" }, "Загрузка…"));
  refresh();
  return { refresh };
}

/** Действие с причиной: подписанное поле, кнопка и ошибка сервера рядом с ними.
 * Подпись над полем видна всегда: пустое поле без неё принимали за кнопку. */
export function reasonForm(label, placeholder, submit, { danger = false, caption = null, hint = "" } = {}) {
  const input = h("input", { placeholder: hint || placeholder, required: true, maxLength: 2000, "aria-label": placeholder });
  const field = h("label", { class: "field" }, h("span", { class: "faint" }, caption ?? placeholder), input);
  const button = h("button", { type: "submit", class: danger ? "danger" : "primary" }, label);
  const error = h("span", { class: "error", role: "alert" });
  const form = h("form", { class: "form" }, field, button, error);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    button.disabled = true;
    error.textContent = "";
    try {
      await submit(input.value.trim());
    } catch (failure) {
      error.textContent = failure.message;
    } finally {
      button.disabled = false;
    }
  });
  return form;
}
