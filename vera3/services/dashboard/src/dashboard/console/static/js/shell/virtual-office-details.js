/** Как участник выглядит в списке и в правой панели. Неизвестное названо словами, а не пустым местом. */
import { h } from "../dom.js";
import { duration, utcMs, when } from "../format.js";
import { icon, svg } from "../kit.js";
import { familyOf, modelTitle } from "../faces.js";
import { AGENTS, avatar } from "../portraits.js";
import { executorName } from "../ui.js";
import { laptop, stack } from "./virtual-office-art.js";
import { cardLoad, seatOf, stationOf } from "./virtual-office-model.js";
import { ago, brief, exchanged, mainCard } from "./virtual-office-people.js";
import { deedOf } from "./virtual-office-words.js";

// Знак, слово и пояснение: цвет один ничего не сообщает.
export const LOAD = [["work","play","в работе","исполнитель делает их сейчас"],["waiting","clock","ждут","срока, другой карточки или исполнителя"],
  ["asks","?","ждут вашего ответа","вопрос записан в карточке"],
  ["stuck","!","проблемы","заблокированы или давно без отметки"]];
export const loadMark = (key, sign) => h("i", {"data-s":key, "aria-hidden":"true"}, sign.length === 1 ? sign : icon(sign, 9));
/** Участки сцены: чья это роль и как подписан. */
export const STATIONS = {
  in:{name:"Вход", role:"Сюда приходит всё снаружи"}, dispatch:{face:"dispatcher"}, pm:{face:"pm"},
  queue:{name:"Очередь", role:"Карточки, которые сейчас никто не держит"}, offer:{name:"Выдача", role:"Карточку предложили исполнителю, он её ещё не принял"},
  check:{name:"Сдача", face:"otk"}, ci:{name:"Проверка CI", role:"GitHub проверяет текущую версию. Красная проверка возвращает карточку в работу"},
  release:{name:"Слияние", role:"Проверено, ждёт слияния в основную ветку"}, deploy:{name:"Выкладка", role:"Слито, сервер сверяет версию на проде"},
  done:{name:"Готово", role:"Закрыто за последние сутки"}, ask:{name:"Вопросы", role:"Нужен ответ. Карточка остаётся у держателя"},
  hold:{name:"Ожидание", role:"Ждут срока, ответа или другой карточки. Паузу снимает только владелец"},
  full:{name:"Фоновый CI", role:"Полный прогон после слияния. Его состояние Офис пока не получает, сбой приходит отдельным входящим"},
  out:{name:"Исходящие", role:"Письма и сообщения, которые готовят к отправке"}, finance:{face:"finance"}, vera:{face:"vera"}, watch:{face:"watch"},
};
export const stationName = id => STATIONS[id].name ?? AGENTS[STATIONS[id].face].name;
/** Один портрет участка в сцене и панели. Без подтверждённой модели у Веры и Диспетчера виден силуэт. */
export function stationAvatar(id, {model}) {
  const face = STATIONS[id].face;
  return face ? avatar(id === "dispatch" || id === "vera" ? null : face, model) : null;
}
export const actorLabel = actor => {
  const at = stationOf(actor);
  return at ? stationName(at) : executorName(actor);
};

const time = at => at === null || at === undefined ? "нет отметки" : when(new Date(at).toISOString());
const joined = (...parts) => parts.filter(Boolean).join(" · ");
const UNKNOWN = "неизвестно";

export function chart(bins) {
  if (!bins) return null;
  const top = Math.max(...bins), total = bins.reduce((a, b) => a + b, 0);
  const text = "Отметок в журнале за час: " + total;
  return svg("svg", {class:"vo-chart", viewBox:"0 0 47 12", role:"img", "aria-label":text},
    ...bins.map((n, i) => svg("rect", {x:i * 4, y:n ? 12 - Math.max(2, 12 * n / top) : 11, width:3,
      height:n ? Math.max(2, 12 * n / top) : 1, rx:.8, "data-empty":String(!n)})));
}

export const loadDots = cards => {
  const load = cardLoad(cards);
  return LOAD.filter(([key]) => load[key]).map(([key, sign, word, why]) =>
    h("span", {title:`${word}: ${load[key]} — ${why}`}, loadMark(key, sign), h("b", {}, load[key])));
};

/** Кто свободен, о том говорит его последний след: что сделал или когда был на связи. */
function traceOf(person, now, nameOf) {
  const at = utcMs(person.last?.at);
  if (at !== null) return deedOf(person.last, nameOf) + " " + ago(at, now);
  return person.seenAt ? "был на связи " + ago(person.seenAt, now) : null;
}

/** Живого сигнала нет: вместо «неизвестно» последнее действие и его время. */
export const wordOf = (person, now, nameOf) => person.word !== UNKNOWN ? person.word
  : traceOf(person, now, nameOf) ?? (Object.values(person.known).every(Boolean) ? "сигнала нет" : UNKNOWN);

