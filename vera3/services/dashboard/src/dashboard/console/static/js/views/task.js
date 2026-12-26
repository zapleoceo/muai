/** Карточка задачи: суть сверху, решения владельца, вопросы, ход работы; служебное — в раскрытии. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { duration, when } from "../format.js";
import { acted, answered, handedOff, noted, questionClosed } from "../outcome.js";
import { invalidate, taskData } from "../store.js";
import { actorName, agentName, plain } from "../ui.js";
import { awaitOutcome, liveView, reasonForm, typed } from "../view.js";
import { personalMark } from "./personal-mark.js";
import { taskAccounting } from "./task-accounting.js";
import { estimateHistory } from "./task-estimate.js";
import { taskSource } from "./task-source.js";
import { watchRevisions } from "./revision.js";
import { serviceFacts, stateLine, taskSummary } from "./task-summary.js";

const ACTIONS = {
  continue: "Вернуть в очередь", snooze: "Отложить", pause: "Пауза",
  resume: "Снять паузу", wait_resolve: "Ожидание снято", cancel: "Отменить задачу",
};
// answered уже ждёт исполнителя: форма ответа — только у open
const ANSWERABLE = ["open"];
// в ходе работы показываем то, что двигает задачу; продления аренды и служебные отметки — нет
const STORY = new Set(["created", "claimed", "progress", "question", "question_closed", "answered", "blocked", "unblocked",
  "handoff_offer", "handoff_accept", "paused", "resumed", "done", "cancelled", "released", "waiting"]);
const KIND = {
  created: "поставлена", claimed: "взята в работу", progress: "прогресс", question: "вопрос",
  question_closed: "вопрос снят", answered: "ответ", blocked: "заблокирована", unblocked: "разблокирована", handoff_offer: "предложена передача",
  handoff_accept: "передана", paused: "пауза", resumed: "продолжена", done: "готово", cancelled: "отменена",
  released: "отпущена", waiting: "ждёт",
};

/** Прошла ли запись, неизвестно: карточка перечитывается, `done` узнаёт исход по ней. */
function reread(block, done, reload, sent, settle) {
  awaitOutcome(block, done, undefined, sent, settle);
  invalidate();
  return reload(true);
}

// последнее событие показанной карточки: запись владельца ищем после него
const newest = new Map();

const hours = (n) => n.toLocaleString("ru-RU", {useGrouping: false, maximumSignificantDigits: 17});
const effort = (n) => n == null ? "Не задана" : hours(n) + " ч";

