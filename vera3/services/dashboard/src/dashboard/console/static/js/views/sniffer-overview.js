/** Request and client records returned by the Sniffer owner service. */
import { box, button, h } from "../kit.js";
import { at, count, heading, href, link, list, ms, note, table, tiles, usd, yes } from "./sniffer-kit.js";

const STAGES = { intake_ms: "Принятие", plan_ms: "План поиска", search_ms: "Поиск", guard_ms: "Проверка" };
const REQUEST_STATUS = { running: "В работе", completed: "Готово", done: "Готово", failed: "Ошибка" };
const status = request => REQUEST_STATUS[request?.status] ?? request?.status;
const title = user => user?.username ? "@" + user.username : user?.tg_user_id;

export function snifferChainState(chain) {
  return {
    missing: "Цепочка Sniffer ещё не создана",
    unavailable: "Связь с Брокером недоступна",
    configured: chain.active === false ? "Цепочка выключена" : chain.active === true ? "Цепочка активна" : "Цепочка настроена",
  }[chain.status] ?? "Проверяем цепочку Брокера…";
}

export function chainCard(chain, open) {
  const configured = chain.status === "configured";
  return box("sn-chain",
    box("sn-chain-state", h("strong", {}, snifferChainState(chain)),
      chain.name ? note(chain.name) : null,
      chain.jobs_24h == null ? null : note("Заданий за 24 ч · " + count(chain.jobs_24h)),
      configured ? note(chain.last_served_model ? "Подтверждённая модель · " + chain.last_served_model :
        "Брокер пока не подтвердил модель") : null),
    configured ? button("Открыть в Брокере", () => open("queues", { name: chain.name }), "plain") : null);
}

export function overview(data, filters) {
  const stats = data.stats ?? {};
  const totals = data.request_totals ?? {};
  const costs = data.cost_totals ?? {};
  const users = new Map(list(data.users).map(user => [String(user.id), user]));
  const session = data.session;
  return [
    tiles([
      ["Клиентов", count(stats.users)], ["Запросов", count(totals.requests)], ["Ошибок", count(totals.failed)],
      ["Запасной план", totals.fallbacks == null || totals.requests == null ? "—" :
        count(totals.requests ? 100 * totals.fallbacks / totals.requests : 0) + "%"],
      ["Среднее время", ms(totals.avg_duration_ms)], ["Активных чатов", count(stats.chats_active) + " / " + count(stats.chats)],
      ["Сообщений", count(stats.raw_messages)], ["Свежих объявлений", count(stats.listings_fresh) + " / " + count(stats.listings)],
      ["Вызовов модели", count(costs.calls)], ["Расходы", usd(costs.cost_usd)],
    ]),
    box("sn-strip", h("span", {}, session?.is_active ? "Telegram подключён" :
      session ? "Сессия Telegram требует внимания" : "Сессии Telegram пока нет"),
      h("a", { href: href("session") }, "Открыть сессию")),
    heading("Запросы", table("Запросы", ["№", "Начат", "Клиент", "Запрос", "Статус", "Найдено", "Запасной план", "Время", "Токены", "Расход"],
      list(data.requests), ({ request, tokens, cost_usd }) => [
        link("request", request.id), at(request.started_at), link("user", request.user_id, title(users.get(String(request.user_id)))),
        request.raw_query, status(request), count(request.result_count), yes(request.plan_fallback),
        ms(request.duration_ms), count(tokens), usd(cost_usd),
      ], { state: filters("requests"), search: row => [row.request.id, row.request.raw_query,
        title(users.get(String(row.request.user_id)))], status: row => status(row.request) })),
    heading("Клиенты", table("Клиенты", ["Клиент", "Telegram ID", "Язык", "Запросов", "С нами с", "Заблокирован"],
      list(data.users), user => [link("user", user.id, title(user)), user.tg_user_id, user.lang,
        count(data.requests_by_user?.[user.id]), at(user.created_at), yes(user.is_blocked)],
      { state: filters("clients"), search: user => [user.id, user.tg_user_id, user.username] })),
  ];
}

function dialogue(messages) {
  return heading("Переписка", table("Переписка", ["Когда", "Кто", "Сообщение"],
    list(messages), row => [at(row.created_at), row.direction === "in" ? "Клиент" : "Бот", row.text]));
}

export function requestDetail(item) {
  const request = item.row.request;
  const stages = Object.entries(request.stages ?? {});
  const ordered = Object.keys(STAGES);
  const order = name => ordered.includes(name) ? ordered.indexOf(name) : ordered.length;
  stages.sort(([left], [right]) => order(left) - order(right) || left.localeCompare(right));
  return [
    heading("Запрос №" + request.id, h("p", { class: "sn-message" }, request.raw_query),
      request.error ? note(request.error, "sn-error") : null,
      tiles([["Статус", status(request)], ["Найдено", count(request.result_count)], ["Время", ms(request.duration_ms)],
        ["Токены", count(item.row.tokens)], ["Расход", usd(item.row.cost_usd)],
        ["Начало", at(request.started_at)], ["Завершён", at(request.finished_at)]]),
      item.user ? link("user", item.user.id, "Клиент " + title(item.user)) : null),
    heading("Время по этапам", table("Время по этапам", ["Этап", "Время"], stages, ([name, value]) => [STAGES[name] ?? name, ms(value)])),
    heading("Вызовы модели", table("Вызовы модели", ["Когда", "Возможность", "Провайдер", "Модель", "Вход", "Выход", "Расход", "ID Брокера"],
      list(item.calls), call => [at(call.created_at), call.capability, call.provider, call.model, count(call.tokens_in),
        count(call.tokens_out), usd(call.cost_usd), call.broker_request_id])),
    dialogue(item.dialog),
  ];
}

export function userDetail(item) {
  const user = item.user;
  return [heading("Клиент " + title(user), tiles([["Telegram ID", String(user.tg_user_id)], ["Язык", user.lang],
    ["Заблокирован", yes(user.is_blocked)], ["Первый визит", at(user.created_at)]])), dialogue(item.dialog)];
}
