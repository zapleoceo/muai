/** События журнала обычной фразой: «Дуэт передал задачу разработчикам». Служебных слов и кодов здесь нет. */
import { stationOf } from "./virtual-office-model.js";

const TO = {"Дот":"Доту", "Дуэт":"Дуэту", "Вера":"Вере", "Диспетчер":"Диспетчеру", "Координация":"Координации",
  "Финансист":"Финансисту", "Сторож":"Сторожу", "Дима":"Диме"};
const SHE = new Set(["Вера", "Координация"]);
// Мужской и женский род. Адресат добавляется к фразам, где он есть.
const SAID = {
  request:["дал поручение", "дала поручение"], question:["задал вопрос", "задала вопрос"],
  offer_sent:["предложил задачу", "предложила задачу"], handoff_offer:["предложил задачу", "предложила задачу"],
  offer_accepted:["передал задачу", "передала задачу"], handoff_accept:["передал задачу", "передала задачу"],
  claimed:["взял задачу", "взяла задачу"], progress:["рассказал о ходе работы", "рассказала о ходе работы"],
  blocked:["ждёт помощи"], unblocked:["получил помощь", "получила помощь"], resumed:["вернулся к задаче", "вернулась к задаче"],
  waiting:["отложил задачу", "отложила задачу"], done:["закончил задачу", "закончила задачу"],
};
const head = name => name.split(/[,:]/)[0];

/** Кому: у имён людей и участков меняется только первое слово, «Claude, Acer» не склоняется. */
function toWhom(actor, name) {
  if (!actor.session && !stationOf(actor) && !TO[head(name)]) return "разработчикам";
  return TO[head(name)] ? TO[head(name)] + name.slice(head(name).length) : name;
}

/** Что сделал: без имени того, кто сделал. nameOf даёт имя участника. */
export function deedOf(event, nameOf) {
  const [he, she = he] = SAID[event.kind] ?? [(event.label || "отметился в задаче").toLowerCase()];
  const verb = event.source && SHE.has(head(nameOf(event.source))) ? she : he;
  return event.target ? verb + " " + toWhom(event.target, nameOf(event.target)) : verb;
}

export const sayEvent = (event, nameOf) => nameOf(event.source) + " " + deedOf(event, nameOf);
