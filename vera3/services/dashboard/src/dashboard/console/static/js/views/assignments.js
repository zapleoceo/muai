/** Последние поручения: ход и результат с сервера, поэтому видны и после закрытия окна или обновления страницы. */
import { api as http } from "../api.js";
import { box, button, h, stamp, sub, tag } from "../kit.js";
import { knownName } from "../names.js";

const POLL_MS = 4000;
const STATES = {running:["Выполняется","accent"],done:["Готово","good"],failed:["Не выполнено","critical"]};

function resultPart([words, href]) {
  if (!href || !URL.canParse(href)) return words;
  const url = new URL(href);
  if (!["https:", "http:"].includes(url.protocol) || url.username || url.password) return words;
  return h("a", {href, target:"_blank", rel:"noopener noreferrer"}, words);
}

/** roles — реестр должностей для названий; onfail(id) — поручение закончилось неудачей. */
export function assignmentLog(roles, onfail) {
  const list = h("div", {class:"stack","aria-live":"polite"}), status = h("div", {role:"status",class:"role-note"});
  const root = h("section", {class:"stack role-result",hidden:true}, h("h3",{},"Последние поручения"), status, list);
  const shown = new Map();
  let rows = [], timer, version = 0;

  function title(row) {
    const role = roles().find(r=>r.id===row.role);
    const tool = role?.tools.find(t=>t.id===row.tool);
    const parts = [role?.name || (row.role!=="auto" ? row.role : row.state==="running" ? "Сотрудник выбирается" : "Сотрудник не выбран"), tool?.name || row.tool];
    return [...new Set(parts.filter(Boolean))].join(" · ");
  }
  function line(row, open) {
    const [text, tone] = STATES[row.state];
    return h("details", {class:"tile","data-assignment":row.id,"data-state":row.state,open},
      h("summary",{},h("strong",{},title(row))," ",tag(text,tone)),
      box("stack",sub(stamp(row.at)+(row.by ? " · поручил агент "+(knownName(row.by) || row.by) : "")),
        sub(row.task),
        row.state==="done" && sub(row.reason || "Причина выбора не записана"),
        row.state==="done" && h("p",{},...(row.result_parts?.map(resultPart) || [row.result || "Ответ без текста"])),
        row.state==="failed" && h("p",{},row.error)));
  }
  function paint(next) {
    rows = next;
    const nodes = rows.map((row, i) => {
      const old = shown.get(row.id);
      if (old?.dataset.state === row.state) return old;
      const node = line(row, old ? old.open : i===0 || row.state==="running");
      shown.set(row.id, node);
      if (old && row.state==="failed") onfail(row.id);
      return node;
    });
    root.hidden = !rows.length && !status.childNodes.length;
    if (nodes.length!==list.children.length || nodes.some((node,i)=>node!==list.children[i])) list.replaceChildren(...nodes);
  }
  function plan() {
    clearTimeout(timer);
    // Закрытая карточка отсоединена от страницы. Скрытое окно и фоновая вкладка запросов не шлют.
    if (rows.some(row=>row.state==="running")) timer = setTimeout(() => {
      if (!root.isConnected) return;
      if (document.hidden || !root.getClientRects().length) plan();
      else refresh();
    }, POLL_MS);
  }
  async function refresh() {
    const current = ++version;
    try {
      const signal = AbortSignal.timeout(15000);
      const {items} = await http.assignments(signal);
      // Показанное поручение не пропадает, когда его вытеснили новые: идущее дочитываем по номеру.
      const pushed = rows.filter(row=>!items.some(item=>item.id===row.id));
      items.push(...await Promise.all(pushed.map(row=>row.state==="running" ? http.assignment(row.id,signal) : row)));
      items.sort((a,b)=>b.at.localeCompare(a.at));
      if (current!==version) return;
      status.replaceChildren();
      paint(items);
    } catch {
      if (current!==version) return;
      status.replaceChildren("Ход поручений не загрузился. ",button("Повторить",refresh,"text","refresh"));
      root.hidden = false;
    }
    plan();
  }
  /** Поручение принято: показать его сразу, не дожидаясь опроса. */
  function add(row) {
    version++;
    paint([row,...rows.filter(old=>old.id!==row.id)]);
    plan();
    shown.get(row.id).scrollIntoView({block:"nearest"});
  }
  return {root,refresh,add};
}
