/** Экран «Агенты»: подписи и расчёты без DOM. */
import { duration, parseUtc, when } from "../format.js";
import { confirmedExecutors, connectedSession, linkedExecutors } from "../shell/accounts.js";
import { actorName } from "../ui.js";
import { accountView } from "./agent-accounts.js";
import { presenceDeadline } from "./agent-presence.js";

export const MODE = { legacy:"Прежний разбор", live:"Рабочий режим", off:"Выключен",
  paused:"На паузе" };
export const SOURCE = { get_usage: "Использовано по данным подписки", mixed: "Разные источники лимитов", broker_spend: "Использовано по замеру Брокера", unknown: "источник неизвестен",
  broker_unread: "Лимиты неизвестны: Брокер ещё не получил свежий замер", broker_no_data: "Лимиты неизвестны: провайдер не сообщил ни одного окна",
  broker_login: "Лимиты неизвестны: вход в подписку на сервере не подтверждён" };
export const ROUTE_PROBLEM = {
  queues_off: "Очереди Брокера выключены",
  queue_inactive: "У очереди нет активной версии",
  subscription_required: "В очереди нет подписочного маршрута",
  subscription_project_not_allowed: "Проекту пока недоступна подписка",
  subscription_not_configured: "Подписочный маршрут не настроен",
  project_denied: "Брокер отказал проекту в доступе к маршруту",
  preflight_unavailable: "Проверка маршрута Брокера недоступна",
  queue_unready: "Готовность маршрута не подтверждена",
  queue_disabled: "Автоматический разбор Входящих выключен",
  dispatcher_pulse_lost: "Серверный диспетчер не отвечает, работает запасной разбор",
};

const age = (iso, now) => (iso ? Math.max(0, (now - parseUtc(iso)) / 1000) : null);
export const ago = (iso, now) => (iso ? duration(age(iso, now)) + " назад" : "нет отчёта");

export function brokerChain(queues, name) {
  if (!Array.isArray(queues)) return null;
  const route = queues.find(q => q.name === name);
  if (!route || route.active_version == null || !Array.isArray(route.versions)) return null;
  const active = route.versions.find(v => v.version === route.active_version);
  if (!Array.isArray(active?.steps)) return null;
  return active.steps.filter(s => typeof s?.provider === "string").map(s =>
    [s.provider, s.model, s.tier === "free" ? "free" : s.tier === "paid" ? "paid" : ""].filter(Boolean).join(" · "));
}

// Модель ступени — это запрос. Ответившей считается только подтверждённая провайдером.
// Имя с поставщиком и без него — одна модель; у двух полных имён сверяется и поставщик.
function sameModel(asked, served) {
  const a = asked.toLowerCase(), b = served.toLowerCase();
  return a === b || a.endsWith("/" + b) || b.endsWith("/" + a);
}
export function modelEvidence(d, time = "") {
  if (!d.model_served) {
    return d.model ? ["Запрошенная модель", `${d.model}${time} · провайдер не подтвердил модель ответа`] : null;
  }
  const asked = d.model && !sameModel(d.model, d.model_served) ? ` · запрошена ${d.model}` : "";
  return ["Модель ответа", d.model_served + time + asked];
}

const BACKLOG_WHY = {new:"ещё не разбирались", error:"повтор после сбоя", retry_later:"пауза после сбоев", changed:"изменились данные",
  explained:"появилось объяснение", undone:"вы отменили запись", owner_rule:"новое правило", receipt:"подтверждён чек", document:"новый документ", rules:"сменились правила"};
const BACKLOG_RESULT = {reviewed:"разобрано моделью", undone:"спрошены после отмены", by_code:"объяснены кодом", known_group:"по известной группе", group_answer:"предложены по вашему ответу", no_data:"нет данных для вывода", explained:"объяснены",
  unchanged:"без изменений", pending:"ждут ответа модели", wait:"отложены до следующего прохода", failed:"сбой"};
const EVENT_LEFT_WHY = {unreviewed:"ещё не разобраны", changed:"решение устарело", media_pending:"ждут распознавания",
  project_route_pending:"ответ получен, определяется проект",
  closed_question_pending:"вопрос завершён, ждёт итог финансового разбора",
  question_mismatch:"решение и вопрос не совпадают", question_unavailable:"вопрос недоступен во Входящих"};
