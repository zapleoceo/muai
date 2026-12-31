/** Стол пользуется тем же потоком событий и кэшем, что и открытые окна. */
import { arrange } from "./arrange.js";
import { h, icon, toast, usd } from "../kit.js";
import { spending } from "../views/owner-usage.js";
import { openSpending } from "../views/broker-usage.js";
import { patchChildren } from "../patch.js";
import { daySla, hubData, deskOverviewData } from "../store.js";
import { duration } from "../format.js";
import { presenceWord } from "../views/agent-presence.js";
import { virtualOffice } from "./virtual-office.js";
import { serverLoad } from "./server-load.js";
import { gantt } from "./gantt.js";
import { readShown } from "../visible.js";
import { homeView } from "../views/home.js";
import { accountHeader, accountOf, confirmedExecutors, connectedSession, linkedExecutors } from "./accounts.js";

// Плитки, исполнители и Гант: событий бывает по два десятка в минуту, перечитывать их на каждое незачем.
const PAUSE = 15_000;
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
  const asks = h("div", { class: "ov desk-asks", "data-view": "summary" });
  const officeMap = virtualOffice(ctx);
  const load = serverLoad();
  const unified=h("div", { id: "vo-unified-dashboard", class: "desk-grid" },
    h("div", { class: "desk-metrics" }, cost.node, people.node, health.node, names, connectorDetails),
    sla, schedule.root, load.root);
  arrange({ name: "desk", container: unified, key: el => el.classList[0],
    handle: "header, summary, .desk-metric", fail: toast,
    items: () => [...unified.querySelectorAll(".desk-metrics, .desk-sla, .server-load")] });
  root.append(asks, officeMap.root, unified);

  homeView(asks, root);
  const metrics = unified.querySelector(".desk-metrics");
  readShown(metrics, () => deskOverviewData().then(showRoster, error => { showRoster(null); throw error; }),
    { topics: ["presence", "tasks"], pause: PAUSE });
  // Ниже сцены: читаются, когда она получила свои данные, и только на экране.
  officeMap.first.then(() => {
    readShown(metrics, readSpending);
    readShown(metrics, refreshHub, { topics: ["hub"] });
    readShown(sla, readSla, { topics: ["tasks", "inbox"], pause: PAUSE });
    readShown(schedule.root, schedule.refresh, { topics: ["tasks"], pause: PAUSE });
    readShown(unified, load.refresh);
  });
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
  function readSpending() {
    return spending(ctx).then(([area, today, month]) => {
      scope.data = "API · " + area;
      if (![today, month].some(Number.isFinite)) return cost.fail();
      cost.set(usd(today), usd(month) + " за месяц", "", null, "Сегодня UTC · " + usd(month) + " за месяц");
    }).catch(error => { cost.fail(); throw error; });
  }
  function refreshHub() {
    return hubData().then(status => {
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
    }).catch(error => {
      connectorGroups = [];
      connectorDetails.hidden = true;
      health.node.setAttribute("aria-expanded", "false");
      health.fail();
      throw error;
    });
  }
  let rosterData, entries;
  function showRoster(data) {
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
  function readSla() {
    return daySla().then(day => {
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
    }).catch(error => { inboxSla.fail(); devSla.fail(); throw error; });
  }
  /** Пришли недостающие имена: сцена и график берут прежние данные. */
  function renamed() {
    officeMap.renamed();
    void schedule.refresh();
  }
  return {renamed};
}
