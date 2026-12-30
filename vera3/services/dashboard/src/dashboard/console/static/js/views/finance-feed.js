/** Разбор операций счёта: состояние, готовые ответы и выбор ответа. Правила считает сервер, строки рисует общая история. */
import { h } from "../dom.js";

let ready = [];
const BY = {rule:"правило", agent:"агент", vera:"Вера", owner:"вы", owner_rule:"ваше правило", code:"решил код"};
const when = iso => new Date(iso).toLocaleString("ru-RU", {timeZone:"Asia/Ho_Chi_Minh", day:"numeric", month:"short",
  hour:"2-digit", minute:"2-digit"});

export const STATUS = {"":"Любой разбор", unknown:"Неизвестные", explained:"Объяснённые", pending:"Ещё не разбирались"};
const kindOf = tx => tx.status === "needs_owner" ? "unknown" : tx.status;
/** Вера не поняла операцию и ждёт ответа. */
export const unclear = row => Boolean(row.txs?.some(tx => kindOf(tx) === "unknown"));
/** На эту операцию владелец ещё может ответить. */
export const answerable = row => Boolean(row.txs?.some(tx => kindOf(tx) !== "explained"));
export const hasStatus = (row, status) => !status || Boolean(row.txs?.some(tx => kindOf(tx) === status));

/** Слова об операции для поиска: получатель, описание, объяснение. */
export const spoken = row => (row.txs || []).flatMap(tx => [tx.counterparty, tx.description, tx.explanation]).filter(Boolean);

/** Что известно об операции из ленты: время, разбор, связанные события Веры. `said` — объяснение, которое строка уже показала. */
export function txNotes(row, said = "") {
  const shown = new Set([said]);
  return (row.txs || []).flatMap(tx => {
    const kind = kindOf(tx);
    const label = kind === "unknown" ? "неизвестна" : kind === "pending" ? "не разбиралась" :
      "объяснена · " + (BY[tx.explained_by] || tx.explained_by || "");
    const text = tx.explanation && !shown.has(tx.explanation) ? " " + tx.explanation : "";
    shown.add(tx.explanation);
    return [h("small", {class:"fin-tx"}, when(tx.at), " ",
      h("span", {class:"fin-badge"+(kind === "unknown" ? " fin-unknown" : kind === "explained" ? " fin-ok" : "")}, label), text),
    tx.links.length ? h("small", {}, "События Веры: " + tx.links.map(l => "#" + l.event_id).join(", ")) : null].filter(Boolean);
  });
}

/** Запись по правилу владельца: отменить её или оставить правило только на том счёте, где он ответил. */
export function autoPanel(row, act) {
  // Отмена одной половины перевода снимает обе, поэтому кнопка у пары одна.
  const found = (row.txs || []).filter((tx, n, all) => tx.auto_rule &&
    !(tx.auto_rule.pair && all.slice(0, n).some(other => other.auto_rule?.pair === tx.auto_rule.pair)));
  if (!found.length) return null;
  const error = h("small", {class:"fin-row-warning", role:"alert"});
  const root = h("div", {class:"fin-feed-choose", role:"group", "aria-label":"Записано без вопроса"});
  const button = (label, path, body) => h("button", {type:"button", class:"plain", onclick:async () => {
    if (root.hasAttribute("aria-busy")) return;
    root.setAttribute("aria-busy", "true");
    error.textContent = "";
    try { await act(path, body); }
    catch (err) { error.textContent = err.message; }
    finally { root.removeAttribute("aria-busy"); }
  }}, label);
  for (const tx of found) root.append(button("Отменить", "/financier/auto/" + tx.id + "/undo", {}),
    ...(tx.auto_rule.id === null ? [] : [
      button(tx.auto_rule.narrowed ? "Правило для всех своих счетов" : "Правило только для счёта ответа",
        "/financier/rules/" + tx.auto_rule.id + "/narrow", {narrowed:!tx.auto_rule.narrowed}),
      h("small", {}, "Отзыв снимет записей по правилу: " + tx.auto_rule.count),
      button("Отозвать правило", "/financier/rules/" + tx.auto_rule.id + "/revoke", {})]));
  root.append(error);
  return root;
}

/** «Запомнить для таких же»: ответ становится правилом для прошлых и будущих таких операций. Отметка стоит заранее. */
export const futureBox = props => h("label", {class:"fin-feed-next"}, h("input", {type:"checkbox", checked:true, ...props}), h("span", {}, "Запомнить для таких же"));

export function chooser(send, row) {
  const error = h("small", {class:"fin-row-warning", role:"alert"});
  const root = h("div", {class:"fin-feed-choose", role:"group", "aria-label":"Что это за операция"});
  const next = row.txs.some(tx => kindOf(tx) !== "explained" && tx.future) ? futureBox({}) : null;
  async function answer(text) {
    if (!text.trim() || root.hasAttribute("aria-busy")) return;
    root.setAttribute("aria-busy", "true");
    error.textContent = "";
    try { await send(text.trim(), Boolean(next?.firstChild.checked)); }
    catch (err) { error.textContent = err.message; }
    finally { root.removeAttribute("aria-busy"); }
  }
  const free = h("input", {type:"text", placeholder:"Свой вариант", "aria-label":"Своё объяснение",
    onkeydown:ev => { if (ev.key === "Enter") { ev.preventDefault(); answer(free.value); } }});
  root.append(...(next ? [next] : []), ...ready.map(p => h("button", {type:"button", class:"plain fin-chip", onclick:() => answer(p)}, p)),
    h("span", {class:"fin-feed-free"}, free,
      h("button", {type:"button", class:"plain", onclick:() => answer(free.value)}, "Готово")), error);
  return root;
}

/** Ответ владельца по всем сторонам строки, на которые ещё можно ответить. Возвращает число закрытых неизвестных. */
export async function classify(finance, row, explanation, future = true) {
  let closed = 0;
  for (const tx of row.txs) {
    const kind = kindOf(tx);
    if (kind === "explained") continue;
    await finance("/feed/" + tx.id + "/classify", {explanation, future});
    Object.assign(tx, {status:"explained", explanation, explained_by:"owner", confidence:1});
    if (kind === "unknown") closed += 1;
  }
  return closed;
}

export const presets = () => ready;

/** Состояние флага и число операций, которые ждут объяснения. */
export async function feedState(finance) {
  try {
    const s = await finance("/feed/state");
    if (s.enabled) ready = s.presets;
    return s;
  } catch {
    return {enabled:false};
  }
}
