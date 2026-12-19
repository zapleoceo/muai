/** Отчёт берёт сервер пульта ключом управления (`api/studio/broker/usage`): виджет Брокера после
 * смены домена бота не войдёт. Пока Брокер не отдаёт `/management/usage`, остаётся прежний путь:
 * cookie Брокера остаётся на его хосте, мы её не проксируем и отчёт не храним. */
import {h, sub, box, number} from "../kit.js";

const url = "https://aib.zapleo.com/dashboard/usage";
const source = {jobs:"jobs", jobs_done:"jobs", subscription_runs:"subscriptions",
  subscription_done:"subscriptions", calls:"api", cost_usd:"api", tokens_in:"api", tokens_out:"api"};
const inflight = new Map();

async function report(query) {
  return (await fetched("api/studio/broker/usage" + query, "same-origin")) ?? fetched(url + query, "include");
}

async function fetched(address, credentials) {
  const res = await fetch(address, {credentials, cache:"no-store", redirect:"error",
    referrerPolicy:"no-referrer", signal:AbortSignal.timeout(5000)}).catch(() => null);
  if (!res?.ok) return null;
  const data = await res.json().catch(() => null);
  if (!data) return null;
  const {total, coverage, by_day:days} = data;
  if (data.scope !== "owner" || data.currency !== "USD" || !(Date.parse(data.from) < Date.parse(data.to)) ||
    ![days,data.by_project,data.by_capability].every(Array.isArray) ||
    !["api","jobs","subscriptions"].every(k => coverage?.[k] &&
      (coverage[k].first === null && coverage[k].last === null ||
       Date.parse(coverage[k].first) <= Date.parse(coverage[k].last))) ||
    new Set(days.map(r => r.day)).size !== days.length ||
    days.some(r => !(r.day >= data.from && r.day < data.to && Number.isFinite(Date.parse(r.day)))) ||
    ![total,...days,...data.by_project,...data.by_capability].every(row =>
      ["requests",...Object.keys(source)].every(k => Number.isFinite(row?.[k]))) ||
    days.reduce((s,r) => s+r.calls,0) !== total.calls ||
    Math.abs(days.reduce((s,r) => s+r.cost_usd,0)-total.cost_usd) > (days.length+1)*.000001) return null;
  return data;
}

export function ownerUsage(period) {
  if (location.origin !== "https://my.zapleo.com") return null;
  const query = period ? "?from="+period[0]+"&to="+period[1] : "";
  if (!inflight.has(query)) inflight.set(query, report(query).catch(() => null).finally(() => inflight.delete(query)));
  return inflight.get(query);
}

// Earlier days may have been purged. An absent source is not a measured zero.
export function measured(data, row, key) {
  if (data.scope !== "owner" || row[key] > 0) return row[key];
  const from = row.day ?? data.from;
  const first = k => data.coverage[k].first?.slice(0,10);
  const covered = k => first(k) && first(k) <= from && from <= new Date().toISOString().slice(0,10);
  const ok = key === "requests" ? covered("api") || covered("jobs") : covered(source[key] || "api");
  return ok ? row[key] ?? 0 : null;
}

export async function spending(ctx) {
  const data = await ownerUsage();
  if (data) {
    const day = new Date(Date.parse(data.to)-86400000).toISOString().slice(0,10);
    const today = data.by_day.find(r => r.day === day) ?? {day};
    return ["Все проекты", measured(data,today,"cost_usd"), measured(data,data.total,"cost_usd")];
  }
  const {limits} = await ctx.load("studio/usage");
  return ["Вера", limits.today_usd, limits.month_usd];
}

export function coveragePanel(data) {
  const date = value => value.slice(0,16).replace("T"," ");
  function bounds(label, key) {
    const {first,last} = data.coverage[key];
    return box("stack",h("b",{},label),sub(first && last ? date(first)+" — "+date(last) : "Нет записей"));
  }
  return box("tile stack",h("h3",{},"Границы журналов · UTC"),
    bounds("API","api"), bounds("Задания","jobs"), bounds("Подписка","subscriptions"),
    sub("Показаны первая и последняя доступные записи. За пределами журналов данные могут быть неполными."));
}

export function ownerDetails(r) {
  const row = (label, key) => box("row between", sub(label), h("b",{},number(r[key])));
  return box("stack",row("Уникальные запросы","requests"),row("Поставлено в очередь","jobs"),
    row("Завершено заданий","jobs_done"),row("Запуски по подписке","subscription_runs"),
    row("Успешно по подписке","subscription_done"));
}
