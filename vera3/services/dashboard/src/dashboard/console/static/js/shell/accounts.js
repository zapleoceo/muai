/** Группы исполнителей по аккаунту провайдера: ярлык — email из самоотчёта сессии (#12715). */
import { h } from "../kit.js";
import { parseUtc, when } from "../format.js";

// Расхождение сброса меньше минуты — это разные моменты замера, а не разные аккаунты.
const SAME_RESET_MS = 60 * 1000;

// Общая учётка и совпадение имени не доказывают, что карточку держит эта сессия.
export function linkedExecutors(people) {
  const linked = new Map();
  for (const person of people || []) {
    const ref = person.registration_reference;
    if (ref) linked.set(ref, linked.has(ref) ? null : person);
  }
  return linked;
}

/** Аккаунт группы: ключ — провайдер + email, чтобы один email у Anthropic и OpenAI не слился
 *  в одну группу с чужими лимитами; без паспорта — подтверждённая учётка Офиса. */
export function accountOf(r) {
  const p = r.passport || {};
  if (p.account_key) return { key: "provider:" + p.account_key, name: p.account_label, provider: p.account_provider };
  // Учётка Офиса без двоеточий (A-Za-z0-9_.-), с ключом провайдера не совпадёт.
  return r.account ? { key: r.account, name: r.account, provider: null } : null;
}

/** Окна лимитов аккаунта: по каждому окну — самый свежий замер; mismatch — сбросы у сессий разошлись. */
export function accountWindows(members) {
  const windows = new Map();
  for (const r of members) {
    for (const w of r.passport?.limits || []) {
      const at = w.measured_at || r.passport.limits_measured_at;
      const item = windows.get(w.window) || { window: w.window, resets: [] };
      if (w.resets_at) item.resets.push(parseUtc(w.resets_at).getTime());
      if (!item.at || (at && parseUtc(at) > parseUtc(item.at))) Object.assign(item, { ...w, at });
      windows.set(w.window, item);
    }
  }
  return [...windows.values()].map(w => ({
    ...w, mismatch: w.resets.length > 1 && Math.max(...w.resets) - Math.min(...w.resets) > SAME_RESET_MS,
  }));
}

function windowLine(w) {
  const used = w.percent_used == null ? "нет данных" : Math.round(w.percent_used) + "%";
  const reset = w.resets_at ? " · сброс " + when(w.resets_at) : "";
  return h("small", { class: "desk-limit", "data-mismatch": w.mismatch ? "1" : null,
    title: w.mismatch ? "У сессий этого аккаунта разное время сброса" : null },
  w.window + ": " + used + reset, w.mismatch ? " · сбросы расходятся" : "");
}

export function accountHeader(account, members) {
  const plans = [...new Set(members.map(r => r.passport?.plan).filter(Boolean))];
  const title = account ? [account.name, account.provider].filter(Boolean).join(" · ") : "Аккаунт не подтверждён";
  return [h("h3", {}, title, plans.length ? " · " + plans.join(", ") : ""),
    ...accountWindows(members).map(windowLine)];
}

/** Строки паспорта v3 для окна экземпляра. */
export function passportFacts(r) {
  const p = r.passport || {};
  const hw = p.hardware || {};
  const machine = [hw.name, hw.os, hw.cpu, hw.ram_gb && hw.ram_gb + " ГБ", hw.gpu, hw.npu]
    .filter(Boolean).join(" · ");
  return [["Аккаунт провайдера", [p.account_label, p.account_provider].filter(Boolean).join(" · ")],
    ["Тариф", p.plan], ["Усилие модели", p.model_effort], ["Железо", machine],
    ...(p.limits || []).map(w => ["Лимит · " + w.window,
      (w.percent_used == null ? "нет данных" : Math.round(w.percent_used) + "%")
      + (w.resets_at ? " · сброс " + when(w.resets_at) : "")]),
    ["Лимиты замерены", p.limits_measured_at ? when(p.limits_measured_at) + " · " + (p.limits_source || "") : ""]]
    .filter(([, value]) => value);
}

export function confirmedExecutors(people = []) {
  return people.filter(p => p.online === true && p.confirmed === true && p.registration_reference);
}

export function connectedSession(s) {
  return s.alive === true && !!s.reference &&
    !["disabled", "offline", "sleeping", "reconnect", "archived"].includes(s.status) &&
    (s.status !== "expired" || !!s.next_sync_at);
}
