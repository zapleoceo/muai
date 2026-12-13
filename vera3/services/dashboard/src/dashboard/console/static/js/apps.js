/** Реестр приложений. Новое приложение (Брокер, SIM, Вера, проекты) — файл в views/ и одна запись здесь:
 * без `hidden` оно само становится значком на столе, пунктом «Пуска» и значком домашнего экрана телефона.
 * `hidden` — окно открывается только из другого приложения (карточка задачи). */
import { executorsView } from "./views/executors.js";
import { homeView } from "./views/home.js";
import { settingsView } from "./views/settings.js";
import { sitesView } from "./views/sites.js";
import { slaView } from "./views/sla.js";
import { taskView } from "./views/task.js";
import { tasksView } from "./views/tasks.js";

export const APPS = {
  summary: { title: "Сводка", icon: "pulse", render: homeView, size: [880, 760] },
  tasks: { title: "Задачи", icon: "list", render: tasksView, size: [760, 700] },
  executors: { title: "Исполнители", icon: "users", render: executorsView, size: [720, 640] },
  sla: { title: "Скорость захвата", icon: "gauge", render: slaView, size: [680, 520] },
  sites: { title: "Сайты", icon: "globe", render: sitesView, size: [640, 600] },
  settings: { title: "Настройки", icon: "sliders", render: settingsView, size: [600, 520] },
  task: { title: "Задача", icon: "list", render: taskView, size: [680, 720], hidden: true },
};

/** Открывается сам при первом заходе: вопросы владельцу важнее пустого стола. */
export const DEFAULT_APP = "summary";

export const LAUNCHABLE = Object.keys(APPS).filter((id) => !APPS[id].hidden);

export const windowKey = (id, params) => (id === "task" ? `task:${params.room}:${params.taskId}` : id);

export const titleOf = (id, params) => (id === "task" ? `${APPS.task.title} ${params.taskId}` : APPS[id].title);

/** Обратное к windowKey: `#tasks`, `#task:main:T-1`; старый `#home` ведёт в сводку. */
export function parseKey(key) {
  if (key === "home") return { id: DEFAULT_APP, params: {} };
  if (key.startsWith("task:")) {
    const [, room, ...rest] = key.split(":");
    const taskId = rest.join(":");
    return room && taskId ? { id: "task", params: { room, taskId } } : null;
  }
  return Object.hasOwn(APPS, key) && !APPS[key].hidden ? { id: key, params: {} } : null;
}
