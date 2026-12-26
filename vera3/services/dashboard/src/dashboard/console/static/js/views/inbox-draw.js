/** Отрисовка «Входящих» по загруженным данным: фильтры и выпадающие списки, сверка строк списка, счётчик
 * «Новых: N» под прокруткой, кнопки страниц. Строку с фокусом не заменяет. docs/console-inbox-view.md */
import { h } from "../dom.js";
import { busy, reconcile, whenFree } from "../keyed.js";
import { patchChildren } from "../patch.js";
import { store } from "../store.js";
import { decisions, inboxItem } from "./inbox-item.js";
import { ROW, button, titleMap, undecided } from "./inbox-state.js";

export function drawing(root, s, n, filter, rowAct) {
  const scroller = () => root.closest(".content");
  const scrolled = () => (scroller()?.scrollTop ?? 0) > 40;
  const rowName = (row, titles) => (titles.get(row.source) || row.source) + (row.account_label ? " · " + row.account_label : "");

  /** Новые строки при прокрученном вниз списке ждут под счётчиком: содержимое не прыгает. */
  function release() {
    s.fresh.clear();
    n.newer.hidden = true;
    drawRows(titleMap(s.data));
    scroller()?.scrollTo({top:0});
  }

  function draw() {
    const {data} = s;
    const {counts} = data;
    n.slaValue.textContent = (data.sla?.total ?? data.sla?.decided) ? Math.round(data.sla.in_time_share * 100) + "%" : "—";
    n.sla.dataset.state = data.sla?.in_time_share == null || data.sla.in_time_share >= 0.95 ? "ok" : "late";
    const titles = titleMap(data);
    n.scope.update(data.projects || []);
    const choices = [...titles].filter(([id]) => id !== "office");
    patchChildren(n.sourceSelect, [h("option",{value:""},"Все источники"), ...choices.map(([id,title]) =>
      h("option",{value:id},title))]);
    if (n.sourceSelect.value !== s.source) n.sourceSelect.value = s.source;
    const provider = s.source === "telegram" ? "Telegram" : "WhatsApp";
    const accounts = data.sources.find(x => x.id === s.source)?.accounts || [];
    const field = n.accountFilter;
    field.dataset.source = s.source;
    field.setAttribute("aria-label", "Аккаунт " + provider);
    const active = field.value;
    const accountOptions = active && !accounts.some(a => a.id === active)
      ? [...accounts, {id:active, name:field.selectedOptions[0].textContent}] : accounts;
    const key = JSON.stringify([provider, accountOptions]);
    if (field.dataset.options !== key) {
      field.replaceChildren(h("option", {value:""}, "Все аккаунты " + provider),
        ...accountOptions.map(a => h("option", {value:a.id}, a.name)));
      field.value = active;
      field.dataset.options = key;
    }
    field.hidden = !["whatsapp","telegram"].includes(s.source) || !accountOptions.length;
    n.filters.hidden = undecided(s) || s.decision === "history";
    patchChildren(n.filters, Object.entries(decisions).map(([id, label]) =>
      button(label + " · " + (counts[id] ?? 0), () => filter.selectDecision(id),
        {"aria-pressed":String(s.decision === id), title:"Входящих за 24 часа", "data-filter":id})));
    drawRows(titles);
  }

  function drawRows(titles) {
    const {data, fresh, creating} = s;
    const query = JSON.stringify(store.params("inbox"));
    const first = s.rendered !== query;
    s.rendered = query;
    if (first) fresh.clear();
    const known = new Set([...n.list.children].map(el => el.dataset.key).filter(Boolean));
    const top = data.items.findIndex(row => known.has(row.id));
    data.items.forEach((row, i) => {
      if (!n.oldest.value && !first && !known.has(row.id) && (top === -1 || i < top) && scrolled()) fresh.add(row.id);
    });
    for (const id of fresh) if (!data.items.some(row => row.id === id)) fresh.delete(id);
    n.newer.hidden = !fresh.size;
    n.newer.textContent = "Новых: " + fresh.size;
    const shown = data.items.filter(row => !fresh.has(row.id));
    const create = row => {
      const item = inboxItem(row, rowName(row, titles), {...rowAct, sourceTitle:id => titles.get(id) || id});
      item[ROW] = row;
      return item;
    };
    const stats = reconcile(n.list, shown, {
      key: row => row.id,
      sig: row => JSON.stringify([row, rowName(row, titles)]),
      create,
      update: (node, row) => {
        if (creating.has(row.id) && !row.task) return node;
        const next = create(row);
        next.open = node.open;
        return next;
      },
      // Строку, с которой сейчас работают (фокус, ввод), не заменяем до ухода фокуса.
      hold: node => busy(node) || node.contains(document.activeElement),
    });
    if (stats.held && !s.waiting) {
      s.waiting = true;
      whenFree(n.list, () => { s.waiting = false; if (s.data) drawRows(titleMap(s.data)); });
    }
    const empty = n.list.querySelector(":scope > p.muted");
    const rows = [];
    if (!shown.length) rows.push(h("p", {class:"muted"}, n.resetAll.hidden ? (undecided(s) ? "Сообщений без решения нет." : "Входящих пока нет.") : data.next ? "В этом периоде совпадений нет. Посмотрите более ранние входящие." : "Нет входящих по выбранным условиям."));
    if (empty && (!rows.length || empty.textContent !== rows[0].textContent)) empty.remove();
    if (rows.length && !n.list.querySelector(":scope > p.muted")) n.list.append(rows[0]);
    filter.quick();
    const pages = [];
    if (s.cursors.length > 1) pages.push(button("Новее", () => filter.step(null), {"data-key":"newer"}));
    if (data.next) pages.push(button("Старее", () => filter.step(data.next), {"data-key":"older"}));
    patchChildren(n.pager, pages);
  }

  return {draw, release, scroller, scrolled};
}