function handoff(card, reload) {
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

// обратное действие, которое уже есть на сервере; у остальных кнопки «Вернуть как было» нет
const UNDO = { pause: "resume", resume: "pause" };
const DONE = {
  continue: "Задача возвращена в очередь", snooze: "Задача отложена", pause: "Задача на паузе",
  resume: "Пауза снята", wait_resolve: "Ожидание снято", cancel: "Задача отменена",
};
// последнее действие владельца по карточке: живое обновление перерисовывает блок, кнопка «Вернуть как было» остаётся
const recent = new Map();

/** Действия владельца в одно нажатие; причина по желанию, пустую сервер пишет как «решение владельца в Пульте». */
function actions(card, reload) {
  if (!card.actions.length) return null;
  const { room, task_id: id } = card.item;
  const key = room + "\n" + id;
  // отметка живёт две минуты: позже открытая карточка не показывает устаревшее «Задача на паузе»
  const last = Date.now() - (recent.get(key)?.at ?? 0) < 120000 ? recent.get(key) : null;
  const undo = last && !last.undone && card.actions.includes(UNDO[last.action]) ? UNDO[last.action] : null;
  const reason = h("input", { maxLength: 2000, placeholder: "Например: дубль, уже не нужно", "aria-label": "Причина (необязательно)" });
  const error = h("span", { class: "error", role: "alert" });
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
      recent.delete(key);
      error.textContent = "Менять было нечего: задача уже в этом состоянии.";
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
  const notice = last ? h("p", { role: "status", class: "muted done" }, last.undone ? "Действие отменено. " + DONE[last.action] : DONE[last.action],
    undo ? " " : null,
    undo ? button({ class: "plain", "data-undo": undo, onclick: () => run(undo, true) }, "Вернуть как было") : null) : null;
  // форма — ради keepDrafts: набранная причина переживает живое обновление; Enter ничего не отправляет
  return h("section", { "data-key": "actions", "data-actions": JSON.stringify(card.actions), "data-local": JSON.stringify([card.actions, last ?? null]) },
    h("form", { class: "form", onsubmit: (event) => event.preventDefault() },
      toolbar, slot, notice,
      h("label", { class: "field" }, h("span", { class: "faint" }, "Причина (необязательно)"), reason), error));
}

/** Запись прошла: отправленное поле пустеет, карточка перечитывается через keepDrafts в view.js.
 * Недописанное в других полях, фокус и прокрутка остаются. */
function sentAndReread(form, raw, reload) {
  const field = form.querySelector("input, textarea");
  if (field.value === raw) {
    field.value = "";
    if (field === document.activeElement) field.blur();
  }
  invalidate();
  return reload(true);
}

/** Только открытый вопрос: закрытые с ответами уже есть в ходе работы. */
function question(card, entry, reload) {
  const { room, task_id: id } = card.item;
  const lost = (outcome) => (form, text, snapshot, raw) => {
    const lostAt = Date.now();
    const field = form.querySelector("input");
    void reread(form.closest(".ask"), (fresh) => outcome(fresh, entry.qid, text, lostAt), reload, snapshot, () => {
      if (field.value === raw) {
        field.value = "";
        if (field === document.activeElement) field.blur();
      }
    });
  };
  const form = reasonForm("Ответить", "Ответ", async (text, raw) => {
    await api.answer(room, id, entry.qid, text);
    await sentAndReread(form, raw, reload);
  }, { caption: `${agentName(entry.asked_by)} спрашивает, ${when(entry.asked_at)}`, hint: "Твой ответ", lost: lost(answered) });
  const version = card.question_close_version;
  const closeForm = Number.isInteger(version) ? reasonForm("Снять вопрос", "Причина", async (reason, raw) => {
    await api.closeQuestion(room, id, entry.qid, reason, version);
    await sentAndReread(closeForm, raw, reload);
  }, {caption: "Задача останется открытой", hint: "Почему ответ уже не нужен?", lost: lost(questionClosed)}) : null;
  const close = closeForm ? h("details", {}, h("summary", {}, "Вопрос больше не актуален"), closeForm) : null;
  return h("li", { class: "ask", "data-key": entry.qid + ":" + version },
    h("p", { class: "question" }, entry.question), form, close);
}

/** На вопрос ответил агент. Пока задача не закрыта, владелец может ответить иначе. */
function otherwise(card, entry, reload) {
  const { room, task_id: id } = card.item;
  return h("li", { "data-key": "otherwise-" + entry.qid }, h("details", {},
    h("summary", {}, "Ответить иначе"),
    h("p", { class: "question" }, entry.question),
    reasonForm("Заменить ответ", "Ответ", async (text) => {
      await api.answer(room, id, entry.qid, text);
      invalidate();
      document.activeElement?.blur();
      await reload();
    }, { caption: `${agentName(entry.answered_instead)} — ${entry.answers.at(-1).text}`, hint: "Твой ответ" })));
}

function handoffDetail({kind, data}) {
  if (kind === "handoff_offer" && data?.action === "offer") {
    return h("div", {}, "Получатель — ", agentName(data.to), ". Оценка работы агента — ", effort(data.estimate_hours));
  }
  if (kind === "handoff_accept" && data?.estimate_hours != null) {
    const before = data.previous_estimate_hours;
    return h("div", {}, "Оценка работы агента — ", before == null ? "" : effort(before) + " → ", effort(data.estimate_hours));
  }
  return null;
}

function eventLabel(event) {
  if (event.kind === "handoff_offer") {
    if (event.data?.action === "decline") return "передача отклонена";
    if (event.data?.action === "cancel") return "предложение отозвано";
  }
  if (event.kind === "claimed" && event.data?.batch) return "выдана вместе с другими";
  return KIND[event.kind] ?? event.kind;
}

function noteForm({room, task_id}, reload) {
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

const isNote = (e) => e.kind === "metadata_updated" && e.agent === "owner" && e.data?.owner_note_id;

function story(events) {
  const shown = [...events].reverse().filter((e) => STORY.has(e.kind) || isNote(e)).slice(0, 30);
  return h("ul", { class: "timeline" }, ...shown.map((e) => h("li", { "data-key": e.id, class: ["done", "question", "claimed"].includes(e.kind) ? "key" : "" },
    h("div", { class: "when" }, `${when(e.at)} · ${isNote(e) ? "замечание" : eventLabel(e)} · ${e.agent ? actorName(e) : "система"}`),
    handoffDetail(e),
    e.text ? h("div", { class: "story-text" }, isNote(e) ? e.text : plain(e.text)) : null)));
}

function service(card, item) {
  const pairs = [["ID", item.task_id], ["Комната", item.room], ["Создал", agentName(card.created_by)],
    ["Сессия", item.holder?.session], ["Аккаунт", item.holder?.account], ["Заметка", card.note],
    ["Поручение целиком", card.full_brief || item.next_step], ...serviceFacts(card, item)];
  return h("details", {"data-key": "service"}, h("summary", {}, "Служебное"),
    h("dl", { class: "facts", style: "margin-top:10px" },
      ...pairs.filter(([, v]) => v).flatMap(([k, v]) => [h("dt", {}, k), h("dd", { class: "faint" }, v)])),
    estimateHistory(card), taskAccounting(item));
}

export function taskView(root, { params }) {
  const view = liveView(root, () => taskData(params.room, params.taskId), (card, reload) => {
    const item = card.item.waiting_until === undefined && ["waiting", "stale_progress"].includes(card.item.state)
      ? {...card.item, waiting_until:card.waiting_until} : card.item;
    newest.set(item.room + "\n" + item.task_id, Math.max(0, ...card.events.map((event) => event.id)));
    const panel = root.closest("dialog");
    const heading = panel?.querySelector(":scope > header > h2");
    if (card.task_number && heading && panel.getAttribute("aria-label") !== "Задача №" + card.task_number) {
      heading.textContent = "Задача №" + card.task_number;
      panel.setAttribute("aria-label", heading.textContent);
    }
    const open = card.questions.filter((q) => ANSWERABLE.includes(q.status));
    const instead = card.actions.length ? card.questions.filter((q) => q.answered_instead) : [];
    return [h("div", { class: "page" },
      h("header", { class: "task-head" },
        h("h1", {}, item.title),
        h("p", { class: "meta" }, `${card.task_number && !heading ? "№" + card.task_number + " · " : ""}${item.project || "без проекта"} · поставлена ${duration(item.age_s)} назад`),
        stateLine(card, item)),
      open.length ? h("ul", { class: "bare asks" }, ...open.map((q) => question(card, q, reload))) : null,
      instead.length ? h("ul", { class: "bare" }, ...instead.map((q) => otherwise(card, q, reload))) : null,
      taskSummary(card, item),
      taskSource(card),
      handoff(card, reload),
      actions(card, reload),
      personalMark(card.personal, async (personal) => {
        try {
          await api.personalTask(item.room, item.task_id, personal);
        } catch (failure) {
          if (failure.unknown) { invalidate(); void reload(true); }
          throw failure;
        }
        invalidate();
        await reload(true);
      }),
      noteForm(item, reload),
      h("section", {}, h("h2", {}, "Ход работы"), story(card.events)),
      service(card, item))];
  });
  return {...view, destroy: watchRevisions(root, () => view.refresh({keepInput: true}))};
}
