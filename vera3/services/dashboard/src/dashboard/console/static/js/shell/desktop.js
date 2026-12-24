/** Стол пользуется тем же потоком событий и кэшем, что и открытые окна. */
import { loadArea } from "../area.js";
import { arrange } from "./arrange.js";
import { api, h, icon, usd } from "../kit.js";
import { spending } from "../views/owner-usage.js";
import { openSpending } from "../views/broker-usage.js";
import { patchChildren } from "../patch.js";
import { daySla, hubData, overviewData } from "../store.js";
import { agentName } from "../ui.js";
import { duration } from "../format.js";
import { presenceWord } from "../views/agent-presence.js";
import { virtualOffice } from "./virtual-office.js";
import { timeline } from "./timeline.js";
import { gantt } from "./gantt.js";
import { homeView } from "../views/home.js";
import { suspendInboxFeed } from "../views/inbox-feed.js";
import { accountHeader, accountOf, confirmedExecutors, connectedSession, linkedExecutors } from "./accounts.js";

const clock = new Intl.DateTimeFormat("ru-RU", { hour: "2-digit", minute: "2-digit" });
const stamp = iso => new Date(/[Z+]|-\d\d:\d\d$/.test(iso) ? iso : iso + "Z");

function metric(name, symbol, action) {
  const value = h("strong", {}, "—");
  const detail = h("small", {}, "…");
  const gauge = h("i", { class: "desk-gauge", "aria-hidden": "true" }, icon(symbol, 18));
  const node = h(action ? "button" : "div", { class: "desk-metric", onclick: action },
    gauge, h("span", {}, name), value, detail);
  function set(main, note, tone = "", share = null, description = note) {
    node.setAttribute("aria-description", description);
    node.title = description;
    if (value.textContent !== main) value.textContent = main;
    if (detail.textContent !== note) detail.textContent = note;
    if (node.dataset.tone !== tone) node.dataset.tone = tone;
    if (Number.isFinite(share)) node.style.setProperty("--share", Math.max(0, Math.min(100, share)) + "%");
    else node.style.removeProperty("--share");
    node.classList.toggle("has-share", Number.isFinite(share));
  }
  return { node, set, fail: () => set("—", "Нет данных", "warn") };
}

function entry(event, ctx) {
  const time = stamp(event.at);
  const recent = time.toDateString() === new Date().toDateString();
  const day = time.toLocaleDateString("ru-RU", { day: "2-digit", month: "2-digit" });
  const name = event.session || agentName(event.agent || "") || "Офис";
  return h("li", { "data-key": String(event.id), "data-event":event.kind },
    h("button", { type: "button", onclick: () => ctx.task(event.room, event.task_id) },
      h("time", { dateTime: time.toISOString(), title: time.toLocaleString("ru-RU") }, recent ? clock.format(time) : day),
      h("span", { class: "desk-timeline-copy" },
        h("small", {}, h("b", {}, name), " · ", event.label),
        h("span", { title: event.title }, event.title || event.task_id),
        event.text && h("small", { class: "event-progress", title: event.text }, event.text)),
      icon("next", 15)));
}

const STATE_WORD = { down: "не отвечает", off: "выключен", no_secret: "нет ключа", pending: "ещё не проверен" };
const QUOTA = { exhausted:"Исчерпана (самоотчёт)", low:"На исходе (самоотчёт)" };
function executorGroups(entries, generatedAt, openExecutor, people) {
  const linked = linkedExecutors(confirmedExecutors(people));
  const now = generatedAt ? stamp(generatedAt) : new Date();
  const groups = new Map();
  for (const r of entries) {
    const account = accountOf(r);
    const key = account ? "account:" + account.key : "unverified";
    if (!groups.has(key)) groups.set(key, {account, members:[]});
    groups.get(key).members.push(r);
  }
  const sorted = [...groups.entries()].sort(([,a],[,b]) =>
    Number(!a.account) - Number(!b.account) || (a.account?.key || "").localeCompare(b.account?.key || "", "ru"));
  return sorted.map(([key, {account, members}]) => h("section", {class:"desk-account", "data-key":key},
    ...accountHeader(account, members),
    ...members.sort((a,b) => a.label.localeCompare(b.label, "ru") || a.reference.localeCompare(b.reference))
      .map(r => {
        const tasks = linked.get(r.reference)?.tasks || [];
        return h("button", {type:"button", "data-key":r.reference, "data-state":"online",
          class:"desk-executor", onclick:() => openExecutor(r)},
        h("strong", {}, r.label),
        h("small", {}, [r.machine, r.runtime, r.configured_model].filter(Boolean).join(" · ") || "Паспорт неполный"),
        h("small", {}, presenceWord(r)),
        ...tasks.map(t => h("small", { class:"desk-work", "data-key":JSON.stringify([t.room, t.task_id]) },
          t.title || t.task_id, t.last_progress_at
            ? " · отметка " + duration(Math.max(0, now - stamp(t.last_progress_at)) / 1000) + " назад"
            : " · нет отметки")),
        h("small", {class:"desk-quota"}, "Остаток: нет данных", QUOTA[r.quota_report] && " · " + QUOTA[r.quota_report]));
      })));
}