export function doingOf(person, now, nameOf) {
  if (person.cards.length) return brief(mainCard(person.cards).title);
  if (!person.known.board) return "Карточки: " + UNKNOWN;
  if (person.busy) return "Карточка на доске не найдена";
  if (person.spent) return joined("Карточек нет", person.spent);
  return joined("Карточек нет", now && traceOf(person, now, nameOf));
}

/** Под портретом: цветная точка состояния и счётчики карточек. Слово остаётся в подсказке и для чтения с экрана. */
const underFace = (person, word) => h("span", {class:"vo-under"},
  h("em", {class:"vo-state", title:joined(word, ...person.problems)}, h("span", {}, joined(word, ...person.problems))),
  h("span", {class:"vo-tasks"}, ...loadDots(person.cards)));

/** Матрица обозначает семейство модели, а не отдельную сессию или выдуманное присутствие. */
export function personPortrait(person, surface) {
  const model = person.model?.trim() ?? "";
  const family = familyOf(model)?.maker;
  const openCode = /\b(?:open[- ]?code|kimi)\b/i.test(model) ||
    /\bopen[- ]?code\b/i.test(person.runtime ?? "") || /\bopen[- ]?code\b/i.test(person.actor?.agent ?? "");
  const maker = !model || /^unknown$/i.test(model) ? "none" :
    family ?? (/claude/i.test(model) ? "claude" : openCode ? "opencode" : "other");
  const id = surface + ":" + person.id;
  const shape="M24 3a9 9 0 1 1 0 18 9 9 0 1 1 0-18Z M15 24Q24 20 33 24L39 45 33 48 30 36 30 57 34 79 26 79 24 61 22 79 14 79 18 57 18 36 15 48 9 45Z";
  const clip="vo-matrix-"+Array.from(id).reduce((n,c)=>(Math.imul(n,31)+c.codePointAt(0))>>>0,0).toString(36);
  const glyphs=maker==="none"?[]:Array.from({length:8},(_,x)=>Array.from({length:15},(_,y)=>
    svg("text",{x:3+x*6,y:5+y*6,class:"vo-matrix-dot","data-stream":x%3},(x+y)%3===0?"1":"0"))).flat();
  return h("span",{class:"portrait vo-developer","data-maker":maker,"aria-hidden":"true"},
    svg("svg",{viewBox:"0 0 48 82",class:"vo-figure"},svg("path",{d:shape,class:"vo-figure-base"}),
      svg("defs",{},svg("clipPath",{id:clip},svg("path",{d:shape}))),
      svg("g",{"clip-path":"url(#"+clip+")",class:"vo-matrix"},...glyphs)));
}

/** Рабочее место: под портретом состояние и счётчики, справа только имя и текущая карточка, остальное в панели. */
export function desk(person, {open, openTask, routes, selected, now, nameOf}) {
  const plate = modelTitle(person.model) ?? "модель " + (person.known.agents ? "не сообщена" : UNKNOWN);
  return h("li", {"data-key":person.id, "data-seat":seatOf(person.actor), "data-has-cards":person.cards.length?"":null},
  h("span",{class:"vo-current"},h("span",{class:"vo-current-state",title:joined(wordOf(person, now, nameOf),...person.problems)},wordOf(person, now, nameOf)),cardNumbers(person.cards,openTask,routes,"desk")), h("button", {type:"button", class:"vo-person", "data-vo-person":person.id,
    "data-state":person.state, title:joined(person.name,wordOf(person,now,nameOf),plate), "aria-expanded":String(selected), onclick:open},
  h("span", {class:"vo-person-face"}, personPortrait(person,"desk"), underFace(person, wordOf(person, now, nameOf))),
  h("span", {class:"vo-person-text"}, h("b", {}, person.name), h("span",{class:"vo-plate",title:person.model??plate},plate), h("span", {class:"vo-person-doing"}, doingOf(person, now, nameOf))),
  h("span", {class:"vo-table", "aria-hidden":"true"}, laptop(), person.cards.length ? stack(person.cards.length) : null)));
}

const cardNumber = card => Number.isSafeInteger(card.task_number) && card.task_number > 0 ? "№" + card.task_number : String(card.id);
const cardTime = value => utcMs(value) === null ? "—" : when(value);
const cardTiming = card => "Старт " + cardTime(card.held_since) + " · прогноз " + cardTime(card.forecast_at);

/** Создание, срок ожидания и длительность оценки не подтверждают старт или прогноз. */
const stamp = (label, value) => h("span", {}, h("span",{class:"vo-time-label"},label + " "), utcMs(value) === null ? "—"
  : h("time", {dateTime:new Date(utcMs(value)).toISOString()}, when(value)));

