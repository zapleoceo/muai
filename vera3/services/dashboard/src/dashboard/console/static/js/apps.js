/** Реестр экранов. Новое окно (Брокер, SIM, Вера, проекты) — одна запись и один файл. */
import { executorsView } from "./views/executors.js";
import { queueView } from "./views/queue.js";
import { settingsView } from "./views/settings.js";
import { sitesView } from "./views/sites.js";
import { slaView } from "./views/sla.js";
import { taskView } from "./views/task.js";

export const APPS = {
  queue: { title: "Очередь", render: queueView, size: [1100, 560] },
  executors: { title: "Исполнители", render: executorsView, size: [560, 480] },
  sla: { title: "SLA", render: slaView, size: [520, 320] },
  sites: { title: "Сайты", render: sitesView, size: [640, 600] },
  settings: { title: "Настройки", render: settingsView, size: [560, 480] },
  task: { title: "Задача", render: taskView, size: [640, 600], hidden: true },
};

export const windowKey = (id, params) => (id === "task" ? `task:${params.room}:${params.taskId}` : id);
