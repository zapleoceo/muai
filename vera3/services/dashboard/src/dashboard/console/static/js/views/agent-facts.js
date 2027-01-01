/** Сводка выбранного сотрудника из уже прочитанных данных Офиса и журнала. */
import { h } from "../dom.js";
import { utcMs, when } from "../format.js";
import { linkedExecutors } from "../shell/accounts.js";
import { officeDesks } from "../shell/virtual-office-desks.js";
import { profileId } from "./agents-participants.js";

const HOUR = 3600000, STEP = HOUR / 12;
const clock = new Intl.DateTimeFormat("ru", {hour:"2-digit", minute:"2-digit"});
const note = text => h("small", {}, text);
const list = items => Array.isArray(items) ? items : [];
const count = (rows, kind) => rows.filter(row => row.kind === kind).length;
const outcome = job => {
  const at = job?.completed_at ?? job?.at;
  const result = {done:"готово", error:"ошибка", cancelled:"отменено"}[job?.status];
  return result && utcMs(at) !== null ? note(when(at) + " · " + job.action + " · " + result) : null;
};
const values = rows => h("dl", {}, ...rows.map(([label, n]) =>
  h("div", {}, h("dt", {}, label), h("dd", {}, n == null ? "—" : String(n)))));

/** Событие не подтверждает пяти минут работы. Столбец показывает только число записей за интервал. */
function history(rows, end, requests) {
  const until = utcMs(end);
  if (until === null || !Array.isArray(rows)) return null;
  const bins = Array(12).fill(0);
  const points = rows.filter(row => {
    const at = utcMs(row.at);
    return at !== null && at <= until && at >= until - HOUR;
  }).sort((a,b) => utcMs(b.at) - utcMs(a.at)).slice(0,40);
  for (const row of points) {
    const at = utcMs(row.at);
    bins[Math.min(11, Math.floor((at - until + HOUR)/STEP))]++;
  }
  if (!points.length) return note("За последний час в журнале нет записей.");
  const max = Math.max(...bins), tick = n => clock.format(until - HOUR + n * STEP);
  const caption = requests
    ? "Ответов " + count(points,"done") + " · ошибок " + count(points,"error")
    : "Действий " + points.length + " · закрытий " + count(points,"done");
  return h("figure", {},
    h("figcaption", {}, h("span", {}, caption), h("span", {}, tick(0) + " – " + tick(12))),
    h("div", {class:"af-plot", role:"img", "aria-label":caption + " за час по пятиминуткам"},
      ...bins.map((n,i) => h("span", {title:tick(i) + " – " + tick(i+1) + " · " + n},
        n > 0 && h("i", {style:"height:" + (100*n/max) + "%"})))),
    note("За час · до 40 последних " + (requests ? "квитанций" : "действий") + " · шаг 5 мин"));
}

/** Одна карточка может быть назначена и уже взята. Резерв ещё не начат. */
function workload(people) {
  const seen = new Set();
  return values([["В работе", "tasks"], ["В резерве", "reserved"], ["Назначено", "assigned"]].map(([label, key]) => {
    const before = seen.size;
    for (const person of people) for (const card of list(person[key])) {
      if (card.room && card.task_id) seen.add(JSON.stringify([card.room, card.task_id]));
    }
    return [label, seen.size - before];
  }));
}

function sessionFacts(actor, data) {
  if (!data.freshRoom) return [note("Нет свежих данных Офиса.")];
  const ref = actor.registration?.reference ?? actor.person?.reference;
  const record = actor.registration ?? list(data.registrations).find(r => r.reference === ref);
  const executor = ref ? linkedExecutors(data.people).get(ref) : actor.person;
  const active = Array.isArray(executor?.tasks);
  return [active ? workload([executor]) : note("Нет подтверждённой связи с карточками."),
    record?.alive && history(record.activity, data.officeAt, false),
    data.reserve_percent != null && note("Новые задачи не выдаются при остатке лимита меньше " + data.reserve_percent +
      " %. Порог общий для всех агентов.")];
}

function teamFacts(actor, data) {
  const sessions = list(actor.children).map(entry => entry.person).filter(p => p?.alive);
  if (!data.freshRoom || !sessions.length) return [note("Нет свежих данных о работе группы.")];
  const linked = linkedExecutors(data.people);
  const known = sessions.map(s => linked.get(s.reference)).filter(Boolean);
  return [values([["Работают", countState("working")], ["Свободны", countState("free")],
    ["Без сигнала", sessions.length - countState("working") - countState("free")]]),
    known.length > 0 && workload(known),
    known.length < sessions.length && note("Карточки видны только для подтверждённых сессий.")];

  function countState(state) { return sessions.filter(s => s.presence === state).length; }
}

