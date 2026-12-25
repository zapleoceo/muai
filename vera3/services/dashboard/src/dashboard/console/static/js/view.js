/** Общий жизненный цикл экрана: загрузка, ошибка, перерисовка без потери набранного. */
import { h } from "./dom.js";
import { patchChildren } from "./patch.js";
import { preserve } from "./preserve.js";
import { clearStale, showStale } from "./stale.js";

/** Набранный, но не отправленный текст не должен пропадать при автообновлении. */
function isEditing(root) {
  const fields = [...root.querySelectorAll("input, textarea")];
  return fields.some((f) => f.value !== "" || f === document.activeElement);
}

// Если вопрос закрыли на другом устройстве, не переносим ввод в соседнюю
// форму. Оставляем текст доступным для копирования без повторной отправки.
function keepDrafts(root, page) {
  const questions = new Set([...page.querySelectorAll(".ask")].map((row) => row.dataset.key));
  for (const field of root.querySelectorAll("form input")) {
    if (!field.value && field !== document.activeElement) continue;
    const question = field.closest(".ask");
    const actions = field.closest("[data-key=actions]");
    if (!question && !actions) continue;
    const fresh = page.querySelector("[data-key=actions]");
    if (question ? questions.has(question.dataset.key) : actions.dataset.actions === fresh?.dataset.actions) {
      if (field.readOnly) {
        field.readOnly = false;
        field.form.querySelector("button").disabled = false;
        field.form.querySelector(".error").textContent = "";
        actions?.querySelectorAll(".toolbar button").forEach((button) => { button.disabled = false; });
      }
      continue;
    }
    if (!field.readOnly) {
      field.readOnly = true;
      field.form.querySelector("button").disabled = true;
      field.form.querySelector(".error").textContent = "Данные изменились. Черновик можно скопировать.";
      actions?.querySelectorAll(".toolbar button").forEach((button) => { button.disabled = true; });
    }
    if (question) {
      let list = page.querySelector(".asks");
      if (!list) {
        list = h("ul", { class: "bare asks" });
        const header = page.querySelector("header");
        // Вопросов больше нет, а черновик остался: ему нужен свой блок.
        if (header) header.after(list);
        else page.append(h("section", { class: "desk-actions", "data-key": "questions" }, list));
      }
      list.append(h("li", { "data-key": question.dataset.key, "data-draft": "" }));
    } else {
      const placeholder = h("section", { "data-key": "actions", "data-draft": "" });
      if (fresh) fresh.replaceWith(placeholder);
      else page.querySelector(".task-summary").after(placeholder);
    }
  }
}

/**
 * @param {HTMLElement} root
 * @param {() => Promise<any>} load
 * @param {(data: any, reload: () => Promise<void>, mounted: HTMLElement|null) => Node[]} draw
 */
export function liveView(root, load, draw) {
  let sequence = 0;
  let previous;
  let readAt;
  const board = root.matches("[data-view=tasks]");
  let opening = false;
  let pending = false;
  async function refresh({ keepInput = false } = {}) {
    // Пока доска пуста, поток событий не должен отменять первую отрисовку.
    // Ручная смена фильтра по-прежнему немедленно заменяет текущую загрузку.
    if (keepInput && opening) {
      pending = true;
      return;
    }
    const background = keepInput && previous !== undefined;
    const editable = root.matches("[data-view=sites]");
    if (background && editable && isEditing(root)) return;
    const current = ++sequence;
    opening = board && previous === undefined;
    pending = false;
    try {
      const data = await load();
      if ((board && !root.isConnected) || current !== sequence || (background && editable && isEditing(root))) return;
      const version = JSON.stringify(data);
      root.querySelector(":scope > .load-error")?.remove();
      clearStale(root);
      readAt = Date.now();
      if (background && previous === version) return;
      const nodes = draw(data, () => refresh(), background ? root : null);
      const apply = () => {
        if (background && !editable) {
          if (nodes[0] !== root.firstElementChild) {
            keepDrafts(root, nodes[0]);
            patchChildren(root, nodes);
          }
        } else {
          root.replaceChildren(...nodes);
        }
      };
      // Фоновое обновление не сбрасывает прокрутку, фокус, набранное и раскрытые блоки.
      if (background) preserve(root, apply);
      else {
        const scroll = root.scrollTop;
        apply();
        root.scrollTop = scroll;
      }
      previous = version;
    } catch (error) {
      if ((board && !root.isConnected) || current !== sequence) return;
      if (background) showStale(root, readAt, () => refresh({ keepInput: true }));
      else {
        root.querySelector(":scope > .load-error")?.remove();
        if (opening) root.replaceChildren();
        root.prepend(h("p", { class: "error load-error", role: "alert" }, error.message));
      }
      return false;
    } finally {
      if (current === sequence && opening) {
        opening = false;
        if (pending && root.isConnected && !root.closest("[hidden]")) {
          void refresh({ keepInput: true });
        }
      }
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
  const button = h("button", { type: "submit", class: danger ? "plain danger" : "primary" }, label);
  const error = h("span", { class: "error", role: "alert" });
  const form = h("form", { class: "form" }, field, button, error);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (input.readOnly || button.disabled) return;
    button.disabled = true;
    error.textContent = "";
    try {
      await submit(input.value.trim());
    } catch (failure) {
      error.textContent = failure.message;
    } finally {
      button.disabled = input.readOnly;
    }
  });
  return form;
}
