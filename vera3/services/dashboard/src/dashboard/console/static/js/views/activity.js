/** Витрина активности. Окна не задают TTL готовности, доступа или аренды. */
import { ARCHIVE_DAYS, UNKNOWN_FAMILY, archived, details, groupAccounts, utc } from "./agent-data.js";
import { agentName, executorName } from "../ui.js";
import { PRESENCE, presenceWord } from "./agent-presence.js";
import { passport, placement, quotaReport, registrationPassport } from "./executors.js";
import { box, button, empty, face, h, icon, span, stamp, sub } from "../kit.js";

function roster(sessions, registrations, now) {
  const registry = new Map(registrations.map(r => [r.reference, r]));
  const linked = new Set();
  const groups = { live: [], offline: [], unknown: [] };
  function add(session, reg) {
    const marks = [session?.last_seen_at, reg?.last_seen_at].filter(t => utc(t) <= now);
    const last = marks.sort((a, b) => utc(b) - utc(a))[0];
    const state = (reg ? reg.alive !== false : session.online) ? "live" : reg?.presence === "unknown" ? "unknown" : "offline";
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
  return box("ag-limit", box("ag-limit-head", span(label), h("b", {}, sample ? pct + "%" : "Нет замера")),
    sample ? h("meter", { min: 0, max: 100, low: 15, optimum: 100, value: pct, "data-low": pct < 15, "aria-label": label + " · остаток" })
      : span("", "ag-unknown"),
    sample && sub("Сброс " + stamp(sample.resets_at)));
}

function agentCard(ctx, row) {
  const { session, reg, state, last } = row;
  const name = session ? executorName(session) : reg.label;
  const principal = agentName(session?.agent || reg.principal);
  const tasks = session?.tasks || [];
  const report = quotaReport(reg);
  const stateName = presenceWord(reg || { presence: state === "offline" ? "offline" : tasks.length ? "working" : "free" });
  const open = () => session ? passport(ctx, session, reg, stateName) : registrationPassport(reg);
  // В реестре подтверждается учётка подключения, но нет данных о тарифе.
  // Не подставлять runtime или провайдера вместо ответа модели конкретного запуска.
  const { model, served } = details(reg || session);
  const where = placement(reg || session);
  // Пустые поля не выводятся. Нехватка данных описывается одной строкой у группы.
  const spec = [
    where !== "Не указано" && ["Устройство", where],
    model && ["Модель", model],
    served && ["Ответила фактически", served, model && served !== model],
  ].filter(Boolean);
  return h("article", { class: "ag-card", "data-pulse": state,
    "data-key": session ? JSON.stringify([session.agent, session.session]) : reg.reference },
    h("button", { class: "ag-card-head", type: "button", onclick: open, "data-agent": session?.agent,
      "data-session": session ? session.session || "" : null, "data-registration": reg?.reference },
      face(name), box("ag-name", h("b", {}, name), sub([principal, reg?.runtime || session?.runtime,
        reg?.account && "учётка подтверждена"].filter(Boolean).join(" · "))),
      span(stateName, "ag-presence"), icon("next", 15)),
    box("ag-reading", icon("clock", 14), last ? "Последняя отметка · " + stamp(last) : "Нет отметки"),
    spec.length > 0 && h("dl", { class: "ag-spec" }, ...spec.map(([key, value, changed]) =>
      box("", h("dt", {}, key), h("dd", { class: changed ? "ag-changed" : "" }, value)))),
    report && sub("Самоотчёт о квоте · " + report),
    tasks.length ? button(box("ag-name", sub(tasks.length > 1 ? "В работе · " + tasks.length : "Текущая задача"),
      h("b", {}, tasks[0].title || tasks[0].task_id)),
      () => tasks.length > 1 ? open() : ctx.task(tasks[0].room, tasks[0].task_id), "ag-task", "tasks") :
      box("ag-task ag-idle", icon("tasks", 16), "Нет текущей задачи"));
}

function groupNote(group, family) {
  const silent = group.members.filter(row => !details(row.reg || row.session).model).length;
  return [
    !group.name && "Подписка не подтверждена: остаток лимитов не измеряется.",
    family !== UNKNOWN_FAMILY && silent > 0 && "Модель не сообщена · " + silent + " из " + group.members.length + ".",
  ].filter(Boolean).join(" ");
}

function accountBlock(ctx, group, family) {
  const note = groupNote(group, family);
  return h("section", { class: "ag-account" },
    group.name && box("ag-account-line", box("ag-account-name", icon("links", 17),
      box("copy", sub("Аккаунт подписки"), h("b", {}, group.name)),
      group.low && span("Менее 15%", "ag-changed")),
    group.window || group.week ? box("ag-balance", limitRow("Остаток · 5 ч", group.window), limitRow("Неделя", group.week))
      : sub("Остаток лимитов ещё не измерялся.")),
    note && box("ag-account-line ag-note", sub(note)),
    box("ag-cards", ...group.members.map(row => agentCard(ctx, row))));
}

function archiveToggle(ctx, hidden) {
  if (!hidden) return null;
  return box("ag-rule", icon("clock", 17), span((ctx.showArchive ? "Показан архив · " : "Скрыто в архиве · ") + hidden +
    ". Тестовые регистрации и записи без отметок дольше " + ARCHIVE_DAYS + " дней. Данные не удаляются."),
  button(ctx.showArchive ? "Скрыть архив" : "Показать архив", () => {
    ctx.showArchive = !ctx.showArchive;
    ctx.refresh("team", true, null, true);
  }, "text"));
}

export function activity(ctx, office, sessions, disconnected) {
  const now = utc(office.generated_at);
  const all = roster(sessions, office.registrations || [], now);
  const stale = row => row.reg?.archived || archived(row.reg ? row.reg.raw_label || row.reg.label : row.session?.session, row.last, now);
  const { live, offline, unknown } = Object.fromEntries(Object.entries(all).map(([k, list]) =>
    [k, ctx.showArchive ? list : list.filter(row => !stale(row))]));
  const shown = disconnected ? [...all.offline, ...all.unknown] : all.live;
  const hidden = shown.filter(stale).length;
  const { low, measured } = groupAccounts(live, now);
  const lists = disconnected ? [[PRESENCE.offline, offline], [PRESENCE.unknown, unknown]] : [["", live]];
  const away = (word, list) => button(word + " · " + list.length, () => ctx.open("team", "disconnected"), "text");
  return box("stack ag-activity",
    box("ag-pulse-line", span("На связи · " + live.length, "ag-online"),
      away(PRESENCE.offline, offline), unknown.length > 0 && away(PRESENCE.unknown, unknown),
      !disconnected && measured > 0 && span("Лимит меньше 15% · " + low, low ? "ag-changed" : "")),
    archiveToggle(ctx, hidden),
    ...lists.filter(([, rows]) => rows.length).map(([word, rows]) =>
      h("section", { class: "stack", "data-key": word || "live", "aria-label": word || null }, word && h("h2", {}, word),
        ...Array.from(groupAccounts(rows, now).families, ([family, groups]) =>
          h("section", { class: "ag-family", "data-key": family }, h("h2", {}, family),
            ...Array.from(groups.values(), group => accountBlock(ctx, group, family)))))),
    lists.every(([, rows]) => !rows.length) && empty(disconnected ? (hidden ? "Все отключившиеся — в архиве." : "Отключившихся нет") : "Сейчас нет активных сессий."));
}
