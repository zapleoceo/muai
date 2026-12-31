/** Карточка задачи: «История» — события, которые двигают задачу, и причина подбора исполнителя. Комментарии стоят отдельно. */
import { h } from "../dom.js";
import { when } from "../format.js";
import { actorName, agentName, plain } from "../ui.js";
import { effort } from "./task-handoff.js";

// в ходе работы показываем то, что двигает задачу; продления аренды и служебные отметки — нет
const STORY = new Set(["created", "claimed", "progress", "question", "question_closed", "answered", "blocked", "unblocked",
  "handoff_offer", "handoff_accept", "paused", "resumed", "done", "cancelled", "released", "waiting"]);
const KIND = {
  created: "поставлена", claimed: "взята в работу", progress: "прогресс", question: "вопрос",
  question_closed: "вопрос снят", answered: "ответ", blocked: "заблокирована", unblocked: "разблокирована", handoff_offer: "предложена передача",
  handoff_accept: "передана", paused: "пауза", resumed: "продолжена", done: "готово", cancelled: "отменена",
  released: "отпущена", waiting: "ждёт",
};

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
  if (event.data?.rework) return "возвращена на доработку";
  if (event.kind === "claimed" && event.data?.batch) return "выдана вместе с другими";
  return KIND[event.kind] ?? event.kind;
}

const isLink = (e) => e.kind === "metadata_updated" && e.data?.action === "link";
// кого и почему выбрал диспетчер (inbox/delivery_pm.py); прочие служебные правки карточки не показываем.
// Модель может быть null: исполнитель её не назвал, а причина есть
const isChoice = (e) => e.kind === "metadata_updated" && e.agent === "office_dashboard" && Object.hasOwn(e.data ?? {}, "executor_model") && Boolean(e.text);

export function story(events) {
  const shown = [...events].reverse().filter((e) => STORY.has(e.kind) || isLink(e) || isChoice(e)).slice(0, 30);
  return h("ul", { class: "timeline" }, ...shown.map((e) => h("li", { "data-key": e.id, class: ["done", "question", "claimed"].includes(e.kind) ? "key" : "" },
    h("div", { class: "when" }, `${when(e.at)} · ${isLink(e) ? "связь" : isChoice(e) ? "подбор исполнителя" : eventLabel(e)} · ${e.agent ? actorName(e) : "система"}`),
    handoffDetail(e),
    e.text ? h("div", { class: "story-text" }, plain(e.text)) : null)));
}
