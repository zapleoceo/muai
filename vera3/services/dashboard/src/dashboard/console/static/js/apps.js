/** Реестр приложений Vera OS: кнопка в доке, окно и его разделы в боковой панели.
 * Разделы Офиса — наши экраны (`views/`): монтируются один раз и живут, пока открыто окно,
 * поэтому набранный текст не теряется при переключении. Разделы Брокера, Веры и Агентов
 * рисуются заново модулями Vera Studio (`static/js/views/`). Ключ раздела уникален на всё
 * приложение: он же адрес в `#hash` (`#tasks`, `#connectors`). */
import { foreignBuild } from "./api.js";
import { snifferRoute } from "./sniffer-route.js";

// Окно загружает код только выбранного раздела. Пока модуль в пути,
// изменения и переходы адресуются тому же экземпляру представления.
const sheets = new Map();
const loadedAssets = new Set();
const styleURL = name => new URL("../css/" + name + ".css", import.meta.url).href;
export function style(name) {
  if (!name) return;
  if (Array.isArray(name)) return Promise.all(name.map(style));
  if (sheets.has(name)) return sheets.get(name);
  const link = document.createElement("link");
  link.rel = "stylesheet";
  link.href = styleURL(name);
  const ready = new Promise((resolve, reject) => {
    link.onload = () => { loadedAssets.add(link.href); resolve(); };
    link.onerror = () => { sheets.delete(name); link.remove(); reject(new Error("Не удалось загрузить оформление")); };
  });
  sheets.set(name, ready);
  document.head.append(link);
  return ready;
}

const CODE_MS = 30000;

/** Код и оформление раздела со сроком: зависший импорт сам не заканчивается. `code` у ошибки — не загрузился сам код. */
export function arrive(module, css) {
  let timer;
  const late = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error("Сервер не ответил за 30 с.")), CODE_MS);
  });
  return Promise.race([Promise.all([module, style(css)]), late]).then(([mod]) => mod, (error) => {
    throw Object.assign(new Error(error.message, { cause: error }), { code: true });
  }).finally(() => clearTimeout(timer));
}

/** Раздел не загрузился: причина и кнопка. Повтор того же импорта браузер берёт из памяти и снова отвечает
 * ошибкой, поэтому помогает только новая страница. Раздел сохраняется в адресе. */
export function reloadPage(error) {
  const again = document.createElement("button");
  again.type = "button";
  again.className = "plain";
  again.textContent = "Обновить страницу";
  again.onclick = () => location.reload();
  const said = document.createElement("p");
  said.textContent = "Раздел не загрузился.";
  const why = document.createElement("p");
  why.setAttribute("role", "alert");
  why.textContent = !error?.code ? "Ошибка раздела: " + (error?.message || "причина неизвестна")
    : /^(Сервер|Не удалось)/.test(error.message) ? error.message : "Код раздела не пришёл. Проверьте соединение.";
  if (error?.code) foreignBuild().then((foreign) => { if (foreign) why.textContent = "Пульт обновился."; });
  const panel = document.createElement("div");
  panel.className = "empty";
  panel.append(said, why, again);
  return panel;
}

/** Раздел без своего экрана: рисуется заново. */
const assets = (path, css) => [new URL(path, import.meta.url).href, ...[css].flat().filter(Boolean).map(styleURL)];
const codeFor = path => import(path).then(mod => {
  loadedAssets.add(new URL(path, import.meta.url).href);
  return mod;
});
const drawn = (path, key, css) => Object.assign(
  async (ctx, section, visible) => {
    const mod = await arrive(codeFor(path), css);
    if (visible()) return mod[key](ctx, section);
  }, { assets: () => assets(path, css) });

function lazy(path, key, css) {
  return Object.assign((root, ctx) => {
    let code, view, disposed = false;
    const visible = () => !disposed && root.isConnected && !root.closest("[hidden]");
    function mount() {
      if (!code) {
        root.textContent = "Загрузка…";
        code = arrive(codeFor(path), css);
      }
      return code.then(mod => {
        if (visible()) return view ??= mod[key](root, ctx);
      }).catch(error => { if (visible()) root.replaceChildren(reloadPage(error)); });
    }
    return {
      ready: mount().then(view => view?.ready),
      refresh: opts => view ? view.refresh?.(opts) : mount().then(mounted => mounted?.ready),
      aim: params => mount().then(view => view?.aim?.(params)),
      dispose() {
        disposed = true;
        (view?.dispose ?? view?.destroy)?.call(view);
      },
    };
  }, { assets: () => assets(path, css) });
}

