/** Карточка задачи: суть сверху, решения владельца, вопросы, ход работы; служебное — в раскрытии. */
import { api } from "../api.js";
import { batchText } from "../batch-stage.js";
import { h } from "../dom.js";
import { duration, when } from "../format.js";
import { invalidate, taskData } from "../store.js";
import { actorName, agentName, checkpointText, firstSentence, plain, statusPill } from "../ui.js";
import { liveView, reasonForm } from "../view.js";
import { estimateFacts, estimateHistory } from "./task-estimate.js";
import { taskAccounting } from "./task-accounting.js";
import { personalMark } from "./personal-mark.js";
import { taskSource } from "./task-source.js";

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
    target.disabled = estimate.disabled = submit.disabled = true;
    try {
      await api.handoff(room, id, target.value, raw, options.version);
      invalidate();
      form.replaceChildren(h("p", {role: "status"}, "Предложение отправлено. Ждём приёма."));
      await reload();
    } catch (failure) {
      error.textContent = failure.message;
      target.disabled = estimate.disabled = submit.disabled = false;
    }
  };
  return h("details", {"data-key": "handoff", "data-local": JSON.stringify([options, card.estimate_hours])},
    h("summary", {}, "Передать задачу"),
    h("p", {class: "muted"}, "Укажите, сколько времени потребуется выбранному агенту. Прогноз не меняет срок задачи. До приёма задача остаётся у PM."), form);
}

function workDuration(seconds) {
  if (seconds < 60) return seconds + " с";
  const minutes = Math.floor(seconds / 60) % 60;
  const hours = Math.floor(seconds / 3600);
  return [hours && hours + " ч", minutes && minutes + " мин", !hours && seconds % 60 && seconds % 60 + " с"]
    .filter(Boolean).join(" ");
}

function facts(card) {
  const item = card.item;
  const pairs = [
    ["Этап", batchText(item)],
    // целиком текст прогресса есть в ходе работы; здесь — первая фраза
    ["Что сделано", item.progress_text && `${duration(item.progress_age_s)} назад: ${firstSentence(item.progress_text, 240)}`],
    ["Дальше", item.next_step && firstSentence(item.next_step, 200)],
    ["Причина ожидания", item.waiting_until && (card.waiting_reason || item.attention_reason)],
    ["Причина", item.attention_reason && !item.waiting_until && item.attention_reason],
    ["Выполняли", card.performers?.length > 1 && card.performers.join(", ")],
    ["Исполнитель", card.performers?.length === 1 && card.performers[0]],
    ["Владение без пауз", card.work_seconds != null && workDuration(card.work_seconds)],
    ["Токены по квитанциям", card.tokens != null && (card.tokens_uncertain ? "≈ " : "") + card.tokens.toLocaleString("ru-RU")],
    ["Отвечает", card.responsible === "Server_Dispatcher" && !item.holder
      ? (item.waiting_until && !item.wait_elapsed ? "Диспетчер" : "Диспетчер подбирает исполнителя")
      : !card.performers?.includes(card.responsible) && (card.responsible || (checkpointText(item) && (item.holder ? actorName(item.holder) : "Не назначен")))],
    ["Контроль", checkpointText(item) && (item.next_checkpoint_at ? when(item.next_checkpoint_at) : "Не назначен")],
    ...estimateFacts(card),
  ];
  return h("dl", { class: "facts" }, ...pairs.filter(([, v]) => v).flatMap(([k, v]) => [h("dt", {}, k), h("dd", {}, v)]));
}

function actions(card, reload) {
  if (!card.actions.length) return null;
  const { room, task_id: id } = card.item;
  const slot = h("div", {});
  const buttons = card.actions.map((action) => h("button", {
    type: "button", class: action === "cancel" ? "plain danger" : "plain", "data-action": action,
    onclick: (event) => {
      for (const other of event.currentTarget.parentNode.children) other.setAttribute("aria-pressed", String(other === event.currentTarget));
      // подпись «Подтвердить», а не имя действия: иначе на экране две одинаковые кнопки
      const form = reasonForm("Подтвердить", "Причина", async (reason) => {
        await api.act(room, id, action, reason);
        invalidate();
        slot.replaceChildren();
        await reload();
      }, { danger: action === "cancel", caption: `Причина — «${ACTIONS[action]}»`, hint: "Например: дубль, уже не нужно" });
      slot.replaceChildren(form);
      form.querySelector("input").focus();
    },
  }, ACTIONS[action]));
  return h("section", { "data-key": "actions", "data-local": JSON.stringify(card.actions) }, h("div", { class: "toolbar" }, ...buttons), slot);
}

