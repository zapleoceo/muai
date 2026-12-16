/** Витрина активности. Окна не задают TTL готовности, доступа или аренды. */
import { details, groupAccounts, utc } from "./agent-data.js";
import { agentName } from "../js/ui.js";
import { passport, placement, quotaReport, registrationPassport } from "../js/views/executors.js";
import { box, button, empty, face, h, icon, span, stamp, sub } from "./ui.js";

const PULSE_SEC = 30, LOST_MIN = 2, OFF_MIN = 5;
const noData = "Нет данных";

function roster(sessions, registrations, now) {
  const registry = new Map(registrations.map(r => [r.reference, r]));
  const linked = new Set();
  const groups = { live: [], lost: [], offline: [] };
  function add(session, reg) {
    const marks = [session?.last_seen_at, reg?.last_seen_at].filter(t => utc(t) <= now);
    const last = marks.sort((a, b) => utc(b) - utc(a))[0];
    const age = last ? (now - utc(last)) / 60000 : Infinity;
    const ended = ["offline", "disabled", "sleeping"].includes(reg?.status);
    const state = ended || age >= OFF_MIN ? "offline" : age >= LOST_MIN ? "lost" : "live";
    groups[state].push({ session, reg, state, last });
  }
  // Только подтверждённая сервером привязка действующей аренды к эпохе.
  for (const session of sessions) {
    const reg = registry.get(session.registration_reference);
    if (reg) linked.add(reg.reference);
    add(session, reg);
  }
  for (const reg of registrations) if (!linked.has(reg.reference)) add(null, reg);
  return groups;
}

function limitRow(label, sample) {
  const pct = sample?.remaining_percent;
  return box("ag-limit", box("ag-limit-head", span(label), h("b", {}, sample ? pct + "%" : noData)),
    sample ? h("meter", { min: 0, max: 100, low: 15, optimum: 100, value: pct, "data-low": pct < 15, "aria-label": label + " · остаток" })
      : span("", "ag-unknown"),
    sample && sub("Сброс " + stamp(sample.resets_at)));
}

function agentCard(ctx, row) {
  const { session, reg, state, last } = row;
  const name = session?.session || session?.label || reg.label;
  const principal = agentName(session?.agent || reg.principal);
  const tasks = session?.tasks || [];
  const report = quotaReport(reg);
  const stateName = state === "offline" ? "Вне сети" : state === "lost" ? "Связь потеряна" :
    tasks.length ? "В работе" : "На связи";
  const open = () => session ? passport(ctx, session, reg, stateName) : registrationPassport(reg);
  // В реестре подтверждается учётка подключения, но нет данных о тарифе.
  // Не подставлять runtime или провайдера вместо ответа модели конкретного запуска.
  const { model, served } = details(reg || session);
  return h("article", { class: "ag-card", "data-pulse": state,
    "data-key": session ? JSON.stringify([session.agent, session.session]) : reg.reference },
    h("button", { class: "ag-card-head", type: "button", onclick: open, "data-agent": session?.agent,
      "data-session": session ? session.session || "" : null, "data-registration": reg?.reference },
      face(name), box("ag-name", h("b", {}, name), sub([principal, reg?.runtime || session?.runtime].filter(Boolean).join(" · "))),
      span(stateName, "ag-presence"), icon("next", 15)),
    box("ag-reading", icon("clock", 14), last ? "Последняя отметка · " + stamp(last) : "Нет отметки"),
    h("dl", { class: "ag-spec" }, ...[
      ["Устройство", placement(reg || session)],
      ["Учётка Офиса", reg?.account || noData],
      ["Модель", model || "Модель не сообщена"],
      ["Ответила фактически", served || noData, served && model && served !== model],
    ].map(([key, value, changed]) => box("", h("dt", {}, key),
      h("dd", { class: changed ? "ag-changed" : value === noData ? "ag-na" : "" }, value)))),
    report && sub("Самоотчёт о квоте · " + report),
    tasks.length ? button(box("ag-name", sub(tasks.length > 1 ? "В работе · " + tasks.length : "Текущая задача"),
      h("b", {}, tasks[0].title || tasks[0].task_id)),
      () => tasks.length > 1 ? open() : ctx.task(tasks[0].room, tasks[0].task_id), "ag-task", "tasks") :
      box("ag-task ag-idle", icon("tasks", 16), "Нет текущей задачи"));
}

function accountBlock(ctx, group) {
  return h("section", { class: "ag-account" },
    box("ag-account-line", box("ag-account-name", icon("links", 17),
      box("copy", sub("Аккаунт подписки"), h("b", {}, group.name || "Не подтверждён")),
      group.low && span("Менее 15%", "ag-changed")),
    box("ag-balance", limitRow("Остаток · 5 ч", group.window), limitRow("Неделя", group.week))),
    box("ag-cards", ...group.members.map(row => agentCard(ctx, row))));
}

export function activity(ctx, office, sessions, disconnected) {
  const now = utc(office.generated_at);
  const { live, lost, offline } = roster(sessions, office.registrations || [], now);
  const rows = disconnected ? offline : [...live, ...lost];
  const { families, low, measured } = groupAccounts(rows, now);
  return box("stack ag-activity",
    box("ag-pulse-line", span("На связи · " + live.length, "ag-online"),
      span("Связь потеряна · " + lost.length, lost.length ? "ag-changed" : ""),
      button("Вне сети · " + offline.length, () => ctx.open("team", "disconnected"), "text"),
      !disconnected && span("Лимит меньше 15% · " + (measured ? low : noData), low ? "ag-changed" : "")),
    box("ag-rule", icon("clock", 17), span("Целевой интервал пульса — " + PULSE_SEC + " с. Через " + LOST_MIN +
      " мин без отметки — «Связь потеряна», через " + OFF_MIN + " мин — «Отключились». " +
      "Источник — отметки Офиса. Аренды сохраняются.")),
    ...Array.from(families, ([family, groups]) =>
      h("section", { class: "ag-family", "data-key": family }, h("h2", {}, family),
        ...Array.from(groups.values(), group => accountBlock(ctx, group)))),
    !rows.length && empty(disconnected ? "Отключившихся нет" : "За последние " + OFF_MIN + " мин свежих отметок нет."));
}
