/** Лента транзакций и разбор «неизвестных» (F6). Данные и подписи приходят с сервера; правила не считаются здесь. */
import { h } from "../dom.js";

const st = {account:0, sign:"", status:"", items:[], next:null, loaded:false, accounts:[], presets:[], review:0,
  open:null, batch:false, similar:0, error:"", busy:false};
const FILTERS = {
  sign: {"":"Все знаки", in:"Доходы (+)", out:"Расходы (−)"},
  status: {"":"Любой статус", unknown:"Неизвестные", explained:"Объяснённые", pending:"Ещё не разбирались"},
};
const BY = {rule:"правило", agent:"агент", vera:"Вера", owner:"вы"};
const money = (x, c) => Number(x).toLocaleString("ru-RU", {maximumFractionDigits:8}) + " " + (c || "");
const when = iso => new Date(iso).toLocaleString("ru-RU", {timeZone:"Asia/Ho_Chi_Minh", day:"numeric", month:"short",
  hour:"2-digit", minute:"2-digit"});
const needs = tx => tx.status === "unknown" || tx.status === "needs_owner";

function select(label, values, current, onchange) {
  return h("select", {"aria-label":label, onchange:ev => onchange(ev.target.value)},
    ...Object.entries(values).map(([v, name]) => h("option", {value:v, selected:String(v) === String(current)}, name)));
}

