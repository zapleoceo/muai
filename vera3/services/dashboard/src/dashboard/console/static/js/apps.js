/** Реестр приложений Vera OS: кнопка в доке, окно и его разделы в боковой панели.
 * Разделы Офиса — наши экраны (`views/`): монтируются один раз и живут, пока открыто окно,
 * поэтому набранный текст не теряется при переключении. Разделы Брокера, Веры и Агентов
 * рисуются заново модулями Vera Studio (`static/js/views/`). Ключ раздела уникален на всё
 * приложение: он же адрес в `#hash` (`#tasks`, `#settings`, `#hub`). */
import { snifferRoute } from "./sniffer-route.js";

// Окно загружает код только выбранного раздела. Пока модуль в пути,
// изменения и переходы адресуются тому же экземпляру представления.
const sheets = new Map();
export function style(name) {
  if (!name) return;
  if (Array.isArray(name)) return Promise.all(name.map(style));
  if (sheets.has(name)) return sheets.get(name);
  const link = document.createElement("link");
  link.rel = "stylesheet";
  link.href = "static/css/" + name + ".css";
  const ready = new Promise((resolve, reject) => {
    link.onload = resolve;
    link.onerror = () => { sheets.delete(name); link.remove(); reject(new Error("Не удалось загрузить оформление")); };
  });
  sheets.set(name, ready);
  document.head.append(link);
  return ready;
}

function lazy(load, key, css) {
  return (root, ctx) => {
    let ready;
    function mount() {
      if (!ready) {
        root.textContent = "Загрузка…";
        ready = Promise.all([load(), style(css)]).then(([mod]) => mod[key](root, ctx)).catch(() => {
          ready = null;
          const retry = document.createElement("button");
          retry.textContent = "Повторить загрузку";
          retry.onclick = mount;
          root.replaceChildren(retry);
        });
      }
      return ready;
    }
    mount();
    return {
      refresh: opts => mount().then(view => view?.refresh?.(opts)),
      aim: params => mount().then(view => view?.aim?.(params)),
    };
  };
}

const connectorsView = lazy(() => import("./views/connectors.js"), "connectorsView", "connectors");
const inboxView = lazy(() => import("./views/inbox.js"), "inboxView", "inbox");
const proposalsView = lazy(() => import("./views/prompt-proposals.js"), "proposalsView", "prompt-proposals");
const guardLogView = lazy(() => import("./views/settings.js"), "guardLogView");
const agentUsageView = lazy(() => import("./views/agent-usage.js"), "agentUsage", "agent-usage");
const agentsScreenView = lazy(() => import("./views/agents-screen.js"), "agentsView", ["agents-screen", "agents-orbit", "agents-settings"]);
const agentsNowView = lazy(() => import("./views/agents-now.js"), "agentsNowView", "agents-now");
const sitesView = lazy(() => import("./views/sites.js"), "sitesView");
const slaView = lazy(() => import("./views/sla.js"), "slaView");
const projectsView = lazy(() => import("./views/office-projects.js"), "projectsView", "office-projects");
const tasksView = lazy(() => import("./views/tasks.js"), "tasksView", "kanban");
const telemetryView = lazy(() => import("./views/office-telemetry.js"), "telemetryView", "office-telemetry");
const officeJournalView = lazy(() => import("./views/office-journal.js"), "officeJournalView", "office-journal");
const financeView = lazy(() => import("./views/finance.js"), "financeView", "finance");
const teamView = async (...args) => {
  const [mod] = await Promise.all([import("./views/staff.js"), style("agents")]);
  return mod.teamView(...args);
};
const brokerAdmin = lazy(() => import("./views/broker-admin.js"), "brokerAdmin", "broker-admin");
const brokerQueues = lazy(() => import("./views/broker-queues.js"), "brokerQueues", "broker-queues");
const brokerRequests = lazy(() => import("./views/broker-requests.js"), "brokerRequests", "broker-requests");
const brokerProviders = lazy(() => import("./views/broker-providers.js"), "brokerProviders");
const brokerModels = lazy(() => import("./views/broker-models.js"), "brokerModels", "broker-models");
const brokerSubscriptions = lazy(() => import("./views/broker-subscriptions.js"), "brokerSubscriptions", "broker-subscriptions");
const brokerView = async (...args) => (await import("./views/broker.js")).brokerView(...args);
const searchView = lazy(() => import("./views/vera-search.js"), "searchView", "vera");
const eventsView = lazy(() => import("./views/vera-events.js"), "eventsView", "vera");
const familyView = lazy(() => import("./views/family.js"), "familyView", "family");
const peopleView = lazy(() => import("./views/vera-people.js"), "peopleView", "vera-network");
const dupesView = lazy(() => import("./views/vera-dupes.js"), "dupesView", "vera");
const approvalsView = lazy(() => import("./views/vera-approvals.js"), "approvalsView", "vera");
const progressView = lazy(() => import("./views/vera-progress.js"), "progressView", "vera");
const hubEditView = lazy(() => import("./views/vera-hub-edit.js"), "hubEditView", "vera");
const connectView = lazy(() => import("./views/vera-connect.js"), "connectView", "vera");
const snifferView = lazy(() => import("./views/sniffer.js"), "snifferView", "sniffer");
const veraView = async (...args) => (await import("./views/vera.js")).veraView(...args);

