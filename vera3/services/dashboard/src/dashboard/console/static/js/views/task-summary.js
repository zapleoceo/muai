/** Верх карточки задачи: состояние, путь, сделано и дальше, время, люди. Остальное в «Подробнее». */
import { batchText } from "../batch-stage.js";
import { h } from "../dom.js";
import { duration, when } from "../format.js";
import { AGENTS, avatar, claimPortraits, sessionKey } from "../portraits.js";
import { agentName, checkpointText, executorName, plain } from "../ui.js";
import { estimateFacts, pauseFact, timeBlock } from "./task-estimate.js";
import { DISPATCHER, PICKING, finished, headline, path } from "./task-state.js";

const LONG = 120;
const MARKS = {past: "пройдено", now: "сейчас", next: "впереди", unknown: "нет записи"};

/** Длинный текст виден двумя строками, целиком раскрывается по нажатию. */
function fold(key, name, head, text) {
  const content = [head, text ? h("span", {class: "task-text"}, text) : null];
  return text?.length > LONG
    ? h("details", {class: name + " task-fold", "data-key": key}, h("summary", {}, ...content))
    : h("div", {class: name, "data-key": key}, ...content);
}

export function stateLine(card, item) {
  const {tone, word, text, side} = headline(card, item);
  return fold("state", "task-state tone-" + tone, h("span", {class: "task-state-head"},
    h("b", {class: "status"}, word), side ? h("span", {class: "task-side"}, side) : null), text);
}

function track(card, item) {
  return h("ol", {class: "task-path tone-" + headline(card, item).tone, "aria-label": "Путь задачи", "data-key": "path"},
    ...path(card, item).map(({id, name, mark}) => h("li", {
      "data-key": id, "data-mark": mark, "aria-current": mark === "now" ? "step" : null, title: MARKS[mark],
    }, name, h("span", {class: "task-sr"}, ", " + MARKS[mark]))));
}

const letters = (text) => plain(text).toLowerCase().replace(/[^\p{L}\p{N}]+/gu, " ").trim();
/** Повтор уже показанного текста не несёт нового. */
const repeats = (text, shown) => Boolean(text && shown) && ` ${letters(shown)} `.includes(` ${letters(text)} `);

function steps(card, item) {
  const {text: state} = headline(card, item);
  const done = plain(item.progress_text), next = plain(item.next_step);
  const age = item.state === "in_progress" ? "" : ` · ${duration(item.progress_age_s)} назад`;
  const label = (text) => h("span", {class: "task-label"}, text);
  return [
    done && !repeats(done, state) ? fold("step-done", "task-step", label("Сделано" + age), done) : null,
    next && !finished(item) && !repeats(next, state) && letters(next) !== letters(done) ? fold("step-next", "task-step", label("Дальше"), next) : null,
  ];
}

/** Один человек стоит в списке один раз со всеми своими ролями. */
function people(card, item) {
  const {holder} = item, performers = card.performers ?? [], shown = new Map();
  const add = (key, role, name = agentName(key), face = key.toLowerCase(), agent = name) => {
    if (shown.has(key)) shown.get(key).roles.push(role);
    else shown.set(key, {key, name, face, agent, roles: [role]});
  };
  if (holder) add(holder.session || holder.agent, "держит", executorName(holder), sessionKey(holder), agentName(holder.agent));
  else if (performers.length === 1) add(performers[0], "выполнял");
  if (card.responsible === DISPATCHER) {
    const picking = !holder && !finished(item) && !(item.waiting_until && !item.wait_elapsed)
      && headline(card, item).text !== PICKING;
    add(DISPATCHER, picking ? "подбирает исполнителя" : "отвечает", AGENTS.dispatcher.name, "dispatcher");
  } else if (card.responsible) add(card.responsible, "отвечает");
  const rest = performers.filter((name) => !shown.has(name));
  if (!shown.size && !rest.length) return null;
  claimPortraits([...shown.values()].map((person) => person.face));
  return h("div", {class: "task-people", "data-key": "people"},
    ...[...shown.values()].map(({key, name, face, agent, roles}) => h("div", {class: "task-person", "data-key": key},
      h("span", {"data-local": face}, avatar(face, name)), h("span", {}, h("b", {}, name), h("small", {}, roles.join(" и ") + (agent === name ? "" : " · " + agent))))),
    rest.length ? h("details", {"data-key": "performers"},
      h("summary", {}, (shown.size ? "ещё " : "Выполняли: ") + rest.length),
      h("p", {}, (shown.size ? "Раньше выполняли: " : "") + rest.map(agentName).join(", "))) : null);
}

function more(card, item) {
  const {text: state} = headline(card, item), stage = batchText(item);
  const unseen = (text) => text && !repeats(text, state) && plain(text);
  const pairs = [
    ["Этап", unseen(stage)],
    ["Причина ожидания", item.waiting_until && unseen(card.waiting_reason)],
    ["Причина", unseen(item.attention_reason)],
    ["Отвечает", checkpointText(item) && !card.responsible && !item.holder && "Не назначен"],
    ["Контроль", checkpointText(item) && (item.next_checkpoint_at ? when(item.next_checkpoint_at) : "Не назначен")],
    pauseFact(card),
    ...estimateFacts(card),
  ].filter(([, value]) => value);
  return pairs.length ? h("details", {"data-key": "more"}, h("summary", {}, "Подробнее"),
    h("dl", {class: "facts"}, ...pairs.flatMap(([name, value]) => [h("dt", {}, name), h("dd", {}, value)]))) : null;
}

export function taskSummary(card, item) {
  return h("section", {class: "task-summary", "aria-label": "Главное о задаче"},
    track(card, item), ...steps(card, item), timeBlock(card), people(card, item), more(card, item));
}
