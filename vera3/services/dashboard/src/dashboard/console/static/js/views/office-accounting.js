/** Закрытые карточки на дашборде: план против работы, доли срока и токены. Читается по раскрытию. */
import { api, box, button, h, label, number, select, sub, table } from "../kit.js";
import { hoursLabel, spell } from "../format.js";
import { REPORTED, STAGES, TOKEN_HEADS, account, billing, model, partsTable, signed, time, tokenCells, total } from "./accounting-parts.js";

const METRICS = {
  term: ["Полный срок", time], work: ["Подтверждённая работа", time],
  deviation: ["Работа против плана", (value) => value == null ? "нет данных" : signed(value)],
  tokens: ["Токены", (value) => value == null ? "нет данных" : number(value)],
};

function filter(name, current, options, onpick) {
  // Выбранное значение остаётся в списке, даже если в новом периоде таких карточек нет.
  const known = current && !options.some(([id]) => id === current) ? [...options, [current, STAGES[current] ?? current]] : options;
  const control = select([["", "Все"], ...known], current);
  control.onchange = () => onpick(control.value);
  return label(name, control);
}

/** По скольким карточкам посчитаны p50 и p95. Неполный охват не округляется ни до нуля, ни до ста процентов. */
function measured({known, total: all}) {
  if (!known) return `нет данных, 0 из ${number(all)}`;
  if (known === all) return `${number(known)} из ${number(all)} · 100 %`;
  const share = Math.min(99, Math.max(1, Math.round(known / all * 100)));
  return `${number(known)} из ${number(all)} · ${share} %, неполных ${number(all - known)}`;
}

function deviation(row) {
  return [h("a", {href: `#task:${row.room}:${row.task_id}`}, row.task_id), row.project, hoursLabel(row.plan_hours), spell(row.work_seconds), signed(row.deviation_seconds)];
}

function content(data) {
  const {tokens, work} = data;
  const hidden = data.personal ? ` Личные карточки сюда не входят, их за период: ${number(data.personal)}.` : "";
  if (!data.cards) return [h("p", {class: "od-empty"}, "Нет закрытых карточек с такими условиями." + hidden)];
  const noReceipts = "Нет привязанных квитанций";
  const spent = (rows, name) => table(name[0], [name[1], ...TOKEN_HEADS], rows.map((row) => [name[2](row), ...tokenCells(row)]), noReceipts);
  return [
    h("p", {class: "od-meta"}, `Закрыто карточек: ${number(data.cards)}. С оценкой: ${number(data.planned)}`
      + (data.planned_late ? `, из них оценка дана после начала: ${number(data.planned_late)}` : "")
      + (data.truncated ? ". Карточек больше, показаны последние." : ".") + hidden),
    box("od-measured", table("Сводка закрытых карточек", ["Показатель", "Обычно (p50)", "Почти всегда не больше (p95)", "Есть данные"],
      data.metrics.map((m) => [METRICS[m.id][0], METRICS[m.id][1](m.p50), METRICS[m.id][1](m.p95), measured(m)]))),
    h("h3", {}, "Из чего сложился срок"),
    partsTable("Доли срока закрытых карточек", data.parts, (part) => part.share),
    work.agents.length ? table("Подтверждённая работа по исполнителям", ["Исполнитель", "Работа"],
      work.agents.map((row) => [row.agent, (work.partial_cards ? "не меньше " : "") + spell(row.seconds)])) : null,
    h("h3", {}, "Токены: " + (tokens.total == null ? "нет данных" : total({...tokens, partial: tokens.partial_cards}))),
    tokens.uncertain_cards ? h("p", {class: "od-meta"}, `Карточек, где токены могли частично попасть и в соседнюю: ${number(tokens.uncertain_cards)}.`) : null,
    spent(tokens.stages, ["Токены по этапам", "Этап", (row) => STAGES[row.stage]]),
    spent(tokens.billing, ["Токены по тарифам", "Тариф", billing]),
    table("Токены по агентам", ["Агент", "Модель", "Аккаунт", "Тариф", ...TOKEN_HEADS],
      tokens.models.map((row) => [row.agent, model(row), account(row), billing(row), ...tokenCells(row)]), noReceipts),
    h("h3", {}, "Самые большие отклонения от плана"),
    table("Отклонения от плана", ["Карточка", "Проект", "План", "Работа", "Разница"],
      data.deviations.map((row) => deviation({...row, room: data.room})), "Нет карточек, где известны и план, и вся работа"),
    h("p", {class: "od-footnote"}, "Работа считается только по записанным началу и концу запуска. " + REPORTED + " Карточка, где отмечено не всё время у исполнителя, "
      + "в сравнение не входит. Время сессии сразу по нескольким карточкам в итоге исполнителя считается один раз. Фильтр по агенту и этапу "
      + "сужает работу и токены, срок и план остаются у карточки целиком."),
  ];
}

/** `period` читается в момент запроса: его выбирают кнопками дашборда. */
export function accountingSection(period) {
  const chosen = {agent: "", stage: "", project: ""};
  const body = box("od-body");
  let run = 0;
  async function load() {
    const mine = ++run;
    if (!details.open) return;
    body.replaceChildren(h("p", {class: "od-meta", role: "status"}, "Считаем по записям…"));
    const query = new URLSearchParams({period: period()});
    for (const [name, value] of Object.entries(chosen)) if (value) query.set(name, value);
    try {
      const data = await api("office/accounting?" + query);
      if (mine !== run) return;
      const pick = (name) => (value) => { chosen[name] = value; load(); };
      const same = (names) => names.map((name) => [name, name]);
      body.replaceChildren(box("od-controls",
        filter("Агент", chosen.agent, same(data.filters.agents), pick("agent")),
        filter("Этап", chosen.stage, data.filters.stages.map((id) => [id, STAGES[id]]), pick("stage")),
        filter("Проект", chosen.project, same(data.filters.projects), pick("project"))), ...content(data).filter(Boolean));
    } catch (failure) {
      if (mine === run) body.replaceChildren(h("p", {role: "status"}, failure.message), button("Повторить", load));
    }
  }
  const details = h("details", {class: "od-card od-accounting", ontoggle: load},
    h("summary", {}, "План и факт закрытых карточек"), sub("Срок, работа, ожидание, CI и токены за выбранный период"), body);
  return { node: details, load };
}