const connectorsView = lazy("./views/connections.js", "connectionsView", ["connectors", "vera"]);
const agentAccessView = lazy("./views/agent-access.js", "agentAccessView", ["vera", "agent-access"]);
const inboxView = lazy("./views/inbox.js", "inboxView", "inbox");
const agentUsageView = lazy("./views/agent-usage.js", "agentUsage", "agent-usage");
const agentsScreenView = lazy("./views/agents-screen.js", "agentsView", ["agents-screen", "agents-settings", "agent-access", "agent-directory", "agent-facts", "agent-catalog"]);
const automationView = lazy("./views/automation.js", "automationView", "automation");
const slaView = lazy("./views/sla.js", "slaView");
const projectsView = lazy("./views/office-projects.js", "projectsView", "office-projects");
const tasksView = lazy("./views/tasks.js", "tasksView", "kanban");
const officeJournalView = lazy("./views/office-journal.js", "officeJournalView", "journal");
const financeView = lazy("./views/finance.js", "financeView", "finance");
const studioRuns = lazy("./views/studio-runs.js", "studioRuns", "agents");
const teamView = drawn("./views/staff.js", "teamView", "agents");
const brokerAdmin = lazy("./views/broker-admin.js", "brokerAdmin", "broker-admin");
const brokerQueues = lazy("./views/broker-queues.js", "brokerQueues", "broker-queues");
const brokerRequests = lazy("./views/broker-requests.js", "brokerRequests", "broker-requests");
const brokerProviders = lazy("./views/broker-providers.js", "brokerProviders");
const brokerModels = lazy("./views/broker-models.js", "brokerModels", "broker-models");
const brokerSubscriptions = lazy("./views/broker-subscriptions.js", "brokerSubscriptions", "broker-subscriptions");
const brokerView = drawn("./views/broker.js", "brokerView");
const searchView = lazy("./views/vera-search.js", "searchView", "vera");
const wikiView = lazy("./views/vera-wiki.js", "wikiView", "vera");
const eventsView = lazy("./views/vera-events.js", "eventsView", "vera");
const peopleView = lazy("./views/vera-people.js", "peopleView", "vera-map");
const dupesView = lazy("./views/vera-dupes.js", "dupesView", "vera");
const approvalsView = lazy("./views/vera-approvals.js", "approvalsView", "vera");
const progressView = lazy("./views/vera-progress.js", "progressView", "vera");
const connectView = lazy("./views/vera-connect.js", "connectView", "vera");
const snifferView = lazy("./views/sniffer.js", "snifferView", "sniffer");
const veraView = drawn("./views/vera.js", "veraView");

export const APPS = {
  office: {
    title: "Офис",
    symbol: "tasks",
    sections: [
      ["inbox", "Входящие", "jobs", inboxView],
      ["tasks", "Задачи", "tasks", tasksView],
      ["projects", "Проекты", "zones", projectsView],
      ["connectors", "Коннекторы", "links", connectorsView], ["agent-access", "Доступ агентов", "lock", agentAccessView],
      ["sla", "SLA", "gauge", slaView],
      ["office-journal", "Журнал работы", "clock", officeJournalView],
    ],
  },
  team: {
    title: "Агенты",
    symbol: "team",
    render: teamView,
    sections: [
      ["agents-live", "Агенты и доступы", "team", agentsScreenView],
      ["agent-usage", "Расходы агентов", "jobs", agentUsageView],
      ["schedule", "Расписание", "clock"], ["automation", "Автоматизация", "settings", automationView],
      ["log", "История запусков", "jobs", studioRuns],
    ],
  },
  broker: {
    title: "Брокер",
    symbol: "broker",
    render: brokerView,
    sections: [
      ["usage", "Обзор", "broker"],
      ["broker-requests", "Запросы", "jobs", brokerRequests],
      ["broker-admin", "Проекты", "zones", brokerAdmin],
      ["pool", "Провайдеры", "cloud", brokerProviders],
      ["broker-models", "Мои модели", "plus", brokerModels],
      ["models", "Модели", "zones"],
      ["assignment", "Назначения Studio", "team"],
      ["broker-subscriptions", "Подписки", "exec", brokerSubscriptions],
      ["queues", "Цепочки", "links", brokerQueues],
    ],
  },
  finance: {
    title: "Финансы", symbol: "wallet",
    sections: [["finance", "Финансы", "wallet", financeView]],
  },
  vera: {
    title: "Вера",
    symbol: "vera",
    render: veraView,
    sections: [
      ["sources", "Источники", "links"], ["processing", "Оповещения и очередь", "settings"],
      ["vera-progress", "Ход разбора", "gauge", progressView], ["vera-connect", "Подключить источник", "plus", connectView],
      ["vera-search", "Поиск", "search", searchView], ["vera-wiki", "Wiki", "zones", wikiView],
      ["vera-events", "События", "jobs", eventsView],
      ["vera-people", "Люди", "team", peopleView], ["vera-dupes", "Дубли", "overview", dupesView],
      ["vera-approvals", "Согласования", "check", approvalsView],
      ["sniffer", "SnifferBot", "search", snifferView],
    ],
  },
};

// В адресной строке, поиске и мобильном списке доступны и вложенные разделы.
const PARENT = {
  sla: "tasks",
  department: "agents-live", disconnected: "agents-live",
  org: "agents-live", duties: "agents-live",
  models: "pool", assignment: "pool",
  processing: "sources", "vera-progress": "sources", "vera-connect": "sources",
  "agent-access": "connectors",
};
export const parentOf = key => PARENT[key] ?? key;

