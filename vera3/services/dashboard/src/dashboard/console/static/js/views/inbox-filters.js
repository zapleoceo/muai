/** Фильтры и страницы «Входящих»: параметры запроса, чтение страницы, сброс с отложенным поиском, мгновенное
 * скрытие уже загруженных строк, переходы «Новее/Старее». Единственный таймер поиска лежит в `s.timer`. docs/console-inbox-view.md */
import { patchChildren } from "../patch.js";
import { store } from "../store.js";
import { ROW, UNDECIDED, button, matches, slaText, undecided } from "./inbox-state.js";

export function filterControls(s, n) {
  const params = () => ({source:s.source, reaction:s.reaction, waiting:!undecided(s) && s.mineOnly ? "1" : "", decision:s.decision, q:n.search.value.trim(),
    before:s.cursors.at(-1), oldest:n.oldest.value, ...n.scope.params(), ...(n.accountFilter.value && s.source === n.accountFilter.dataset.source ?
      {[s.source === "telegram" ? "tg" : "wa"]:n.accountFilter.value} : {})});

  function load() {
    clearTimeout(s.timer);
    n.list.setAttribute("aria-busy", "true");
    return store.setParams("inbox", params()).finally(() => n.list.removeAttribute("aria-busy"));
  }

  function reset(delay = 0) {
    if (s.source !== n.accountFilter.dataset.source) n.accountFilter.value = "";
    s.cursors.length = 1;
    clearTimeout(s.timer);
    n.resetAll.hidden = !(s.source || s.reaction || (s.mineOnly && !undecided(s)) || n.search.value || n.scope.active() || n.oldest.value || (s.decision && !["history",UNDECIDED].includes(s.decision)));
    n.optionsToggle.dataset.active = String(Boolean(s.source || s.reaction || n.scope.active() || n.oldest.value));
    quick();
    if (delay) s.timer = setTimeout(load, delay);
    else load();
  }

  /** Мгновенно: кнопки фильтра и видимость уже загруженных строк, без ожидания сервера. */
  function quick() {
    if (s.data) drawWaiting();
    n.mine.hidden = undecided(s);
    n.mine.setAttribute("aria-pressed", String(s.mineOnly));
    n.filters.hidden = undecided(s) || s.decision === "history";
    if (s.source !== n.accountFilter.dataset.source) n.accountFilter.hidden = true;
    for (const node of n.filters.children)
      node.setAttribute("aria-pressed", String(node.dataset.filter === s.decision));
    // Ответ сервера на текущий фильтр уже на экране — он точнее (ищет и по полям, которых здесь нет).
    const active = params();
    const settled = s.rendered === JSON.stringify(active);
    const q = active.q.toLocaleLowerCase();
    for (const node of n.list.children) {
      if (node[ROW]) {
        node.hidden = !settled && (!n.scope.matches(node[ROW]) ||
          !matches(node[ROW], active.decision, q, active.reaction, Boolean(active.waiting)));
      }
    }
  }

  function selectSource(id) {
    s.source = id;
    reset();
  }

  function selectDecision(id) {
    s.decision = s.decision === id ? "" : id;
    reset();
  }

  function step(next) {
    if (next) s.cursors.push(next);
    else s.cursors.pop();
    n.pager.querySelectorAll("button").forEach(b => b.disabled = true);
    load().then(() => n.search.scrollIntoView({block:"nearest"}));
  }

  /** Одно число для вкладки и строки срока. Под фильтром список короче, поэтому подпись говорит «всего». */
  function drawWaiting() {
    const {data} = s;
    const total = data.counts[UNDECIDED] ?? 0;
    const narrowed = s.source || s.reaction || n.search.value.trim() || (s.mineOnly && !undecided(s));
    const qualifier = narrowed ? "всего " : "";
    const suffix = data.undecided_more ? "+" : "";
    const waits = qualifier + total + suffix;
    const split = Number.isInteger(data.counts.pending_undecided) && Number.isInteger(data.counts.waiting_decision);
    n.slaNote.textContent = slaText(data.sla) + (split ? ". К разбору: " + qualifier + data.counts.pending_undecided + suffix +
      " · Ждут решения: " + qualifier + data.counts.waiting_decision + suffix : total ? ". Ждут решения: " + waits : "");
    const mode = [UNDECIDED,"history"].includes(s.decision) ? s.decision : "";
    patchChildren(n.modes, [[UNDECIDED,"Ждут решения · " + waits], ["","Лента"], ["history","История"]].map(([id,label]) =>
      button(label, () => {
        s.decision=id; s.source=s.reaction=n.sourceSelect.value=n.reactionSelect.value=""; reset();
      }, {"data-key":id||"stream", "aria-pressed":String(mode===id)})));
  }

  return {load, reset, quick, selectSource, selectDecision, step};
}
