/** Стол пользуется тем же потоком событий и кэшем, что и открытые окна. */
import { arrange } from "./arrange.js";
import { api, h, icon, toast, usd } from "../kit.js";
import { spending } from "../views/owner-usage.js";
import { openSpending } from "../views/broker-usage.js";
import { patchChildren } from "../patch.js";
import { activityFeed, daySla, hubData, overviewData } from "../store.js";
import { actorName } from "../ui.js";
import { duration } from "../format.js";
import { presenceWord } from "../views/agent-presence.js";
import { virtualOffice } from "./virtual-office.js";
import { serverLoad } from "./server-load.js";
import { gantt } from "./gantt.js";
import { homeView } from "../views/home.js";
import { inboxFeedWidget } from "../views/inbox-feed.js";
import { accountHeader, accountOf, confirmedExecutors, connectedSession, linkedExecutors } from "./accounts.js";

// Плитки, исполнители и Гант: событий бывает по два десятка в минуту, перечитывать их на каждое незачем.
const STATS_MS = 15_000;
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
  const name = (event.agent && actorName(event)) || "Офис";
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

export function widgets(ctx) {
  const root = document.getElementById("launcher");
  const scope = document.createTextNode("Расходы API");
  const cost = metric(scope, "wallet", () => openSpending(ctx));
  const inboxSla = metric("Входящие", "gauge", () => ctx.open("sla"));
  const devSla = metric("Разработка", "exec", () => ctx.open("sla"));
  const sla = h("section", { class: "desk-sla", "aria-label": "SLA" },
    h("header", {}, h("h2", {}, "SLA")), h("div", { class: "desk-sla-stages" }, inboxSla.node, devSla.node));
  const schedule = gantt(ctx);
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
  const asks = h("div", { class: "ov desk-asks", "data-view": "summary" });
  const feed = h("section", { class: "now" },
    h("header", {}, h("h2", {}, "Сейчас в Офисе"), hint), events);
  const side = h("section", { class: "desk-side" }, schedule.root);
  const officeMap = virtualOffice(ctx, () => visible() && !ctx.focus());
  const load = serverLoad(() => visible() && !ctx.focus());
  const unified=h("div", { id: "vo-unified-dashboard", class: "desk-grid" },
    h("div", { class: "desk-metrics" }, cost.node, people.node, health.node, names, connectorDetails),
    sla, feed, side, load.root);
  arrange({ name: "desk", container: unified, key: el => el.classList[0],
    handle: "header, summary, .desk-metric", halves: ".now, .inbox-feed", fail: toast,
    items: () => [...unified.querySelectorAll(".desk-metrics, .desk-sla, .inbox-feed, .now, .server-load")] });
  root.append(asks, officeMap.root, unified);

  let version = 0;
  let feedData;
  let lastStats = 0;
  let statsTimer = null;
  let rosterVersion = 0;
  let home;
  function visible() { return !document.hidden && !root.hidden && !root.hasAttribute("data-covered"); }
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
      health.set(status.total ? status.ok + " из " + status.total : "—",
        note || (status.total ? "Все работают" : "Нет подключений"),
        status.down ? "warn" : "", status.total ? 100 * status.ok / status.total : null,
        (status.total ? "Работают " + status.ok + " из " + status.total : "Нет подключений") +
          (note ? ". " + note : "") + (connectorGroups.length ? ". Показать детали" : ""));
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
  }
  function renderAccounts() {
    if (!rosterData) return patchChildren(groups, [h("p", {}, "Реестр недоступен")]);
    const nodes = executorGroups(entries, rosterData.generated_at, ctx.openExecutor, rosterData.executors);
    patchChildren(groups, nodes.length ? nodes : [h("p", {}, "Сейчас никто не на связи")], true);
  }
  async function changed({reloadFeed = true} = {}) {
    if (!visible()) return;
    officeMap.refresh();
    if (!home) {
      // Лента читает входящие сама, поэтому появляется вместе с первым показом стола.
      side.append(inboxFeedWidget(root));
      home = homeView(asks);
    }
    else home.refresh({ keepInput: true });
    statsSoon();
    if (reloadFeed) return updateFeed(++version);
    if (feedData) paintFeed(feedData);
  }
  /** Первый раз сразу, дальше не чаще STATS_MS. Событие внутри паузы не теряется: чтение будет в её конце. */
  function statsSoon() {
    if (statsTimer !== null) return;
    const wait = lastStats + STATS_MS - Date.now();
    if (wait > 0) {
      statsTimer = setTimeout(() => { statsTimer = null; if (visible()) statsSoon(); }, wait);
      return;
    }
    lastStats = Date.now();
    updateStats(lastStats);
  }
  /** У исполнителей свой счётчик: их перечитывают чаще, чем плитки сводки, и ответ плиток не должен пропасть. */
  function refreshRoster() {
    const current = ++rosterVersion;
    return overviewData().then(data => { if (rosterVersion === current) roster(data); },
      error => { if (rosterVersion === current) throw error; });
  }
  function updateStats(id) {
    schedule.refresh();
    refreshRoster().catch(() => roster(null));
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
  function paintFeed({items, generated_at}) {
    const rows = items.map(e => entry(e, ctx));
    if (!rows.length) rows.push(h("li", { class: "no-activity" }, "Пока нет событий"));
    const first = events.scrollTop > 4 && [...events.children].find(el =>
      el.getBoundingClientRect().bottom > events.getBoundingClientRect().top);
    const top = first && first.getBoundingClientRect().top;
    patchChildren(events, rows, true);
    if (first?.isConnected) events.scrollTop += first.getBoundingClientRect().top - top;
    const note = "На " + clock.format(stamp(generated_at));
    if (hint.textContent !== note) hint.textContent = note;
  }
  async function updateFeed(current) {
    try {
      const data = await activityFeed(() => api("activity"));
      if (current !== version) return;
      feedData = data;
      paintFeed(data);
    } catch {
      if (current === version) hint.textContent = "Не обновлено";
      return false;
    }
  }
  function show() {
    if (visible()) { load.refresh(); services(); changed(); }
  }
  document.addEventListener("visibilitychange", show);
  setInterval(show, 60000);
  /** Сменилось присутствие: перечитать только исполнителей, без паузы между обновлениями сводки. */
  function presenceChanged() {
    if (!visible()) return;
    return Promise.all([officeMap.presenceChanged(), refreshRoster().catch(() => {})]);
  }
  /** Пришли недостающие имена: график берёт прежние данные из кэша. */
  function renamed() {
    if (!visible()) return;
    schedule.refresh();
    return changed({reloadFeed: false});
  }
  return {show,changed,renamed,presenceChanged,refreshHub,inboxChanged:()=>officeMap.refresh()};
}
