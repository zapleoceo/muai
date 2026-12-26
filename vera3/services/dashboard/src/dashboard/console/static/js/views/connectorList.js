import { h } from "../dom.js";
import { deviceForm } from "./connectorDevices.js";
import { zaloForm } from "./connectorZalo.js";
import { PERSONAL_ZALO, personalZaloForm } from "./connectorZaloPersonal.js";
import { whatsappForm } from "./connectorWhatsApp.js";
import { rowKey, states, attention, connected, btn, line, note } from "./connectorCatalog.js";
import { connectorCard } from "./connectorCard.js";

export function revealConnector(view, root, sites) {
  const own = view.key === "sites";
  const active = own ? sites.node : [...root.querySelectorAll("article")].find(el => el.dataset.connector === view.key);
  if (!active) return;
  (own ? active.querySelector("h2") : active).focus({preventScroll:true});
  active.scrollIntoView({block:own ? "start" : "nearest"});
}

export function renderConnectorList(view, host, root, ctx, sites, wake) {
  const {rows, filter, message, failure, render, refresh, reveal} = view;
  ctx.editing?.(Boolean(view.editing));
  if (view.editing) {
    sites.node.remove();
    wake.remove();
    const editor = view.editing.mode === "whatsapp" ? whatsappForm(view) :
      view.editing.mode === PERSONAL_ZALO ? personalZaloForm(view) :
      view.editing.row?.key === "zalo" ? zaloForm(view) : deviceForm(view);
    root.replaceChildren(h("div", {class:"connector-page"}, editor));
    return;
  }
  if (!wake.parentNode) host.append(sites.node, wake);
  const heading = line(h("h2", {}, "Источники данных"), line(
    btn("Добавить Listener", () => view.edit("approve")), btn("Обновить статус", () => refresh())));
  const visible = rows.filter(s => filter === "all" || (filter === "attention" ? attention(s) : connected(s)));
  const filters = line(...[["all","Все",rows.length], ["attention","Проверить",rows.filter(attention).length],
    ["connected","Подключены",rows.filter(connected).length]].map(([id,label,n]) => {
    const b = btn(label + " · " + n, () => { view.filter = id; view.key = null; view.confirming = null; render(); });
    b.setAttribute("aria-pressed", String(filter === id));
    return b;
  }));
  const jump = h("select", {"aria-label":"Перейти к коннектору", onchange:() => {
    view.key = jump.value;
    view.confirming = null;
    view.filter = "all";
    render();
    reveal();
  }}, h("option", {value:"", disabled:true}, "Выберите сервис"),
  h("option", {value:"sites"}, "Сайты и Cloudflare"),
  ...rows.map(s => h("option", {value:rowKey(s)}, s.title + " · " + states[s.state])));
  jump.value = view.key || "";
  filters.classList.add("connector-filters");
  filters.setAttribute("role", "group");
  filters.setAttribute("aria-label", "Статус подключения");
  const grid = h("div", {class:"connector-grid"}, ...visible.map(s => connectorCard(s, view)));
  root.replaceChildren(h("div", {class:"connector-page"}, heading,
    note("После входа обновите статус подключения."),
    message && h("p", {role:failure ? "alert" : "status", class:failure ? "error" : "connector-notice"}, message),
    rows.length > 0 && h("div", {class:"connector-tools"}, filters, jump),
    visible.length ? grid : !failure && note("Нет подключений с таким статусом."),
    h("details", {}, h("summary", {}, "Другие источники"),
      note("Записи Веры и агентов поступают автоматически. Для голоса и синхронизации чатов нужен клиент на устройстве. Данные Perplexity загружаются из экспорта. Вход в эти источники здесь не требуется."))));
}
