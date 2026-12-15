/** Реестр приложений Vera OS: кнопка в доке, окно и его разделы в боковой панели.
 * Разделы Офиса — наши экраны (`views/`): монтируются один раз и живут, пока открыто окно,
 * поэтому набранный текст не теряется при переключении. Разделы Брокера, Веры и Агентов
 * рисуются заново модулями Vera Studio (`static/studio/`). Ключ раздела уникален на всё
 * приложение: он же адрес в `#hash` (`#tasks`, `#settings`, `#hub`). */
import { brokerView } from "../studio/broker.js";
import { teamView } from "../studio/staff.js";
import { veraView } from "../studio/vera.js";
import { cloudflareView } from "./views/cloudflare.js";
import { connectorsView } from "./views/connectors.js";
import { executorsView } from "./views/executors.js";
import { inboxView } from "./views/inbox.js";
import { homeView } from "./views/home.js";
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
      ["summary", "Сводка", "overview", homeView],
      ["executors", "Исполнители", "exec", executorsView],
      ["sla", "Скорость захвата", "gauge", slaView],
      // ключ `settings` — у прежнего окна «Настройки» с правилами: старые ссылки `#settings` ведут сюда
      ["settings", "Правила", "settings", settingsView],
      ["events", "Журнал правил", "jobs", guardLogView],
      ["sites", "Сайты", "globe", sitesView],
      ["cloudflare", "Настройки", "cloud", cloudflareView],
    ],
  },
  team: {
    title: "Агенты",
    symbol: "team",
    render: teamView,
    sections: [
      ["department", "Департамент", "overview"], ["people", "Штат", "team"], ["org", "Структура", "zones"],
      ["dispatch", "События", "jobs"], ["duties", "Обязанности", "links"],
      ["tools", "Инструменты", "settings"], ["knowledge", "Центр правды", "links"],
      ["flows", "Процессы", "links"],
      ["schedule", "Расписание", "clock"], ["approvals", "Согласования", "check"],
      ["access", "Доступ агентов", "overview"], ["policy", "Правила", "settings"], ["log", "Журнал", "jobs"],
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

/** Без адреса в `#hash` открываются входящие. */
export const DEFAULT_APP = "office";
export const DEFAULT_SECTION = "inbox";

export const appOf = (section) => Object.keys(APPS).find((id) => APPS[id].sections.some(([key]) => key === section));

export const sectionOf = (id, section) => APPS[id].sections.find(([key]) => key === section);

/** Разбор `#hash`: `task:комната:id` — карточка задачи; ключ раздела; имя приложения; старый `home` — сводка. */
export function parseRoute(key) {
  if (key === "home") return { app: DEFAULT_APP, section: "summary" };
  if (key.startsWith("task:")) {
    const [, room, ...rest] = key.split(":");
    const taskId = rest.join(":");
    return room && taskId ? { app: "office", task: { room, taskId } } : null;
  }
  if (Object.hasOwn(APPS, key)) return { app: key, section: null };
  const app = appOf(key);
  return app ? { app, section: key } : null;
}