export function feedPanel({finance, onReview = () => {}}) {
  const root = h("div", {class:"fin-feed"});

  async function load(reset) {
    if (st.busy) return;
    st.busy = true; st.error = "";
    const q = new URLSearchParams({limit:"50"});
    if (st.account) q.set("account", String(st.account));
    if (st.sign) q.set("sign", st.sign);
    if (st.status) q.set("status", st.status);
    if (!reset && st.next) q.set("before", st.next);
    try {
      const page = await finance("/feed?" + q);
      st.items = reset ? page.items : [...st.items, ...page.items];
      st.next = page.next; st.accounts = page.accounts; st.review = page.review; st.loaded = true;
      if (reset) st.open = null;
      onReview(st.review);
    } catch (err) {
      st.error = err.message;
    } finally {
      st.busy = false;
      render();
    }
  }

  async function classify(tx, explanation, similar) {  // similar — только после подтверждения пакета
    if (st.busy) return;
    st.busy = true; st.error = "";
    try {
      const r = await finance("/feed/" + tx.id + "/classify", {explanation, similar});
      const done = new Set(r.updated);
      st.items = st.items.flatMap(it => {
        if (!done.has(it.id)) return [it];
        if (st.status === "unknown") return [];  // ушла из очереди разбора
        return [{...it, status:"explained", explanation, explained_by:"owner", confidence:1}];
      });
      st.review = Math.max(0, st.review - r.updated.length);
      st.open = null; st.batch = false;
      onReview(st.review);
    } catch (err) {
      st.error = err.message;
    } finally {
      st.busy = false;
      render();
    }
  }

  async function openChooser(tx) {
    st.open = st.open === tx.id ? null : tx.id;
    st.batch = false; st.similar = 0;
    render();
    if (st.open !== tx.id || !tx.counterparty) return;
    try {
      st.similar = (await finance("/feed/" + tx.id + "/similar")).count;
    } catch {
      st.similar = 0;
    }
    render();
  }

  function chooser(tx) {
    const free = h("input", {type:"text", maxlength:"300", placeholder:"Свой вариант", "aria-label":"Своё объяснение"});
    // По умолчанию меняется только эта запись; пакет — отдельный режим с подтверждением и числом записей.
    const send = text => {
      text = text.trim();
      if (!text) return;
      if (st.batch) {
        const n = st.similar + 1;
        if (!window.confirm("Разобрать " + n + " операций («" + tx.counterparty + "») как «" + text + "»?")) return;
      }
      classify(tx, text, st.batch);
    };
    return h("div", {class:"fin-feed-choose", role:"group", "aria-label":"Что это за операция"},
      ...st.presets.map(p => h("button", {type:"button", class:"fin-chip", onclick:() => send(p)}, p)),
      h("span", {class:"fin-feed-free"}, free,
        h("button", {type:"button", onclick:() => send(free.value)}, "Готово")),
      st.similar > 0 ? h("button", {type:"button", class:"ghost", "aria-pressed":String(st.batch),
        onclick:() => {st.batch = !st.batch; render();}},
        "Для всех похожих (" + (st.similar + 1) + ")") : null,
      st.batch ? h("p", {class:"fin-note"}, "Выберите ответ: он применится ко всем " + (st.similar + 1) +
        " операциям «" + tx.counterparty + "» с тем же знаком после подтверждения.") : null);
  }

  function row(tx) {
    const out = tx.sign === "out";
    const state = needs(tx)
      ? h("span", {class:"fin-badge fin-unknown"}, "неизвестна")
      : tx.status === "pending" ? h("span", {class:"fin-badge"}, "не разбиралась")
      : h("span", {class:"fin-badge fin-ok"}, "объяснена · " + (BY[tx.explained_by] || tx.explained_by || ""));
    return h("li", {class:"fin-feed-row", "data-status":tx.status, "data-sign":tx.sign},
      h("div", {class:"fin-pair"},
        h("span", {}, when(tx.at) + " · " + tx.account.label + " · " + tx.account.name),
        h("strong", {class:out ? "fin-minus" : "fin-plus"}, (out ? "" : "+") + money(tx.amount, tx.currency))),
      h("div", {}, h("span", {}, tx.counterparty || tx.description || "Без описания"), " ", state),
      tx.explanation ? h("p", {class:"fin-note"}, tx.explanation) : null,
      tx.links.length ? h("p", {class:"fin-note"}, "События Веры: " + tx.links.map(l => "#" + l.event_id).join(", ")) : null,
      needs(tx) ? h("button", {type:"button", "aria-expanded":String(st.open === tx.id),
        onclick:() => openChooser(tx)}, "Разобрать") : null,
      st.open === tx.id ? chooser(tx) : null);
  }

  function render() {
    if (!root.isConnected && st.loaded) return;
    const accounts = {0:"Все счета", ...Object.fromEntries(st.accounts.map(a => [a.id, a.name + " · " + a.source]))};
    root.replaceChildren(
      h("div", {class:"fin-feed-bar"},
        select("Счёт", accounts, st.account, v => {st.account = Number(v); load(true);}),
        select("Знак", FILTERS.sign, st.sign, v => {st.sign = v; load(true);}),
        select("Статус", FILTERS.status, st.status, v => {st.status = v; load(true);}),
        h("button", {type:"button", "aria-pressed":String(st.status === "unknown"),
          onclick:() => {st.status = st.status === "unknown" ? "" : "unknown"; load(true);}},
          "Разбор" + (st.review ? " · " + st.review : ""))),
      st.error ? h("div", {class:"fin-warning"}, st.error) : null,
      !st.loaded ? h("p", {class:"fin-note"}, "Загружаем операции…")
        : st.items.length ? h("ul", {class:"fin-feed-list"}, ...st.items.map(row))
        : h("p", {class:"fin-note"}, st.status === "unknown" ? "Неизвестных операций нет." : "Операций по фильтру нет."),
      st.next ? h("button", {type:"button", class:"ghost", disabled:st.busy, onclick:() => load(false)}, "Показать ещё") : null);
  }

  render();
  if (!st.loaded) load(true);
  return root;
}

/** Состояние флага и число операций в разборе: вкладка появляется, только если лента включена. */
export async function feedState(finance) {
  try {
    const s = await finance("/feed/state");
    if (s.enabled) {st.presets = s.presets; st.review = s.review;}
    return s;
  } catch {
    return {enabled:false};
  }
}
