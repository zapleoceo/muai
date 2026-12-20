/** Management uses the console session and the scoped project API. */
import { box, h, icon } from "../kit.js";
import { brokerProjects } from "./broker-projects.js";

export function brokerAdmin(root) {
  const native = box("ba-projects");
  root.replaceChildren(box("ba-bar", icon("broker", 19), h("h2", {}, "Проекты и лимиты")), native);
  return brokerProjects(native);
}
