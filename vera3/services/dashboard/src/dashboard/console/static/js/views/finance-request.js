/** Запрос экрана Финансов к `api/finance`: срок ответа по адресу и понятный текст ошибки. */
import { exchange, LONG_MS } from "../api.js";

// Биржа и банк отвечают до минуты, пересчёт истории ждёт очередь записей. Чтения месяца тоже бывают долгими.
const SLOW = /^\/(bybit|mono|history)\//;

export async function finance(path, payload) {
  const {response:res, body:data} = await exchange("api/finance" + path, {cache:"no-store",
    ...(payload ? {method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(payload)} : {})},
  payload && !SLOW.test(path) ? {} : {ms:LONG_MS});
  if (res.status === 401) throw new Error("Сессия завершена. Войдите в пульт заново.");
  if (!res.ok || !data) {
    const detail = data?.detail;
    throw new Error(typeof detail === "string" ? detail :
      detail?.[0]?.msg?.replace(/^Value error, /, "") || "Не удалось загрузить данные");
  }
  return data;
}
