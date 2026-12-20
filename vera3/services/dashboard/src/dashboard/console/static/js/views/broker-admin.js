/** Management uses the console session and the scoped project API. */
import { box, h, icon, tabs } from "../kit.js";
import { brokerProjects } from "./broker-projects.js";
import { projectLimits } from "./project-limits.js";

export function brokerAdmin(root) {
  const native = box("ba-projects");
  const bar = box("ba-bar");
  const pages = [["limits", "Лимиты"], ["projects", "Управление проектами"]];
  let view;
  function select(section) {
    bar.replaceChildren(icon("broker", 19), h("h2", {}, "Проекты и лимиты"), tabs(pages, section, select));
    view = section === "projects" ? brokerProjects(native) : projectLimits(native);
  }
  root.replaceChildren(bar, native);
  select("limits");
  return { refresh: opts => view?.refresh?.(opts) };
}