const REVIEWER_OUTCOME = {pending:"ждёт проверки", verified_no_operation:"нет операции (подтверждено)",
  verified_already_recorded:"уже учтено (подтверждено)", candidate:"кандидат, не подтверждён",
  unresolved:"не хватает доказательства", denied:"нет доступа", stale:"проверка устарела"};
const counts = (names, values) => Object.entries(values || {}).map(([k, n]) => `${names[k] || k}: ${n}`).join(", ");

export function backlogFacts(b) {
  const failure = b?.failed_at ? [["Сбой очереди", `${when(b.failed_at)} · ${b.error_kind}`]] : [];
  if (!b?.at) return failure;
  const eventReasons = counts(EVENT_LEFT_WHY, b.events?.left_reasons);
  return [["Объяснено операций", `${b.done} из ${b.total}`],
    ["Проверено, объяснения нет", b.asked == null ? String(b.unknown ?? 0)
      : `${b.unknown} · ждут вашего ответа: ${b.asked} · вы решили не отвечать: ${b.unknown - b.asked}`],
    ["Осталось", b.left ? `${b.left} · ${counts(BACKLOG_WHY, b.reasons)}` : "0"],
    ["Последний проход очереди", `${when(b.at)} · ${counts(BACKLOG_RESULT, b.result) || "нечего разбирать"}`],
    ...(b.events?.total ? [["Финансовые события", `решено ${b.events.done} из ${b.events.total} · ждут ответа во Входящих ${b.events.waiting_owner} · осталось ${b.events.left}${eventReasons ? ` (${eventReasons})` : ""}`]] : []),
    ...(Object.keys(b.events?.reviewer_outcomes || {}).length ? [["Сверка DOT/Duet", counts(REVIEWER_OUTCOME, b.events.reviewer_outcomes)]] : []),
    ...(b.events?.closed_reports ? [["Вопросы закрыты как отчёты проекта", String(b.events.closed_reports)]] : []),
    ...(b.events?.no_operation ? [["Нет связанной операции, вопрос не задан", `${b.events.no_operation} · из них закрыто старых вопросов ${b.events.closed_no_operation}`]] : []),
    ...(b.events?.waiting_recognition ? [["Фото сотрудников ждут распознавания", String(b.events.waiting_recognition)]] : []),
    ...(b.events?.unread_media ? [["Фото сотрудников не распознаны", String(b.events.unread_media)]] : []),
    ["Версия правил", b.rules_version],
    ...failure];
}

export function roster({accounts, people, generated_at, pulseReceivedAt}) {
  // Recent Room activity alone does not prove that the session still owns a live instance.
  const current = confirmedExecutors(people);
  const byReference = linkedExecutors(current);
  const registered = new Set(accounts.flatMap(account => account.sessions.map(s => s.reference)));
  const activeWork = brief => {
    const deadline = presenceDeadline(brief?.lease_until, generated_at, pulseReceivedAt);
    return deadline != null && deadline > performance.now() ? {...brief, deadline} : null;
  };
  const agents = accounts.map(accountView).flatMap(account => account.sessions.filter(connectedSession).map(s => {
    const person = byReference.get(s.reference);
    const cards = person?.tasks?.length || (!s.stale && s.cards_in_work) || 0;
    const status = cards > 0 ? "busy" : s.status;
    return { ...s, account, label: person?.name || s.label, work: person?.tasks, actor: person, registration: s.reference,
      currentTask:activeWork(s.current_task),
      cards_in_work: cards, status,
      room_at: person?.last_seen_at };
  }));
  const roomOnly = current.filter(p => !registered.has(p.registration_reference) &&
    byReference.get(p.registration_reference) === p);
  return [...agents, ...roomOnly.map(p => ({
    reference:p.registration_reference, registration:p.registration_reference, label:p.name || actorName(p),
    session_name:p.session,
    machine: p.machine, runtime: p.runtime, alive: p.online, presence:"working", status: p.state === "busy" ? "busy" : "instance_only",
    work: p.tasks, cards_in_work: p.tasks?.length, room_at: p.last_seen_at, actor: p,
    currentTask:activeWork(p.tasks?.find(t=>t.brief)?.brief),
  }))].sort((a, b) => a.label.localeCompare(b.label, "ru"));
}

// Учётка брокера — короткое имя, не email: подписывается отдельно, email не подставляется.
export const accountTitle = g => [g?.label, g?.provider, g?.broker_account && "Брокер · " + g.broker_account, g?.plan]
  .filter(Boolean).join(" · ");
