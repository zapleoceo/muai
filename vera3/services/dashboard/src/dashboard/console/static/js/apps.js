/** Реестр приложений Vera OS: кнопка в доке, окно и его разделы в боковой панели.
 * Разделы Офиса — наши экраны (`views/`): монтируются один раз и живут, пока открыто окно,
 * поэтому набранный текст не теряется при переключении. Разделы Брокера, Веры и Агентов
 * рисуются заново модулями Vera Studio (`static/studio/`). Ключ раздела уникален на всё
 * приложение: он же адрес в `#hash` (`#tasks`, `#settings`, `#hub`). */
import { brokerView } from "../studio/broker.js";
import { teamView } from "../studio/staff.js";
import { veraView } from "../studio/vera.js";
import { connectorsView } from "./views/connectors.js";
import { executorsView } from "./views/executors.js";
import { inboxView } from "./views/inbox.js";
import { guardLogView, settingsView } from "./views/settings.js";
import { sitesView } from "./views/sites.js";
import { slaView } from "./views/sla.js";
import { tasksView } from "./views/tasks.js";

export const APPS = {
  office: {
    title: "Офис",
    symbol: "tasks",
    sections: [
      ["inbox", "Входящие", "jobs", inboxView],
      ["tasks", "Задачи", "tasks", tasksView],
      ["connectors", "Коннекторы", "links", connectorsView],
      ["executors", "Исполнители", "exec", executorsView],
      ["sla", "SLA", "gauge", slaView],
      // ключ `settings` — у прежнего окна «Настройки» с правилами: старые ссылки `#settings` ведут сюда
      ["settings", "Правила", "settings", settingsView],
      ["events", "Журнал правил", "jobs", guardLogView],
      ["sites", "Сайты", "globe", sitesView],
    ],
  },
  team: {
    title: "Агенты",
    symbol: "team",
    render: teamView,
    sections: [
      ["department", "Команда", "overview"], ["people", "Штат", "team"], ["org", "Структура", "zones"],
      ["dispatch", "Журнал агентов", "jobs"], ["duties", "Обязанности", "links"],
      ["tools", "Инструменты", "settings"], ["knowledge", "Центр правды", "links"],
      ["flows", "Процессы", "links"],
      ["schedule", "Расписание", "clock"], ["approvals", "Согласования", "check"],
      ["access", "Доступ агентов", "overview"], ["policy", "Правила", "settings"], ["log", "История запусков", "jobs"],
    ],
  },
  broker: {
    title: "Брокер",
    symbol: "broker",
    render: brokerView,
    sections: [
      ["usage", "Расходы", "broker"], ["models", "Модели", "zones"], ["assignment", "Назначения", "team"],
      ["jobs", "Запуски", "jobs"], ["pool", "Ключи и лимиты", "settings"],
    ],
  },
  vera: {
    title: "Вера",
    symbol: "vera",
    render: veraView,
    sections: [
      ["sources", "Источники", "links"], ["processing", "Обработка", "settings"], ["hub", "Хаб MCP", "zones"],
      ["hublog", "Вызовы хаба", "clock"], ["connected", "Подключения", "lock"],
    ],
  },
};

// В адресной строке, поиске и мобильном списке доступны и вложенные разделы.
const PARENT = {
  sla: "executors", events: "settings",
  people: "department", org: "department", policy: "department", access: "tools",
  schedule: "flows", approvals: "flows", log: "flows", assignment: "models",
  processing: "sources", hublog: "hub", connected: "hub",
};
export const parentOf = key => PARENT[key] ?? key;

export const appOf = (section) => Object.keys(APPS).find((id) => APPS[id].sections.some(([key]) => key === section));

export const sectionOf = (id, section) => APPS[id].sections.find(([key]) => key === section);

/** Разбор `#hash`: `task:комната:id` — карточка задачи; ключ раздела; имя приложения; старые адреса сохраняются. */
export function parseRoute(key) {
  if (["home", "summary", "desktop"].includes(key)) return { desktop: true };
  if (key === "cloudflare") key = "sites";
  if (key.startsWith("task:")) {
    const [, room, ...rest] = key.split(":");
    const taskId = rest.join(":");
    return room && taskId ? { app: "office", task: { room, taskId } } : null;
  }
  if (Object.hasOwn(APPS, key)) return { app: key, section: null };
  const app = appOf(key);
  return app ? { app, section: key } : null;
}