export const APPS = {
  office: {
    title: "Офис",
    symbol: "tasks",
    sections: [
      ["inbox", "Входящие", "jobs", inboxView],
      ["tasks", "Задачи", "tasks", tasksView],
      ["agents-now", "Сейчас", "gauge", agentsNowView],
      ["projects", "Проекты", "zones", projectsView],
      ["prompt-proposals", "Предложения правил", "edit", proposalsView],
      ["connectors", "Коннекторы", "links", connectorsView],
      ["sla", "SLA", "gauge", slaView],
      ["office-telemetry", "Дашборд", "gauge", telemetryView],
      ["office-journal", "Журнал работы", "clock", officeJournalView],
      ["events", "Журнал правил", "jobs", guardLogView],
      ["sites", "Сайты", "globe", sitesView],
    ],
  },
  team: {
    title: "Агенты",
    symbol: "team",
    render: teamView,
    sections: [
      ["agents-live", "Карта связей", "team", agentsScreenView],
      ["agent-usage", "Расходы агентов", "jobs", agentUsageView],
      ["schedule", "Расписание", "clock"], ["approvals", "Согласования", "check"],
      ["access", "Доступ агентов", "overview"], ["policy", "Правила", "settings"], ["log", "История запусков", "jobs"],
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
      ["vera-search", "Поиск", "search", searchView], ["vera-events", "События", "jobs", eventsView],
      ["family-tree", "Семейное дерево", "team", familyView],
      ["vera-people", "Люди", "team", peopleView], ["vera-dupes", "Дубли", "overview", dupesView],
      ["vera-approvals", "Согласования", "check", approvalsView],
      ["hub", "Хаб MCP", "zones"], ["hublog", "Вызовы хаба", "clock"], ["connected", "Подключения", "lock"],
      ["vera-hub-edit", "Настройка хаба", "edit", hubEditView], ["sniffer", "SnifferBot", "search", snifferView],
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
  hublog: "hub", connected: "hub", "vera-hub-edit": "hub",
};
export const parentOf = key => PARENT[key] ?? key;

// Удалённые разделы. Сохранённые ссылки открывают их замену.
export const MOVED = new Map([["people", "agents-live"], ["executors", "agents-live"], ["cloudflare", "sites"]]);

// Старые ссылки и переходы из профилей Studio продолжают работать вне общего меню.
const legacyTeam = [
  ["department", "Команда", "team"], ["disconnected", "Отключились", "clock"],
  ["org", "Проекты", "zones"], ["duties", "Роли и дежурства", "links"],
  ["dispatch", "Журнал агентов", "jobs"], ["tools", "Инструменты", "settings"],
  ["knowledge", "Центр правды", "links"], ["flows", "Процессы", "links"],
];
const studioOnly = new Set(["approvals", "access", "policy", "log"]);
export const menuSections = (id, enabled) => APPS[id].sections.filter(
  ([key]) => key !== "sla" && (id !== "team" || enabled || !studioOnly.has(key)));

export const sectionOf = (id, section) => APPS[id].sections.find(([key]) => key === section)
  ?? (id === "team" ? legacyTeam.find(([key]) => key === section) : undefined);

export const appOf = (section) => Object.keys(APPS).find(id => sectionOf(id, section));

/** Разбор `#hash`: `task:комната:id` — карточка задачи; ключ раздела; имя приложения; старые адреса сохраняются. */
export function parseRoute(key) {
  if (["home", "summary", "desktop"].includes(key)) return { desktop: true };
  key = MOVED.get(key) ?? key;
  if (key === "settings") key = "events";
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
  // `#finance:sources`, `#finance:feed`… — прежние вкладки Финансов; экран сам выберет их новое место.
  const finance = /^finance:([a-z]{1,20})$/.exec(key);
  if (finance) return { app: "finance", section: "finance", params: { tab: finance[1], routeKey: "finance" } };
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
