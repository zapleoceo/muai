/** Общий жизненный цикл экрана: загрузка, ошибка, перерисовка без потери набранного. */
import { h } from "./dom.js";
import { patchChildren } from "./patch.js";
import { preserve } from "./preserve.js";
import { scrollEnd } from "./scrolling.js";
import { clearStale, showStale } from "./stale.js";
import { readShown } from "./visible.js";

/** Набранный, но не отправленный текст не должен пропадать при автообновлении. */
function isEditing(root) {
  const fields = [...root.querySelectorAll("input, textarea")];
  return fields.some((f) => f.value !== "" || f === document.activeElement);
}

// Если вопрос закрыли на другом устройстве, не переносим ввод в соседнюю
// форму. Оставляем текст доступным для копирования без повторной отправки.
function keepDrafts(root, page) {
  const questions = new Set([...page.querySelectorAll(".ask")].map((row) => row.dataset.key));
  const draftRows = new Set();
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
      if (draftRows.has(question.dataset.key)) continue;
      draftRows.add(question.dataset.key);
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
      else page.querySelector(".task-menu-body").append(placeholder);
    }
  }
}

// Записи, на которые не пришёл ответ: форма, отправленное в ней и проверка по свежим данным экрана.
const unanswered = new Map();
export const typed = (block) => [...block.querySelectorAll("input, textarea, select")].map((field) => field.value).join("\0");

/** Ответа на запись нет. Как только свежие данные покажут, что она прошла (`done` из outcome.js дал true),
 * форма рисуется заново без отправленного черновика; до того остаётся с текстом. `about` — о чём запись, для `awaited`. */
export function awaitOutcome(block, done, about, sent = typed(block), settle) {
  unanswered.set(block, { sent, done, about, settle });
}

/** Записи этого экрана, исход которых ещё неизвестен. */
export const awaited = (root) => [...unanswered].filter(([block]) => root.contains(block)).map(([, { about }]) => about);

function dropSent(root, data) {
  let dropped = false;
  for (const [block, { sent, done, settle }] of unanswered) {
    if (!block.isConnected) unanswered.delete(block);
    else if (root.contains(block)) {
      const outcome = done(data);
      if (outcome === undefined) continue;
      unanswered.delete(block);
      // Запись не прошла или текст набран уже после отправки: он остаётся.
      if (!outcome) continue;
      if (settle) {
        settle();
        dropped = true;
      } else if (typed(block) === sent) {
        block.remove();
        dropped = true;
      }
    }
  }
  return dropped;
}

/**
 * @param {HTMLElement} root
 * @param {() => Promise<any>} load
 * `reload(true)` перечитывает, сохраняя набранное.
 * @param {(data: any, reload: (keepInput?: boolean) => Promise<void>, mounted: HTMLElement|null) => Node[]} draw
 * @param {{topics?: string[], every?: number, pause?: number, root?: Element}|null} live когда экран перечитывается сам, пока виден
 */
export function liveView(root, load, draw, live = null) {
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
      if (background) await scrollEnd();
      if ((board && !root.isConnected) || current !== sequence || (background && editable && isEditing(root))) return;
      const version = JSON.stringify(data);
      root.querySelector(":scope > .load-error")?.remove();
      clearStale(root);
      readAt = Date.now();
      const dropped = dropSent(root, data);
      if (background && previous === version && !dropped) return;
      const nodes = draw(data, (keep) => refresh({ keepInput: keep === true }), background ? root : null);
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
      // Сессия закончилась: об этом говорит одна плашка поверх экрана, прочитанный экран не меняется.
      // Ещё не прочитанному сохранять нечего: вместо вечной «Загрузка…» он говорит, что делать.
      if (error.session) {
        clearStale(root);
        if (previous === undefined) root.replaceChildren(h("p", { class: "muted", role: "status" },
          "Сессия закончилась, экран не загружен. Войдите и обновите его. ",
          h("button", { type: "button", class: "text", onclick: () => refresh() }, "Обновить")));
      } else if (background) {
        showStale(root, readAt, () => refresh({ keepInput: true }));
      } else {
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
  const ready = refresh();
  if (live) readShown(live.root ?? root, () => refresh({ keepInput: true }), { ...live, fresh: true });
  return { ready, refresh };
}

/** Действие с причиной: подписанное поле, кнопка и ошибка сервера рядом с ними.
 * `lost(форма, текст)` вызывается, когда прошла ли запись, неизвестно.
 * Подпись над полем видна всегда: пустое поле без неё принимали за кнопку. */
export function reasonForm(label, placeholder, submit, { danger = false, caption = null, hint = "", lost } = {}) {
  const input = h("input", { placeholder: hint || placeholder, required: true, "aria-label": placeholder });
  const field = h("label", { class: "field" }, h("span", { class: "faint" }, caption ?? placeholder), input);
  const button = h("button", { type: "submit", class: danger ? "plain danger" : "primary" }, label);
  const error = h("span", { class: "error", role: "alert" });
  const form = h("form", { class: "form" }, field, button, error);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (input.readOnly || button.disabled) return;
    button.disabled = true;
    error.textContent = "";
    const sent = typed(form.closest(".ask") ?? form);
    const raw = input.value;
    const text = raw.trim();
    try {
      await submit(text, raw);
    } catch (failure) {
      // Пока ждали, форму мог закрыть keepDrafts: его «Данные изменились» не затираем.
      if (!failure.unknown || !input.readOnly) error.textContent = failure.message;
      if (failure.unknown) lost?.(form, text, sent, raw);
    } finally {
      button.disabled = input.readOnly;
    }
  });
  return form;
}
