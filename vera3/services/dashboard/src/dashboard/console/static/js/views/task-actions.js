/** Карточка задачи: действия владельца по статусу в одно нажатие и «Вернуть как было». */
import { api } from "../api.js";
import { h } from "../dom.js";
import { acted } from "../outcome.js";
import { invalidate } from "../store.js";
import { typed } from "../view.js";
import { newest, reread } from "./task-reread.js";

const ACTIONS = {
  continue: "Вернуть в очередь", snooze: "Отложить", pause: "Пауза",
  resume: "Снять паузу", wait_resolve: "Ожидание снято", cancel: "Отменить задачу",
};

// обратное действие, которое уже есть на сервере; у остальных кнопки «Вернуть как было» нет
const UNDO = { pause: "resume", resume: "pause" };
const DONE = {
  continue: "Задача возвращена в очередь", snooze: "Задача отложена", pause: "Задача на паузе",
  resume: "Пауза снята", wait_resolve: "Ожидание снято", cancel: "Задача отменена",
};
// последнее действие владельца по карточке: живое обновление перерисовывает блок, кнопка «Вернуть как было» остаётся
const recent = new Map();
const IDLE = "Менять было нечего: задача уже в этом состоянии.";

/** Действия владельца в одно нажатие; причина по желанию, пустую сервер пишет как «решение владельца в Пульте». */
export function actions(card, reload) {
  if (!card.actions.length) return null;
  const { room, task_id: id } = card.item;
  const key = room + "\n" + id;
  // отметка живёт две минуты: позже открытая карточка не показывает устаревшее «Задача на паузе»
  const last = Date.now() - (recent.get(key)?.at ?? 0) < 120000 ? recent.get(key) : null;
  const undo = last && !last.undone && !last.idle && card.actions.includes(UNDO[last.action]) ? UNDO[last.action] : null;
  const reason = h("input", { maxLength: 2000, placeholder: "Например: дубль, уже не нужно", "aria-label": "Причина (необязательно)" });
  const error = h("span", { class: "error", role: "alert" }, last?.idle ? IDLE : null);
  const buttons = [];
  let requestId; // «Отложить» не идемпотентно: повтор без ответа идёт с прежним ключом
  const button = (props, text) => {
    const { onclick } = props;
    // второй щелчок двойного клика не нажимает кнопку, появившуюся под курсором
    const node = h("button", { type: "button", ...props, onclick: (event) => { if (event.detail < 2) onclick(); } }, text);
    buttons.push(node);
    return node;
  };
  const run = async (action, undone = false) => {
    if (buttons.some((b) => b.disabled)) return;
    error.textContent = "";
    for (const b of buttons) b.disabled = true;
    const snapshot = typed(reason.closest("section"));
    const raw = reason.value;
    const text = raw.trim();
    const after = newest.get(key);
    if (action === "snooze") requestId ??= crypto.randomUUID().replaceAll("-", "");
    let result;
    try {
      result = await api.act(room, id, action, text, action === "snooze" ? requestId : undefined);
    } catch (failure) {
      // сервер отказал: задача прежняя, кнопки снова доступны, текст причины не теряется
      if (!failure.unknown || !reason.readOnly) error.textContent = failure.message || "Не получилось. Попробуйте ещё раз.";
      for (const b of buttons) b.disabled = reason.readOnly;
      if (!failure.unknown) return;
      const sent = requestId;
      await reread(reason.closest("section"), (fresh) => {
        const done = acted(fresh, { action, after, reason: text, requestId: sent });
        if (done) recent.set(key, { action, undone, at: Date.now() });
        return done;
      }, reload, snapshot);
      return;
    }
    requestId = undefined;
    if (result?.changed === false) {
      recent.set(key, { action, idle: true, at: Date.now() }); // перечитанная карточка покажет тот же ответ
      error.textContent = IDLE;
    } else {
      recent.set(key, { action, undone, at: Date.now() });
      if (reason.value === raw) reason.value = "";
    }
    invalidate();
    try {
      await reload(true);
    } finally {
      for (const b of buttons) b.disabled = reason.readOnly;
    }
  };
  // отмена задачи — одно подтверждение без текста; ряд вставляется по нажатию, а не прячется стилем
  const slot = h("div", {});
  const yes = button({ class: "plain danger", "data-confirm": "cancel", onclick: () => run("cancel") }, "Да, отменить задачу");
  const no = button({ class: "plain", onclick: () => slot.replaceChildren() }, "Не отменять");
  const confirm = h("div", { class: "toolbar", role: "group", "aria-label": "Подтверждение отмены" },
    h("span", {}, "Отменить задачу? Вернуть её одной кнопкой не получится."), yes, no);
  const toolbar = h("div", { class: "toolbar" }, ...card.actions.map((action) => button({
    class: action === "cancel" ? "plain danger" : "plain", "data-action": action,
    onclick: () => {
      if (action !== "cancel") return run(action);
      slot.replaceChildren(confirm);
      // фокус на отказе: удержанный или двойной Enter не должен отменить задачу
      no.focus({ preventScroll: true }); // прокрутка подставила бы «Да» под курсор
    },
  }, ACTIONS[action])));
  const notice = last && !last.idle ? h("p", { role: "status", class: "muted done" }, last.undone ? "Действие отменено. " + DONE[last.action] : DONE[last.action],
    undo ? " " : null,
    undo ? button({ class: "plain", "data-undo": undo, onclick: () => run(undo, true) }, "Вернуть как было") : null) : null;
  // форма — ради keepDrafts: набранная причина переживает живое обновление; Enter ничего не отправляет
  return h("section", { "data-key": "actions", "data-actions": JSON.stringify(card.actions), "data-local": JSON.stringify([card.actions, last ?? null]) },
    h("form", { class: "form", onsubmit: (event) => event.preventDefault() },
      toolbar, slot, notice,
      h("label", { class: "field" }, h("span", { class: "faint" }, "Причина (необязательно)"), reason), error));
}
