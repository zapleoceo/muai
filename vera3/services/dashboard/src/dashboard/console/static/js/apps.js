/** Реестр экранов. Новое окно (Брокер, SIM, Вера, проекты) — одна запись и один файл.
 * `menu` — четыре пункта нижнего меню; остальное — в «Ещё». `desktop` — экран-рабочий стол без рамки. */
import { executorsView } from "./views/executors.js";
import { homeView } from "./views/home.js";
import { moreView } from "./views/more.js";
import { settingsView } from "./views/settings.js";
import { sitesView } from "./views/sites.js";
import { slaView } from "./views/sla.js";
import { taskView } from "./views/task.js";
import { tasksView } from "./views/tasks.js";

export const APPS = {
  home: { title: "Главная", icon: "home", render: homeView, desktop: true, menu: true },
  tasks: { title: "Задачи", icon: "list", render: tasksView, size: [760, 700], menu: true },
  executors: { title: "Исполнители", icon: "users", render: executorsView, size: [720, 640], menu: true },
  more: { title: "Ещё", icon: "more", render: moreView, size: [360, 360], menu: true },
  sla: { title: "Скорость захвата", icon: "gauge", render: slaView, size: [680, 520] },
  sites: { title: "Сайты", icon: "globe", render: sitesView, size: [640, 600] },
  settings: { title: "Настройки", icon: "sliders", render: settingsView, size: [600, 520] },
  task: { title: "Задача", icon: "list", render: taskView, size: [680, 720] },
};

export const windowKey = (id, params) => (id === "task" ? `task:${params.room}:${params.taskId}` : id);
