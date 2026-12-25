/** Присутствие исполнителя. Состояние считает сервер (`presence`), экран только называет его словами. */
import { parseUtc } from "../format.js";

export const PRESENCE = { working: "Работает", free: "Свободен", offline: "Не на связи", unknown: "Неизвестно" };
/** Поток сообщил о смене присутствия: открытые экраны перечитывают исполнителей. */
export const PRESENCE_EVENT = "verapresence";
export const presenceWord = (item) => PRESENCE[item?.presence] || PRESENCE.unknown;

export function presenceDeadline(expiresAt, generatedAt, receivedAt) {
  if (!expiresAt) return null;
  const remaining = parseUtc(expiresAt) - parseUtc(generatedAt);
  return Number.isFinite(remaining) ? receivedAt + remaining : null;
}
