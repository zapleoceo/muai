/** Исполнитель карточки: одни и те же слова и одна плашка во всём Пульте. */
import { notStarted } from "./batch-stage.js";
import { h } from "./dom.js";
import { knownName } from "./names.js";
import { ownFace } from "./portraits.js";
import { actorName, agentName } from "./ui.js";

const DISPATCHER = "server_dispatcher", LEGACY = "acer_dispatcher", FINAL = ["done", "cancelled"];
// Владелец и диспетчер не модели: спрашивать у них паспорт незачем.
const PLAIN = new Set([DISPATCHER, LEGACY, "pm", "owner", "dima"]);

/** Имя из книги, а пока она не прочитана, из паспорта. Место и занятие уже в имени. */
function who(id, role, holder, passport, face) {
  const known = knownName(holder?.session ? holder.agent + "/" + holder.session : id);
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
  if (id) return who(id, notStarted(item) ? "Назначен" : "Исполнитель", item.holder, item.holder.passport, ownFace(item.holder.agent));
  if (!low(item.responsible)) return null;
  if ([DISPATCHER,LEGACY].includes(low(item.responsible))) {
    if (closed || item.board_stage === "waiting" || item.board_stage === "paused") return null;
    return {id:"pm", role:"Требуется назначение", name:"PM", agent:null, face:"pm", model:null};
  }
  return byName(item, closed ? "Исполнитель" : "Назначен");
}

/** Ответственный, если это не сам исполнитель. Место ему в подробностях, а не рядом с исполнителем. */
export function otherResponsible(item) {
  const id = heldBy(item), owner = low(item.responsible);
  return id && owner && owner !== low(id) && ![DISPATCHER,LEGACY].includes(owner) ? byName(item, "Отвечает") : null;
}

/** Плашка: имя и модель. `face` это портрет, если для него есть место. */
export const executorPill = ({name, model}, face = null) =>
  h("span", {class: "executor-pill"}, face, h("span", {}, h("b", {}, name), model ? " " + model : null));

/** Роль словом и плашка. */
export const executorLine = (person) => h("span", {class: "executor-line"}, person.role, " ", executorPill(person));
