/** Значки разделов и действий из библиотеки `console/library/` (docs/console-library.md).
 * Файлов нет в git: сервер отмечает их наличие атрибутом `data-icons` на `<body>`.
 * Без отметки или при ошибке загрузки показывается нарисованный значок из `kit.js`. */
export const ICONS = {
  // приложения
  "app:office": "tasks-dashboard", "app:team": "ai-staff", "app:broker": "acquisition-channels",
  "app:finance": "payroll", "app:vera": "module-ai",
  // Офис
  inbox: "inbox", tasks: "tasks", "agents-now": "status", projects: "planned-projects",
  "prompt-proposals": "planned-proposals", connectors: "integrations", sla: "planned-checkup",
  "office-telemetry": "kpis", "office-journal": "planned-daily-reports", events: "audit", sites: "planned-websites",
  // Агенты
  "agents-live": "org-chart", "agent-usage": "module-stats", schedule: "calendar", approvals: "approvals",
  access: "access-roles", policy: "scripts", log: "time", department: "meetings", disconnected: "timeoff",
  org: "vacancies", duties: "time-team", dispatch: "report-catalog", tools: "module-ops",
  knowledge: "lms-library", flows: "review-setup",
  // Брокер
  usage: "overview", "broker-requests": "omnichat", "broker-admin": "file-settings", pool: "planned-warehouse",
  "broker-models": "modules", models: "billing-ai", assignment: "people-settings",
  "broker-subscriptions": "billing", queues: "workflow-runs",
  finance: "finance-operations",
  // Вера
  sources: "directory", processing: "system-settings", "vera-progress": "recruiting-tracks",
  "vera-connect": "extension", "vera-search": "module-recruiting", "vera-events": "news",
  "family-tree": "people", "vera-people": "candidates", "vera-dupes": "one-on-ones",
  "vera-approvals": "attestation", hub: "workflows-admin", hublog: "planned-calls", connected: "personal-tokens",
  "vera-hub-edit": "desk-settings", sniffer: "planned-competitors",
  // действия меню
  "do:desktop": "desktop", "do:reset": "launchpad", "do:new-task": "review", "do:new-agent": "ai-support",
  "do:exit": "offboarding",
};

// «набор/имя» файлов, которые не загрузились; при смене темы они запрашиваются снова
const broken = new Set();
// нарисованные вместо них значки
const drawings = new WeakMap();
const themeNow = () => document.body.classList.contains("dark") ? "graphite" : "aluminum";

function aim(img) {
  const theme = themeNow();
  // до 32 px берётся упрощённый рисунок набора
  const files = img.width <= 32 ? ["sm-24", "sm-48", "sm-64"] : ["64", "128", "256"];
  const [one, ...more] = files.map(size => `library/${theme}/${img.dataset.icon}-${size}.webp`);
  img.srcset = `${one} 1x, ${more[0]} 2x, ${more[1]} 3x`;
  img.src = one;
}

export function picture(id, size, drawn) {
  const name = ICONS[id];
  if (!name || !("icons" in document.body.dataset)) return drawn();
  if (broken.has(themeNow() + "/" + name)) {
    const node = drawn();
    node.dataset.icon = name;
    drawings.set(node, [id, size, drawn]);
    return node;
  }
  const img = document.createElement("img");
  Object.assign(img, { alt: "", width: size, height: size, decoding: "async", draggable: false });
  img.dataset.icon = name;
  img.onerror = () => {
    broken.add(img.src.split("/").at(-2) + "/" + name);
    img.replaceWith(picture(id, size, drawn));
  };
  aim(img);
  return img;
}

/** После смены темы: светлой теме — светлый набор. */
export function repaintIcons() {
  broken.clear();
  for (const node of document.querySelectorAll("[data-icon]")) {
    if (drawings.has(node)) node.replaceWith(picture(...drawings.get(node)));
    else if (node.matches("img")) aim(node);
  }
}
