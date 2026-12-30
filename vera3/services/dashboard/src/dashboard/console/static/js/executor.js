/** Исполнитель карточки: одни и те же слова и одна плашка во всём Пульте. */
import { notStarted } from "./batch-stage.js";
import { h } from "./dom.js";
import { knownName } from "./names.js";
import { ownFace } from "./portraits.js";
import { actorName, agentName } from "./ui.js";

const DISPATCHER = "server_dispatcher", LEGACY = "acer_dispatcher", FINAL = ["done", "cancelled"];
// Владелец и диспетчер не модели: спрашивать у них паспорт незачем.
const PLAIN = new Set([DISPATCHER, LEGACY, "pm", "owner", "dima"]);

/** Имя из книги, а пока она не прочитана, из паспорта. Место и занятие уже в имени.
 * Аренду без метки сессии книга знает только по учётке, поэтому там имя даёт паспорт держателя. */
function who(id, role, holder, passport, face) {
  const known = holder && !holder.session && passport?.name ? null : knownName(holder?.session ? holder.agent + "/" + holder.session : id);
  return {id, role, agent: holder?.agent ?? null, face, name: known ?? passport?.name ?? (holder ? actorName(holder) : agentName(id)),
    model: PLAIN.has(id.toLowerCase()) ? null : passport?.model ?? "модель неизвестна"};
}

const low = (id) => id?.trim().toLowerCase();
const byName = (item, role) => who(item.responsible.trim(), role, null, item.assignee,
  low(item.responsible) === DISPATCHER ? "dispatcher" : ownFace(low(item.responsible)));
// Аренда Веры без сессии это доставка, а не работа.
const heldBy = ({holder}) => holder && (holder.agent !== "vera" || holder.session) ? holder.session || holder.agent : null;

/** Один человек за карточкой: держатель, а если её никто не держит, назначенный. */
export function executorOf(item) {
  const id = heldBy(item), closed = FINAL.includes(item.state);
  if (item.holder?.agent === "office-release" && !item.holder.session && !item.holder.passport?.name) {
    return {id, role:"Служба", name:"Автовыкладка", kind:"release", model:null, face:null, agent:id};
  }
  if (id) return who(id, notStarted(item) ? "Назначен" : "Исполнитель", item.holder, item.holder.passport, ownFace(item.holder.agent));
  // Никто не держит, а карточка на проверке: прежний исполнитель сейчас не работает, проверяющего называет этап.
  if (item.board_stage === "check") return null;
  if (!low(item.responsible)) return null;
  if ([DISPATCHER,LEGACY].includes(low(item.responsible))) {
    if (closed || item.board_stage === "waiting" || item.board_stage === "paused") return null;
    return {id:"pm", role:"Требуется назначение", name:"PM", agent:null, face:"pm", model:null};
  }
  return byName(item, closed ? "Исполнитель" : "Назначен");
}

/** Плашка: имя и модель. `face` это портрет, если для него есть место. */
export const executorPill = ({name, model}, face = null) =>
  h("span", {class: "executor-pill"}, face, h("span", {}, h("b", {}, name), model ? " " + model : null));

/** Роль словом и плашка. */
export const executorLine = (person) => h("span", {class: "executor-line"}, person.role, " ", executorPill(person));

/** A named coordinator is not evidence of an active lease. Keep historical cards intact. */
export function cardExecutor(item) {
  const person = executorOf(item);
  if (heldBy(item) || FINAL.includes(item.state)) return person;
  const action = item.board_action;
  const actor = action?.actor || item.waits_for?.agent;
  const owner = actor ? (low(actor) === "pm" ? "PM" : agentName(actor)) :
    (person?.id === "pm" && low(item.responsible) !== "pm" ? null : person?.name) || (["check","release"].includes(item.board_stage) ? action?.role : null);
  return {kind:"vacant", role:"Без исполнителя", name:owner || "Без исполнителя", owner,
    model:null, face:null, nobody:true};
}