/** Вторая шапка видна, только когда карточки стоят в два столбца. */
const timingHead = () => h("span",{class:"vo-timing-head"},h("span",{},"Задача"),h("span",{},"Старт"),h("span",{},"Прогноз"));

/** Точный адрес действия остаётся прежним при смене номера и времени в свежей доске. */
export const cardNumbers = (cards, open, routes = [], mode = "tiles") => {
  const visible=cards.filter(card=>card.open || routes.some(r=>r.room===card.room && r.task_id===card.id));
  return h("span",{class:"vo-card-numbers", "data-layout":mode},...(mode==="desk" ? visible.slice(0,2).map(timingHead) : []),...(mode==="desk" ? visible : visible.slice(0,4)).map(card =>
  h("button",{type:"button","data-key":JSON.stringify([card.room,card.id]),"data-vo-card":card.id,
    title:[card.room + " " + cardNumber(card),card.word,card.title,cardTiming(card)].filter(Boolean).join(" · "),
    "aria-label":[cardNumber(card),card.title,card.word,cardTiming(card)].filter(Boolean).join(" · "),
    onclick:()=>card.open ? card.open() : open(card.room,card.id)},
    h("b",{},cardNumber(card)),h("small",{class:"vo-card-timing"},stamp("Старт",card.held_since),stamp("Прогноз",card.forecast_at)))),
  mode!=="desk" && visible.length>4 ? h("small",{},"ещё "+(visible.length-4)) : null);
};

function movesFact(sent, got) {
  const loose = sent.loose + got.loose;
  if (!(sent.done + got.done + sent.offered + got.offered + loose)) return null;
  return ["Передачи за час", joined("отдал " + sent.done, "получил " + got.done, sent.offered && "предложил " + sent.offered,
    got.offered && "предложено ему " + got.offered, loose && "без номера " + loose, "по карточкам доски")];
}

/** Факты участника для правой панели. events — передачи за час, null — журнал неизвестен. */
export function personFacts(person, {now, events, link, nameOf = actorLabel}) {
  const {sent, got} = exchanged(events ?? [], person.actor, now), main = person.cards.length && mainCard(person.cards);
  return [
    ["Сейчас", main ? main.title || main.id : doingOf(person)],
    ["Последнее действие", person.last ? joined([deedOf(person.last, nameOf), brief(person.last.title)].filter(Boolean).join(": "), time(utcMs(person.last.at)))
      : !events ? UNKNOWN : "в последних записях журнала нет"],
    ["Модель", person.model ? joined(person.model, person.effort,
      person.reportedAt ? "по отчёту сессии от " + time(person.reportedAt) : "указана при входе") : person.known.agents ? "сессия не сообщила" : UNKNOWN],
    ["Среда", joined(person.runtime, person.machine) || (person.known.overview ? "сессия не сообщила" : UNKNOWN)],
    ["Связь", !person.known.overview ? UNKNOWN : person.alive === null ? "сессия не найдена в реестре"
      : joined(person.word, "последнее обращение " + time(person.seenAt))],
    !events ? ["Передачи за час", UNKNOWN] : movesFact(sent, got),
    link ? [link.took ? "Задачу передал" : "Последним передал", joined(nameOf(link.other), brief(link.event.title), time(utcMs(link.event.at)))] : null,
    person.limit ? ["Лимит аккаунта", h("span", {}, h("progress", {max:100, value:Math.round(person.limit.percent_used)}),
      ` ${person.limit.window}: использовано ${Math.round(person.limit.percent_used)}%`)] : null,
    person.done7d != null ? ["Закрыто за 7 дней", String(person.done7d)] : null,
    person.problems.length ? ["Проблемы", person.problems.join(", ")] : null,
  ].filter(Boolean);
}

/** Факты участка: диспетчер и серверные роли сессий не имеют, их след — пульс и обращения к модели. */
export function stationFacts(id, {now, call, dispatcher, note, model}) {
  const own = dispatcher?.available && dispatcher;
  return [
    ["Роль", STATIONS[id].role ?? AGENTS[STATIONS[id].face].role],
    note ? ["Состояние", note] : null,
    own ? ["Модель", model ? joined(model, "ответила " + time(call && !call.failed && call.model === model && call.at >= (utcMs(own.last_result_at) ?? 0) ? call.at : utcMs(own.last_result_at)))
      : own.model ? own.model + " · запрошена, ответ провайдером не подтверждён" : "для последнего решения не подтверждена"] : null,
    own ? ["Среда", own.host || "не подтверждена"] : null,
    own?.p50_s != null ? ["Время решения", "обычно " + duration(own.p50_s)] : null,
    call ? ["Обращение к модели", joined(call.title, time(call.at), call.failed ? "ошибка" : "ответ получен")] : null,
    !own && (model || call) ? ["Модель", model || (!call?.failed && call?.model) || "провайдер не назвал"] : null,
  ].filter(Boolean);
}
