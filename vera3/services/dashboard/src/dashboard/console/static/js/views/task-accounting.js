/** План и факт карточки. Читается по раскрытию, на живых обновлениях база не опрашивается. */
import { api, h, table } from "../kit.js";
import { hoursLabel, spell, when } from "../format.js";
import { actorName } from "../ui.js";
import { REPORTED, STAGES, TOKEN_HEADS, account, billing, facts, model, partsTable, signed, time, tokenCells, total } from "./accounting-parts.js";

const MISSING = {
  session: (m) => `${m.agent}: сессия в приложении не отметила начало или конец работы, её время и токены неизвестны`,
  unmarked: (m) => `${m.agent}: отмечено не всё время с карточкой. Что было в остальное время, неизвестно`,
  bounds: (m) => `Прогонов без записанных границ работы: ${m.count}`,
  receipts: (m) => `Прогонов без квитанции о токенах: ${m.count}`,
  usage: (m) => `Законченных прогонов сессий без токенов: ${m.count}`,
  overlap: (m) => `Прогонов сессий, которые пересеклись с прогоном на другой карточке: ${m.count}. Токены могли частично попасть и в соседнюю карточку`,
  counters: (m) => `Запросов без счётчиков токенов: ${m.count}`,
  cache_write: (m) => `Запросов, где Брокер не передал запись в кэш: ${m.count}. Вход мог быть больше`,
  pm: (m) => `Запросов PM без привязанной квитанции: ${m.count}`,
  review: (m) => `Запросов ОТК без привязанной квитанции: ${m.count}`,
};

function planText(plan) {
  if (!plan) return "не дана";
  if (!plan.at) return hoursLabel(plan.hours) + ", кто и когда дал, не записано";
  const source = [plan.agent && actorName(plan), when(plan.at)].filter(Boolean).join(" · ");
  return `${hoursLabel(plan.hours)} · ${source}`;
}

function workText(work) {
  if (work.seconds == null) return "нет данных";
  return (work.partial ? "не меньше " : "") + spell(work.seconds);
}

/** Время у исполнителя — не работа: рядом видно, сколько из него отмечено и сколько нет. */
function holdingFacts(held) {
  if (!held) return [];
  const least = (seconds) => seconds == null ? "неизвестно сколько" : (held.at_least ? "не меньше " : "") + spell(seconds);
  return [
    ["Была у исполнителя", least(held.seconds)],
    ["Из них отмечена работа", time(held.marked)],
    ["Из них ожидание", held.waited > 0 && spell(held.waited)],
    ["Из них не отмечено", least(held.unmarked)],
  ];
}

function content(data) {
  const {plan, work, tokens} = data;
  return [
    facts([
      ["Первая оценка", planText(plan)],
      ["Дана после начала", plan?.late_seconds > 0 && "через " + spell(plan.late_seconds)],
      ["Подтверждённая работа", workText(work)],
      ["Пауза во время прогона", data.paused_seconds > 0 && `${spell(data.paused_seconds)}, это время входит в работу`],
      ...holdingFacts(data.holding),
      ["Работа против плана", plan && signed(data.deviation_seconds)],
      [data.closed_at ? "Полный срок" : "Срок до сейчас", time(data.term_seconds)],
      ["Токены", tokens.total == null ? "нет данных" : total(tokens)],
    ]),
    data.missing.length ? h("ul", {class: "bare muted"}, ...data.missing.map((m) => h("li", {}, MISSING[m.kind](m)))) : null,
    h("h3", {}, "Из чего сложился срок"),
    partsTable("Из чего сложился срок", data.parts, (part) => part.seconds / data.term_seconds),
    work.rows.length ? table("Работа по этапам", ["Этап", "Исполнитель", "Работа"],
      work.rows.map((row) => [STAGES[row.stage], row.agent, spell(row.seconds)])) : null,
    h("h3", {}, "Токены по этапам"),
    table("Токены по этапам", ["Этап", "Агент", "Модель", "Аккаунт", "Тариф", ...TOKEN_HEADS, "Ответ модели"],
      tokens.rows.map((row) => [STAGES[row.stage], row.agent, model(row), account(row), billing(row), ...tokenCells(row),
        row.model_ms == null ? "—" : spell(row.model_ms / 1000)]), "Нет квитанций, привязанных к карточке"),
    h("p", {class: "muted"}, "Владение карточкой и паузы между ходами работой не считаются. " + REPORTED + " Кэш уже входит во вход. "
      + "Показаны только запросы с записанной связью с карточкой."),
  ];
}

export function taskAccounting({room, task_id: id}) {
  const body = h("div", {});
  let run = 0;
  async function load() {
    const mine = ++run;
    if (!details.open) return;
    body.replaceChildren(h("p", {class: "muted", role: "status"}, "Считаем по записям…"));
    try {
      const data = await api("office/accounting/card?" + new URLSearchParams({room, task_id: id}));
      if (mine === run) body.replaceChildren(...content(data).filter(Boolean));
    } catch (failure) {
      if (mine !== run) return;
      body.replaceChildren(h("p", {role: "status"}, failure.message),
        h("button", {type: "button", class: "ghost", onclick: load}, "Повторить"));
    }
  }
  const details = h("details", {"data-key": "accounting", "data-local": JSON.stringify([room, id]), ontoggle: load},
    h("summary", {}, "План и факт: время и токены"), body);
  return details;
}
