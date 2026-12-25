/** Исполнитель карточки: одни и те же слова и одна плашка во всём Пульте. */
import { notStarted } from "./batch-stage.js";
import { h } from "./dom.js";
import { AGENTS, ownFace } from "./portraits.js";
import { agentName } from "./ui.js";

const DISPATCHER = "server_dispatcher", FINAL = ["done", "cancelled"];
// Владелец и диспетчер не модели: спрашивать у них паспорт незачем.
const PLAIN = {[DISPATCHER]: AGENTS.dispatcher.name, owner: "Дмитрий", dima: "Дмитрий"};

// Так же сервер называет брокерного исполнителя в паспорте (executor_passports.py).
const SERVER_AGENT = "Серверный агент";

/** Имя для человека: без подчёркиваний и служебных меток. */
export const humanName = (id) => PLAIN[id.toLowerCase()]
  ?? (/^broker-/i.test(id) ? SERVER_AGENT : agentName(id).replaceAll("_", " "));

function who(id, role, agent, passport, face) {
  const plain = PLAIN[id.toLowerCase()], name = plain ?? passport?.name ?? humanName(id), program = agent && agentName(agent);
  return {id, role, agent, face, name, program: passport?.model || program === name ? null : program, place: passport?.place ?? null,
    model: plain ? null : passport?.model ?? "модель неизвестна"};
}

const low = (id) => id?.trim().toLowerCase();
const byName = (item, role) => who(item.responsible.trim(), role, null, item.assignee,
  low(item.responsible) === DISPATCHER ? "dispatcher" : ownFace(low(item.responsible)));
// Аренда Веры без сессии это доставка, а не работа.
const heldBy = ({holder}) => holder && (holder.agent !== "vera" || holder.session) ? holder.session || holder.agent : null;

/** Один человек за карточкой: держатель, а если её никто не держит, назначенный. */
export function executorOf(item) {
  const id = heldBy(item), closed = FINAL.includes(item.state);
  if (id) return who(id, notStarted(item) ? "Назначен" : "Исполнитель", item.holder.agent, item.holder.passport, ownFace(item.holder.agent));
  if (!low(item.responsible)) return null;
  if (low(item.responsible) === DISPATCHER) return closed ? null : byName(item, "Исполнителя подбирает");
  return byName(item, closed ? "Исполнитель" : "Назначен");
}

/** Ответственный, если это не сам исполнитель. Место ему в подробностях, а не рядом с исполнителем. */
export function otherResponsible(item) {
  const id = heldBy(item), owner = low(item.responsible);
  return id && owner && owner !== low(id) && owner !== DISPATCHER ? byName(item, "Отвечает") : null;
}

export const aboutExecutor = ({place, program, model}) => [place, program, model].filter(Boolean).join(" · ");

/** Плашка: имя, место и модель. `face` это портрет, если для него есть место. */
export function executorPill(person, face = null) {
  const {name} = person, about = aboutExecutor(person);
  return h("span", {class: "executor-pill"}, face, h("span", {}, h("b", {}, name), about ? " " + about : null));
}

/** Роль словом и плашка. */
export const executorLine = (person) => h("span", {class: "executor-line"}, person.role, " ", executorPill(person));