export function widgets(ctx, open) {
  const root = document.getElementById("launcher");
  const scope = document.createTextNode("Расходы API");
  const cost = metric(scope, "wallet", () => openSpending(ctx));
  const inboxSla = metric("SLA · Входящие", "gauge", () => ctx.open("sla"));
  const devSla = metric("SLA · Разработка", "exec", () => ctx.open("sla"));
  const history = timeline(ctx);
  const schedule = gantt(ctx);
  schedule.root.append(h("details", {class:"desk-agent-history"},
    h("summary", {}, "События агентов"), history));
  const people = metric("Исполнители", "team", () => {
    names.hidden = !names.hidden;
    people.node.setAttribute("aria-expanded", String(!names.hidden));
    if (!names.hidden) renderAccounts();
  });
  const health = metric("Коннекторы", "links", () => showConnectorDetails());
  const connectorDetails = h("div", {id: "desk-connector-details", class: "desk-down", hidden: true});
  health.node.setAttribute("aria-controls", connectorDetails.id);
  health.node.setAttribute("aria-expanded", "false");
  const names = h("section", { id:"desk-people", class:"present", "aria-label":"Исполнители по аккаунтам", hidden:true });
  people.node.setAttribute("aria-controls", names.id);
  people.node.setAttribute("aria-expanded", "false");
  const groups = h("div", {class:"desk-accounts"});
  names.append(h("button", { type:"button", class:"desk-people-open", onclick:() => ctx.open("team", "agents-live") },
    "Исполнители по аккаунтам ↗"), groups);
  const events = h("ol", { class: "desk-timeline", "aria-label": "События задач" });
  const hint = h("small", { role: "status" });
  const queue = h("div", { class: "ov", "data-view": "summary" });
  const feed = h("section", { class: "now" },
    h("header", {}, h("h2", {}, "Сейчас в Офисе"), hint), events);
  const side = h("section", { class: "desk-side" }, schedule.root, queue);
  const officeMap = virtualOffice(ctx, () => visible() && !ctx.focus());
  const unified=h("div", { id: "vo-unified-dashboard", class: "desk-grid" },
    h("div", { class: "desk-metrics" }, inboxSla.node, devSla.node, cost.node, people.node, health.node, names, connectorDetails), feed, side);
  arrange({ name: "desk", container: unified, key: el => el.classList[0],
    handle: "header, .desk-toolbar, .lead, summary, .desk-metric", halves: ".now, .inbox-feed",
    items: () => [...unified.querySelectorAll(".desk-metrics, .desk-kanban, .inbox-feed, .desk-actions, .pending-cancel, .now")] });
  root.append(officeMap.root);
  if (loadArea()==="all") root.append(unified);

  let version = 0;
  let lastStats = 0;
  let home, redrawHome=false;
  function visible() { return !document.hidden && !root.hidden; }
  let serviceVersion = 0;
  let connectorGroups = [];
  function connectorRows() {
    patchChildren(connectorDetails, connectorGroups.map(([title, items]) => h("section", {"data-key": title},
      h("b", {}, title), h("ul", {class: "bare", "aria-label": title}, ...items.map(c => h("li",
        {"data-key": c.id}, h("b", {}, c.title), " · ", c.state === "off" && c.enabled ? "не настроен"
          : c.login && c.state === "no_secret" ? "вход через браузер" : STATE_WORD[c.state],
        c.error && c.state !== "pending" ? " — " + c.error : ""))))), true);
  }
  function showConnectorDetails() {
    connectorDetails.hidden = !connectorDetails.hidden || !connectorGroups.length;
    health.node.setAttribute("aria-expanded", String(!connectorDetails.hidden));
    if (!connectorDetails.hidden) connectorRows();
  }
  function services() {
    if (loadArea()!=="all") return;
    const current = ++serviceVersion;
    spending(ctx).then(([area, today, month]) => {
      if (current !== serviceVersion) return;
      scope.data = "API · " + area;
      if (![today, month].some(Number.isFinite)) return cost.fail();
      cost.set(usd(today), usd(month) + " за месяц", "", null, "Сегодня UTC · " + usd(month) + " за месяц");
    }).catch(() => { if (current === serviceVersion) cost.fail(); });
    return refreshHub();
  }
  let hubVersion = 0;
  function refreshHub() {
    if (loadArea()!=="all") return;
    const current = ++hubVersion;
    return hubData().then(status => {
      if (current !== hubVersion) return;
      const connectors = status.categories.flatMap(group => group.connectors);
      const down = connectors.filter(c => c.state === "down");
      connectorGroups = [
        ["Не работают", down],
        ["Не подключены", connectors.filter(c => c.state === "off" || c.state === "no_secret")],
        ["Ждут проверки", connectors.filter(c => c.state === "pending")],
      ].filter(([, items]) => items.length);
      const note = [
        status.down && "Не работают: " + down.length,
        status.not_connected && "Не подключены: " + status.not_connected,
        status.pending && "Ждут проверки: " + status.pending,
      ].filter(Boolean).join(" · ");
      health.set(status.total ? status.ok + " из " + status.connected : "—",
        note || (status.total ? "Все работают" : "Нет подключений"),
        status.down ? "warn" : "", status.connected ? 100 * status.ok / status.connected : null,
        (note || "Работают из подключённых") + (connectorGroups.length ? ". Показать детали" : ""));
      if (!connectorGroups.length) {
        connectorDetails.hidden = true;
        health.node.setAttribute("aria-expanded", "false");
      } else if (!connectorDetails.hidden) connectorRows();
    }).catch(() => {
      if (current !== hubVersion) return;
      connectorGroups = [];
      connectorDetails.hidden = true;
      health.node.setAttribute("aria-expanded", "false");
      health.fail();
    });
  }
  let rosterData, entries;
  function roster(data) {
    rosterData = data;
    entries = [...new Map((data?.registrations || []).filter(connectedSession)
      .map(r => [r.reference, r])).values()];
    if (data) people.set(String(entries.length), "На связи", "", null, "На связи. Показать аккаунты и лимиты");
    else people.fail();
    if (!names.hidden) renderAccounts();
    history.update(data);
  }
  function renderAccounts() {
    if (!rosterData) return patchChildren(groups, [h("p", {}, "Реестр недоступен")]);
    const nodes = executorGroups(entries, rosterData.generated_at, ctx.openExecutor, rosterData.executors);
    patchChildren(groups, nodes.length ? nodes : [h("p", {}, "Сейчас никто не на связи")], true);
  }
  async function changed() {
    if (!visible()) return;
    officeMap.refresh();
    if (loadArea()!=="all") return true;
    const current = ++version;
    if (!home) home = homeView(queue, { open });
    else home.refresh({ keepInput: !redrawHome });
    redrawHome=false;
    if (Date.now() - lastStats > 5000) {
      lastStats = Date.now();
      updateStats(lastStats);
    }
    return updateFeed(current);
  }
  function updateStats(id) {
    schedule.refresh();
    overviewData().then(data => { if (lastStats === id) roster(data); })
      .catch(() => { if (lastStats === id) roster(null); });
    daySla().then(day => {
      if (lastStats !== id) return;
      for (const [tile, stage, label, goal] of [
        [inboxSla, day.inbox, "Получение → решение", 95],
        [devSla, day.development, "Готовность → приём", 90],
      ]) {
        if (!stage) { tile.fail(); continue; }
        const pct = stage.share_pct;
        const caption = label + " ≤" + stage.target_s + " с";
        tile.set(pct == null ? "—" : pct + "%", "≤" + stage.target_s + " с · 24 ч",
          pct != null && pct < goal ? "warn" : "", pct,
          "SLA · " + caption + " за сутки. " + (stage.total ? "В срок " + stage.within + " из " + stage.total : "Нет данных для расчёта"));
      }
    }).catch(() => { if (lastStats === id) { inboxSla.fail(); devSla.fail(); } });
  }
  async function updateFeed(current) {
    try {
      const { items, generated_at } = await api("activity");
      if (current !== version) return;
      const rows = items.map(e => entry(e, ctx));
      if (!rows.length) rows.push(h("li", { class: "no-activity" }, "Пока нет событий"));
      const first = events.scrollTop > 4 && [...events.children].find(el =>
        el.getBoundingClientRect().bottom > events.getBoundingClientRect().top);
      const top = first && first.getBoundingClientRect().top;
      patchChildren(events, rows, true);
      if (first?.isConnected) events.scrollTop += first.getBoundingClientRect().top - top;
      const note = "На " + clock.format(stamp(generated_at));
      if (hint.textContent !== note) hint.textContent = note;
    } catch {
      if (current === version) hint.textContent = "Не обновлено";
      return false;
    }
  }
  function show() {
    if (visible()) { services(); changed(); }
  }
  document.addEventListener("visibilitychange", show);
  setInterval(show, 60000);
  function areaChanged() {
    lastStats=0; version++; serviceVersion++; hubVersion++;
    if (loadArea()==="all") {
      if(!unified.isConnected){root.append(unified);redrawHome=true;}
    } else {
      suspendInboxFeed();
      unified.remove();
    }
    officeMap.areaChanged();
    if(visible())show();
  }
  /** Сменилось присутствие: перечитать только исполнителей, без паузы между обновлениями сводки. */
  function presenceChanged() {
    if (!visible()) return;
    const map = officeMap.presenceChanged();
    if (loadArea()!=="all") return map;
    lastStats = Date.now();
    const id = lastStats;
    return Promise.all([map, overviewData().then(data => { if (lastStats === id) roster(data); }).catch(() => {})]);
  }
  return {show,changed,presenceChanged,refreshHub,inboxChanged:()=>officeMap.refresh(),areaChanged};
}