/** Только открытый вопрос: закрытые с ответами уже есть в ходе работы. */
function question(card, entry, reload) {
  const { room, task_id: id } = card.item;
  const form = reasonForm("Ответить", "Ответ", async (text) => {
    await api.answer(room, id, entry.qid, text);
    invalidate();
    document.activeElement?.blur();
    await reload();
  }, { caption: `${agentName(entry.asked_by)} спрашивает, ${when(entry.asked_at)}`, hint: "Твой ответ" });
  const version = card.question_close_version;
  const close = Number.isInteger(version) ? h("details", {},
    h("summary", {}, "Вопрос больше не актуален"),
    reasonForm("Снять вопрос", "Причина", async (reason) => {
      await api.closeQuestion(room, id, entry.qid, reason, version);
      invalidate();
      document.activeElement?.blur();
      await reload();
    }, {caption: "Задача останется открытой", hint: "Почему ответ уже не нужен?"})) : null;
  return h("li", { class: "ask", "data-key": entry.qid + ":" + version },
    h("p", { class: "question" }, entry.question), form, close);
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
  const form = h("form", {class: "form"}, field, submit, error);
  let key, previous;
  form.onsubmit = async (event) => {
    event.preventDefault();
    if (submit.disabled) return;
    const text = field.value.trim();
    if (!text) {
      error.textContent = "Введите замечание";
      field.focus();
      return;
    }
    if (previous !== text) {
      key = crypto.randomUUID().replaceAll("-", "");
      previous = text;
    }
    error.textContent = "";
    field.disabled = submit.disabled = true;
    try {
      await api.addNote(room, task_id, text, key);
      invalidate();
      form.replaceChildren(h("p", {role: "status"}, "Замечание сохранено"));
      await reload();
    } catch (failure) {
      error.textContent = failure.message;
      field.disabled = submit.disabled = false;
    }
  };
  return h("details", {"data-key": "owner-note", "data-local": JSON.stringify([room, task_id])},
    h("summary", {}, "Добавить замечание"),
    h("p", {class: "muted"}, "Текст увидят в истории этой задачи. Статус и сроки останутся прежними."), form);
}

const isNote = (e) => e.kind === "metadata_updated" && e.agent === "owner" && e.data?.owner_note_id;

function story(events) {
  const shown = [...events].reverse().filter((e) => STORY.has(e.kind) || isNote(e)).slice(0, 30);
  return h("ul", { class: "timeline" }, ...shown.map((e) => h("li", { "data-key": e.id, class: ["done", "question", "claimed"].includes(e.kind) ? "key" : "" },
    h("div", { class: "when" }, `${when(e.at)} · ${isNote(e) ? "замечание" : eventLabel(e)} · ${e.agent ? agentName(e.agent) : "система"}`),
    handoffDetail(e),
    e.text ? h("div", { class: "story-text" }, isNote(e) ? e.text : plain(e.text)) : null)));
}

function service(card) {
  const item = card.item;
  const pairs = [["ID", item.task_id], ["Комната", item.room], ["Создал", agentName(card.created_by)],
    ["Сессия", item.holder?.session], ["Аккаунт", item.holder?.account], ["Заметка", card.note],
    ["Поручение целиком", item.next_step]];
  return h("details", {}, h("summary", {}, "Служебное"),
    h("dl", { class: "facts", style: "margin-top:10px" },
      ...pairs.filter(([, v]) => v).flatMap(([k, v]) => [h("dt", {}, k), h("dd", { class: "faint" }, v)])));
}

export function taskView(root, { params }) {
  return liveView(root, () => taskData(params.room, params.taskId), (card, reload) => {
    const item = card.item.waiting_until === undefined && ["waiting", "stale_progress"].includes(card.item.state)
      ? {...card.item, waiting_until:card.waiting_until} : card.item;
    const panel = root.closest("dialog");
    const heading = panel?.querySelector(":scope > header > h2");
    if (card.task_number && heading && panel.getAttribute("aria-label") !== "Задача №" + card.task_number) {
      heading.textContent = "Задача №" + card.task_number;
      panel.setAttribute("aria-label", heading.textContent);
    }
    const open = card.questions.filter((q) => ANSWERABLE.includes(q.status));
    // «никто не взял» уже сказано статусом
    const who = item.holder ? ` · Держит ${actorName(item.holder)}` : "";
    return [h("div", { class: "page" },
      h("header", { class: "task-head" },
        h("h1", {}, item.title),
        h("p", { class: "meta" }, card.task_number && !heading ? "№" + card.task_number + " · " : "", statusPill(item), ` · ${item.project || "без проекта"}${who} · поставлена ${duration(item.age_s)} назад`),
        item.asks_owner === false && item.state === "needs_owner" ? h("p", { class: "tone-accent" }, item.state_label) : null),
      open.length ? h("ul", { class: "bare asks" }, ...open.map((q) => question(card, q, reload))) : null,
      taskSource(card),
      facts({...card, item}),
      estimateHistory(card),
      taskAccounting(item),
      handoff(card, reload),
      actions(card, reload),
      personalMark(card.personal, async (personal) => {
        await api.personalTask(item.room, item.task_id, personal);
        invalidate();
        await reload();
      }),
      noteForm(item, reload),
      h("section", {}, h("h2", {}, "Ход работы"), story(card.events)),
      service(card))];
  });
}
