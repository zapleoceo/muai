/** Путь карточки только по её журналу: этап без записи не дорисовывается, а называется недостающим. */
import { utcMs } from "../views/agents-now-model.js";

const TAKEN = new Set(["claimed","handoff_accept","offer_accepted"]);
const STAGES = {
  created:["Поставлена"], released:["Отпущена"], waiting:["Ждёт"], wait_resolved:["Ожидание снято"],
  paused:["Пауза"], resumed:["Продолжена"], question:["Вопрос"], answered:["Ответ получен"],
  blocked:["Заблокирована","stuck"], unblocked:["Разблокирована"], lease_expired:["Исполнитель пропал","stuck"],
  ci_failed:["Проверки упали","stuck"], qa_submitted:["Сдана в ОТК"], qa_rejected:["ОТК вернул","stuck"],
  qa_passed:["ОТК принял","done"], qa_deployed:["Выложена","done"], done:["Готово","done"], cancelled:["Отменена"],
};
const EXPECTED = [["ОТК",["qa_submitted","qa_passed","qa_rejected"]],["выкладка",["qa_deployed"]]];
const SHOWN = 12;

/** source — входящее, из которого выросла карточка: {at,name}; null, если его нет; undefined, если недоступно. */
export function cardPath(card, source) {
  const events = card?.events ?? [], kinds = new Set(events.map(e=>e.kind));
  const steps = source ? [{id:"inbox", at:source.at, group:"inbox", word:"Входящее", tone:"", name:source.name}] : [];
  for (const e of events) {
    const taken = TAKEN.has(e.kind), stage = taken ? (e.data?.batch ? ["Выдана"] : ["Взята","work"]) : STAGES[e.kind];
    const last = steps.at(-1);
    if (!stage || utcMs(e.at) === null) continue;
    const group = taken ? "taken:" + e.agent : e.kind;
    if (last?.group === group) continue;
    steps.push({id:e.id, at:e.at, group, word:stage[0], tone:stage[1] ?? "", agent:e.agent});
  }
  // Сообщение могли привязать уже после постановки: место в пути решает время.
  steps.sort((a, b) => utcMs(a.at) - utcMs(b.at));
  return {
    steps:steps.slice(-SHOWN), earlier:Math.max(0,steps.length-SHOWN), cut:events.length > 0 && !kinds.has("created"),
    source:source === undefined ? "источник входящего недоступен" : source === null ? "входящее сообщение не привязано" : null,
    missing:EXPECTED.filter(([,need])=>!need.some(kind=>kinds.has(kind))).map(([name])=>name),
  };
}