// Удалённые разделы. Сохранённые ссылки открывают их замену.
export const MOVED = new Map([["people", "agents-live"], ["executors", "agents-live"], ["agents-now", "tasks"],
  ["office-telemetry", "sla"], ["cloudflare", "connectors"], ["sites", "connectors"],
  ["hub", "connectors"], ["connected", "connectors"], ["vera-hub-edit", "connectors"], ["hublog", "connectors"]]);
// Прежний раздел стал блоком «Подключений»: ссылка ведёт прямо к нему.
const BLOCKS = new Map([["sites", "sites"], ["cloudflare", "sites"],
  ["hub", "hub"], ["connected", "hub"], ["vera-hub-edit", "hub"], ["hublog", "hublog"]]);

// Старые ссылки и переходы из профилей Studio продолжают работать вне общего меню.
const legacyTeam = [
  ["department", "Команда", "team"], ["disconnected", "Отключились", "clock"],
  ["org", "Проекты", "zones"], ["duties", "Роли и дежурства", "links"],
  ["dispatch", "Журнал агентов", "jobs"], ["tools", "Инструменты", "settings"],
  ["knowledge", "Центр правды", "links"], ["flows", "Процессы", "links"],
];
const studioOnly = new Set(["access", "log"]);
export const menuSections = (id, enabled) => APPS[id].sections.filter(
  ([key]) => key !== "sla" && (id !== "team" || enabled || !studioOnly.has(key)));

export const sectionOf = (id, section) => APPS[id].sections.find(([key]) => key === section)
  ?? (id === "team" ? legacyTeam.find(([key]) => key === section) : undefined);

export const appOf = (section) => Object.keys(APPS).find(id => sectionOf(id, section));

/** Те же адреса, которые запрашивает обычный переход. Вложение модуля здесь не выполняется. */
export function sectionAssets(app, section) {
  const spec = APPS[app];
  if (!spec) return [];
  const candidates = (sectionOf(app, section ?? spec.sections[0][0])?.[3] ?? spec.render)?.assets;
  return candidates?.().filter(url => !loadedAssets.has(url)) ?? [];
}

/** Разбор `#hash`: `task:комната:id` — карточка задачи; ключ раздела; имя приложения; старые адреса сохраняются. */
export function parseRoute(key) {
  if (["home", "summary", "desktop"].includes(key)) return { desktop: true };
  if (key === "family-tree") return { app: "vera", section: "vera-wiki", params: { ownerPage: true, routeKey: key } };
  if (BLOCKS.has(key)) return { app: "office", section: "connectors", params: { key: BLOCKS.get(key) } };
  if (key === "templates" || key === "agents-live:templates")
    return {app:"team", section:"agents-live",params:{templates:true,routeKey:"agents-live"}};
  if (key === "policy") return {app:"team", section:"agents-live",params:{studioPolicy:true,routeKey:"agents-live"}};
  if (key === "prompt-proposals" || key.startsWith("prompt-proposals:"))
    return {app:"office", section:"inbox", params:{proposal:key.slice(17) || true,
      routeKey:key === "prompt-proposals" ? "inbox" : key}};
  if (key === "approvals") return {app:"office", section:"inbox", params:{transfers:true, routeKey:"inbox"}};
  if (key.startsWith("studio-run:"))
    return {app:"team", section:"log", params:{run:key.slice(11), routeKey:key}};
  key = MOVED.get(key) ?? key;
  if (key === "settings" || key === "events") key = "office";  // убранный раздел
  if (["broker-holds", "broker-audit", "broker-settings", "jobs"].includes(key)) key = "broker-requests";
  const inbox = /^inbox:([1-9][0-9]{0,18})$/.exec(key);
  if (inbox && BigInt(inbox[1]) <= 9223372036854775807n)
    return { app: "office", section: "inbox", params: { question: inbox[1], routeKey: key } };
  const event = /^event:([1-9][0-9]{0,18})$/.exec(key);
  if (event && BigInt(event[1]) <= 9223372036854775807n) return { eventId: event[1] };
  const sniffer = snifferRoute(key);
  if (sniffer?.page === "session") {
    return { app: "team", section: "agents-live", params: { agent: "sniffer", routeKey: "agents-live" } };
  }
  if (sniffer) return { app: "vera", section: "sniffer", params: sniffer };
  if (key === "access") return { app:"team", section:"agents-live", params:{access:true,routeKey:"agents-live"} };
  if (key === "agents-live:dispatcher")
    return { app: "team", section: "agents-live", params: { agent: "dispatcher", routeKey: key } };
  if (key.startsWith("task:")) {
    const [, room, ...rest] = key.split(":");
    const taskId = rest.join(":");
    return room && taskId ? { app: "office", task: { room, taskId } } : null;
  }
  if (Object.hasOwn(APPS, key)) return { app: key, section: null };
  const app = appOf(key);
  return app ? { app, section: key } : null;
}
