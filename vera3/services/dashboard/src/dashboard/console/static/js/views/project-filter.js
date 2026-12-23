/** Единые фильтры отображения. Исходные area и project в данных карточки не меняются. */
import { api } from "../api.js";
import { h } from "../dom.js";

const keyOf = value => String(value || "").trim().toLowerCase() || "-";
const option = (value, label) => h("option", {value}, label);

export function projectFilter(changed) {
  const area = h("select", {"aria-label":"Тип", onchange:() => { update(); changed(); }},
    option("", "Все типы"), option("personal", "Личное"), option("work", "Работа"));
  const project = h("select", {"aria-label":"Проект", onchange:changed}, option("", "Все проекты"));
  const aliases = new Map(), catalog = new Map();
  let fallback = [], signature = "", catalogVersion = "";
  const group = value => aliases.get(keyOf(value)) || keyOf(value);
  const type = value => catalog.get(group(value))?.area || "personal";

  function update(names = fallback) {
    fallback = names;
    const selected = project.value ? group(project.value) : "";
    const choices = new Map();
    for (const [key, item] of catalog) choices.set(key, item.label);
    for (const name of names) {
      const key = group(name);
      if (key !== "-" && !choices.has(key)) choices.set(key, name);
    }
    if (selected && !choices.has(selected)) choices.set(selected, project.selectedOptions[0]?.textContent || selected);
    choices.set("-", "Без проекта");
    const visible = [...choices].filter(([key]) => !area.value || type(key) === area.value || key === "-");
    const next = JSON.stringify(visible);
    if (next !== signature) {
      signature = next;
      project.replaceChildren(option("", "Все проекты"), ...visible.map(([key, name]) => option(key, name)));
    }
    const current = visible.some(([key]) => key === selected) ? selected : "";
    if (project.value !== current) project.value = current;
  }

  async function refresh() {
    try {
      const {projects} = await api.officeProjects();
      if (!Array.isArray(projects)) return;
      const version = JSON.stringify(projects.map(({key, area, aliases, label}) => [key, area, aliases, label]));
      if (catalogVersion === version) return;
      catalogVersion = version;
      const before = project.value;
      aliases.clear();
      catalog.clear();
      for (const item of projects) {
        catalog.set(item.key, item);
        for (const alias of item.aliases || []) aliases.set(keyOf(alias), item.key);
      }
      update();
      if (before !== project.value || area.value || project.value) changed();
    } catch {
      // На старой версии Пульта доступны проекты, перечисленные в самой выборке.
      update();
    }
  }

  function matches(item) {
    const kind = catalog.get(group(item.project))?.area ||
      (item.decision === "work" || item.area === "work" ? "work" : "personal");
    return (!project.value || group(item.project) === project.value) && (!area.value || kind === area.value);
  }

  return { area, project, update, matches, refresh,
    setArea(value) {
      if (!["all", "personal", "work"].includes(value)) return false;
      const selected=value==="all"?"":value;
      if (area.value===selected) return false;
      area.value=selected;
      update();
      return true;
    },
    reset() { area.value = project.value = ""; update(); },
    params:() => ({area:area.value, project:project.value}),
    active:() => Boolean(area.value || project.value),
  };
}