function roleFacts(role, data) {
  const {runtime, generated_at} = data.freshActivity ?? {};
  const {roles, complete} = officeDesks({activity:{runtime, generated_at}}, Date.now());
  const desk = roles.find(row => row.id === role);
  const receipts = list(data.roleActivity).find(r => r.role === role);
  const direct = data.freshRoom && Array.isArray(data.roleActivity);
  const amount = n => complete ? n : n ? "≥ " + n : null;
  const current = desk && (complete && desk.tracked || desk.running.length || desk.queued.length);
  return [
    current ? values([["В работе", amount(desk.running.length)], ["В очереди", amount(desk.queued.length)]])
      : note("Текущая нагрузка неизвестна."),
    desk?.action && note(desk.action),
    !desk?.action && outcome(desk?.last),
    role === "editor" && note("Редактура внутри чужого запроса учитывается у автора. За час показаны только прямые вызовы Адвоката."),
    direct && history(receipts?.activity ?? [], data.officeAt, true),
  ];
}

function serviceFacts(actor, data) {
  const profile = actor.profile ?? list(data.profiles).find(p => profileId(p.agent_def_id) === actor.id);
  const service = actor.service;
  const tool = profile?.agent_def_id ?? (service && (!service.project || service.project === "vera") && service.id);
  const {runtime, generated_at} = data.freshActivity ?? {};
  if (!runtime?.available || !Array.isArray(runtime.jobs) ||
      generated_at && Math.abs(Date.now() - (utcMs(generated_at) ?? -Infinity)) > 120_000)
    return [note("Нет свежих данных о нагрузке.")];
  const jobs = runtime.jobs.filter(job => tool && job?.id && job.agent === tool &&
    (!profile || job.role === "analyst" && tool !== "studio"));
  if (!jobs.length) return [note("В журнале нет отдельных записей этого участника.")];
  const unique = [...new Map(jobs.map(job => [job.id, job])).values()];
  const live = status => {
    const n = unique.filter(job => job.status === status).length;
    return runtime.complete ? n : n ? "≥ " + n : null;
  };
  const finished = unique.filter(job => ["done","error","cancelled"].includes(job.status))
    .sort((a,b) => utcMs(b.completed_at) - utcMs(a.completed_at))[0];
  return [values([["В работе", live("running")], ["В очереди", live("pending")]]), outcome(finished)];
}

function summary(actor, data) {
  if (actor.registration || actor.person) return sessionFacts(actor, data);
  if (actor.kind === "coordinator") {
    const log = data.freshActivity?.handoffs;
    if (!Array.isArray(log)) return [note("Нет свежих данных о передачах в Офисе.")];
    const moves = (...kinds) => new Set(log.filter(e => e.offer_id && kinds.includes(e.kind))
      .map(e => JSON.stringify([e.room,e.task_id,e.offer_id]))).size;
    return [values([["Предложено",moves("offer_sent","handoff_offer")],
      ["Принято",moves("offer_accepted","handoff_accept")]]), note("По журналу передач всего Офиса за час.")];
  }
  if (actor.kind === "dispatcher") {
    const d = data.dispatcher;
    if (!d?.available) return [note("Статистика диспетчера недоступна.")];
    return [values([["В очереди", d.queue], ["В срок", d.within], ["Всего", d.total]]),
      d.window_h && note("Разбор входящих за " + d.window_h + " ч" + (d.target_s ? " · цель " + d.target_s + " с" : ""))];
  }
  if (actor.kind === "group" && actor.children?.some(a => a.person)) return teamFacts(actor, data);
  if (actor.role) return roleFacts(actor.role.id, data);
  return serviceFacts(actor, data);
}

export function agentFacts(actor, data, open) {
  if (!actor) return null;
  const dispatch = actor.kind === "dispatcher";
  return h("section", {class:"af-summary", "data-key":"facts:" + actor.id, "aria-label":"Работа и результаты"},
    h("div", {class:"af-heading"}, h("h3", {}, "Работа и результаты"),
      h("button", {type:"button", class:"text", onclick:() => open(dispatch ? "sla" : "agent-usage")},
        dispatch ? "Сроки обработки" : "Расходы всех агентов")),
    ...summary(actor, data));
}
