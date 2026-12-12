/** Реестр экранов. Новое окно (Брокер, SIM, Вера, проекты) — одна запись и один файл.
 * `dock` — в нижней панели компьютера; `mobile` — в нижней панели телефона (остальное в «Ещё»). */
import { executorsView } from "./views/executors.js";
import { homeView } from "./views/home.js";
import { moreView } from "./views/more.js";
import { settingsView } from "./views/settings.js";
import { sitesView } from "./views/sites.js";
import { slaView } from "./views/sla.js";
import { taskView } from "./views/task.js";
import { tasksView } from "./views/tasks.js";

export const APPS = {
  home: { title: "Сводка", icon: "home", render: homeView, size: "fill", dock: true, mobile: true },
  tasks: { title: "Задачи", icon: "list", render: tasksView, size: [760, 700], dock: true, mobile: true },
  executors: { title: "Исполнители", icon: "users", render: executorsView, size: [720, 640], dock: true, mobile: true },
  sla: { title: "SLA", icon: "gauge", render: slaView, size: [680, 520], dock: true, mobile: true },
  sites: { title: "Сайты", icon: "globe", render: sitesView, size: [640, 600], dock: true },
  settings: { title: "Настройки", icon: "sliders", render: settingsView, size: [600, 520], dock: true },
  more: { title: "Ещё", icon: "more", render: moreView, size: [360, 320], mobile: true },
  task: { title: "Задача", icon: "list", render: taskView, size: [680, 720] },
};

export const windowKey = (id, params) => (id === "task" ? `task:${params.room}:${params.taskId}` : id);
