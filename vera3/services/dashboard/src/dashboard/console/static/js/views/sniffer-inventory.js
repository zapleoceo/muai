/** Existing Sniffer tables on one consistent inventory snapshot. */
import { button } from "../kit.js";
import { at, count, disclosure, heading, link, list, note, table, tiles, yes } from "./sniffer-kit.js";

const CANDIDATE = { queued: "В очереди", joined: "Вступили", rejected: "Отказ", failed: "Ошибка" };
const JOIN = { claimed: "Слот занят", joined: "Вступили", flood: "Пауза Telegram", flood_wait: "Пауза Telegram", failed: "Ошибка" };
const DELIVERY = { sent: "Доставлен", failed: "Ошибка", pending: "В очереди", queued: "В очереди" };
const candidateStatus = row => CANDIDATE[row.status] ?? row.status;
const reasonTable = (title, records, filters) => table(title, ["Кандидат", "Причина", "Когда"], records,
  row => [row.key, row.reason, at(row.rejected_at)], {
    state: filters(title), search: row => [row.key, row.reason], status: row => row.reason,
  });

function deliveries(records, filters) {
  return table("Доставка заданий", ["Задание", "Создано", "Клиент", "Запрос", "Сбор", "Попыток",
    "Ошибка", "Доставка", "Повторов", "Отправлен"], records, row => [
    row.task_id, at(row.created_at), row.tg_user_id, link("request", row.request_id), row.task_status,
    [row.attempts, row.max_attempts].join(" / "), row.error_code,
    DELIVERY[row.delivery_status] ?? row.delivery_status ?? (row.reply_queued_at ? "В очереди" : "Ответа нет"),
    row.delivery_attempts, at(row.sent_at),
  ], { state: filters("deliveries"), search: row => [row.task_id, row.tg_user_id, row.request_id],
    status: row => DELIVERY[row.delivery_status] ?? row.delivery_status ?? "Ответа нет" });
}

function rejects(data, filter, retry) {
  const retryRows = list(data.temporary_rejects);
  const offerFor = key => data.retry_offers?.[key];
  const rejectCounts = Object.entries(data.reject_counts ?? {}).sort(([, one], [, two]) => two - one);
  return [
    heading("Повтор отказа",
      note("Попыток сегодня: " + count(data.retries_today)),
      table("Повтор отказа", ["Кандидат", "Причина", "Отказ", "Попыток", "Действие"], retryRows, row => {
        const offer = offerFor(row.key);
        const decision = offer?.decision;
        return [row.key, row.reason, at(row.rejected_at), count(offer?.attempts_used), decision?.code === "ok"
          ? button("Повторить", event => retry(row.key, event.currentTarget), "plain")
          : (decision?.message || "Повтор пока недоступен") + (decision?.available_at ? " · " + at(decision.available_at) : "")];
      }, { state: filter("retry"), search: row => [row.key, row.reason], status: row => row.reason })),
    disclosure("Отказы и журнал повторов",
      table("Причины отказов", ["Причина", "Всего"], rejectCounts, ([reason, total]) => [reason, count(total)]),
      reasonTable("Недавние отказы", list(data.rejects), filter),
      disclosure("Старые неразрешённые · " + count(data.hidden_rejects_count),
        reasonTable("Архив отказов", list(data.hidden_rejects), filter)),
      table("Журнал повторов", ["Попытка", "Кандидат", "Причина", "Создана", "Состояние", "Результат", "Следующая"],
        list(data.retries), record => [record.id, record.reject_key, record.reject_reason, at(record.requested_at),
          record.status, record.outcome, at(record.next_retry_at)], { state: filter("retry-log"),
          search: record => [record.reject_key, record.reject_reason], status: record => record.status })),
  ];
}

export function inventory(data, filter, retry) {
  const stats = data.stats ?? {};
  const limits = data.limits;
  const delivered = list(data.collection_deliveries).filter(row => row.delivery_status === "sent").length;
  const allDeliveries = list(data.collection_deliveries).length;
  const totalRejects = Object.values(data.reject_counts ?? {}).reduce((sum, value) => sum + value, 0);
  return [
    tiles([["Чатов в реестре", count(stats.chats_active) + " / " + count(stats.chats)],
      ["Собрано сообщений", count(stats.raw_messages)], ["Свежих объявлений", count(stats.listings_fresh) + " / " + count(stats.listings)],
      ["Ждут вступления", count(data.candidate_counts?.queued)], ["Отклонено", count(totalRejects)],
      ["Вступлений за сутки", count(limits?.joins_in_window) + " / " + count(data.join_ceiling)],
      ["Следующее вступление", at(limits?.next_allowed_at)], ["Пауза до", at(limits?.blocked_until)],
      ["Отслеживаемые чаты", count(data.tracked_chats) + " / " + count(data.chat_cap)]]),
    stats.chats === 0 ? note("Реестр чатов пуст. Проверьте очередь вступлений.") :
      stats.raw_messages === 0 ? note("Чаты подключены. Сбор сообщений пока не подтверждён.") : null,
    heading("Чаты реестра", table("Чаты реестра", ["Чат", "Название", "Город", "Активен", "Порядок", "Собрано", "Курсор", "Прочитан"],
      list(data.chats), ({ chat, harvested }) => [chat.username || chat.tg_id, chat.title, chat.city, yes(chat.is_active),
        chat.search_rank, count(harvested), chat.last_msg_id, at(chat.last_synced_at)], {
        state: filter("chats"), search: row => [row.chat.username, row.chat.title, row.chat.city, row.chat.tg_id],
        status: row => row.chat.is_active ? "Активен" : "Выключен",
      })),
    heading("Очередь вступлений", table("Очередь вступлений", ["Кандидат", "Источник", "Приоритет", "Статус", "Попыток", "Найден"],
      list(data.candidates), row => [row.key, row.found_in || "Владелец", row.priority, candidateStatus(row), row.attempts,
        at(row.found_at)], { state: filter("candidates"), search: row => [row.key, row.found_in], status: candidateStatus })),
    ...rejects(data, filter, retry),
    disclosure("Доставка заданий · " + delivered + " / " + allDeliveries,
      deliveries(list(data.collection_deliveries), filter)),
    disclosure("Журнал вступлений", table("Журнал вступлений", ["Когда", "Исход", "Чат", "Заглушён", "Ошибка", "Пауза до", "Стоп до"],
      list(data.joins), row => [at(row.happened_at), JOIN[row.kind] ?? row.kind, row.username || row.tg_id, yes(row.muted),
        row.mute_error, at(row.next_allowed_at), at(row.blocked_until)])),
    disclosure("Последние сообщения", table("Последние сообщения", ["Опубликовано", "Чат", "Медиа", "Этап", "Текст"],
      list(data.raw), row => [at(row.posted_at), row.chat_tg_id, yes(row.has_media), row.stage, row.text],
      { state: filter("raw"), search: row => [row.chat_tg_id, row.text], status: row => row.stage })),
  ];
}
