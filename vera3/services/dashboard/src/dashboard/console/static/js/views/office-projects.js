/** Project directory. Keep the selection and unsaved drafts across Office section switches. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { showStale } from "../stale.js";

import { projectAction } from "./office-project-actions.js";
import { projectChats } from "./office-project-chats.js";

const areas = {work:"Работа", personal:"Личное"};
const option = (value, label) => h("option", {value}, label);
const field = (label, input) => h("label", {class:"pr-field"}, label, input);
const text = (rows, value, placeholder) => h("textarea", {value, rows, placeholder});
const norm = value => value.toLowerCase().trim();

export function projectsView(root) {
  let data, current, chats, dirty = false, busy = false, generation = 0, readAt;
  const list = h("div", {class:"pr-list"});
  const editor = h("section", {class:"pr-editor", "aria-label":"Настройки проекта"});
  const search = h("input", {type:"search", placeholder:"Найти проект", "aria-label":"Найти проект", oninput:renderList});
  const picker = h("select", {"aria-label":"Выберите проект", onchange:() => {
    select(data.projects.find(p => p.key === picker.value));
    picker.value = current?.key || "";
  }});
  const create = h("button", {type:"button", class:"plain", "aria-label":"Новый проект",
    onclick:() => manage(null)}, "+ Проект");
  const index = h("nav", {class:"pr-index", "aria-label":"Список проектов"}, create, search, list, picker);
  const panel = h("div", {class:"pr-layout"}, index, editor);

  function manage(source) {
    if (busy || dirty || (chats?.dirty() && !confirm("Отменить несохранённую памятку чата?"))) return;
    chats = null;
    ++generation;
    busy = index.inert = true;
    projectAction(editor, data.projects, source, areas, (key, notice) => {
      busy = index.inert = false;
      if (!notice) {
        if (current) select(current);
        else editor.replaceChildren();
        (source ? editor.querySelector(".pr-remove") : create)?.focus();
        return;
      }
      search.value = "";
      current = {key};
      data = null;
      root.replaceChildren(h("p", {role:"status"}, notice));
      void refresh(notice);
      window.dispatchEvent(new Event("office-projects-changed"));
    });
  }

  function renderList() {
    if (!data) return;
    const fragment = document.createDocumentFragment();
    const options = [];
    for (const [area, title] of Object.entries(areas)) {
      const projects = data.projects.filter(p => p.area === area);
      if (!projects.length) continue;
      // The compact picker has no search input. Keep the full directory on resize.
      options.push(h("optgroup", {label:title}, ...projects.map(p => option(p.key, p.label))));
      const entries = projects.filter(p =>
        [p.key, p.label, ...p.aliases].some(name => norm(name).includes(norm(search.value))));
      if (!entries.length) continue;
      fragment.append(h("h3", {}, title));
      for (const item of entries) {
        const count = item.active ? h("span", {class:"pr-count", title:"Открытые задачи"}, String(item.active)) : null;
        fragment.append(h("button", {type:"button", class:"plain", "data-project":item.key,
          "aria-pressed":String(current === item), onclick:() => select(item)}, h("span", {}, item.label), count));
      }
    }
    list.replaceChildren(fragment);
    if (!list.childElementCount) list.append(h("p", {class:"muted"}, "Проект не найден"));
    picker.replaceChildren(...options);
    picker.value = current?.key || "";
  }

  function select(item, requested = item.key) {
    if (busy || ((dirty || chats?.dirty()) && !confirm("Отменить несохранённые изменения проекта?"))) return;
    current = item;
    dirty = false;
    renderList();
    const scope = h("select", {"aria-label":"Область промпта"}, ...Object.keys(item.rules).map(k => option(k, k)));
    scope.value = requested;
    const area = h("select", {}, ...Object.entries(areas).map(([k, title]) => option(k, title)));
    area.value = item.area;
    const description = text(3, item.description, "Что входит в проект и как его узнать");
    const standard = (data.default_rules || {})[requested] || data.default_rule;
    const rules = text(7, item.rules[requested], standard);
    const feedback = h("span", {class:"muted", role:"status"});
    const save = h("button", {type:"submit", class:"primary", disabled:true}, "Сохранить");
    const reset = h("button", {type:"button", class:"plain", disabled:true, onclick:() => {
      dirty = false;
      select(item, requested);
    }}, "Отменить");
    const remove = h("button", {type:"button", class:"plain pr-remove",
      onclick:() => manage(item)}, "Удалить проект…");
    create.disabled = false;
    const form = h("form", {class:"pr-form"},
      h("div", {class:"pr-head"}, h("h2", {}, item.label), field("Тип проекта", area)),
      field("Описание", description),
      scope.length > 1 ? field("Область промпта", scope) : null,
      field("Промпт правил проекта", rules),
      h("p", {class:"muted"}, "Диспетчер и Финансист читают эти правила вместе с правилами агента. Описание служит справкой. Смена типа меняет только группировку."),
      h("p", {class:"pr-info"}, "Пока поле пусто, действует стандартный промт (он показан серым). Сохранённый текст заменяет его целиком."),
      h("div", {class:"pr-actions"}, save, reset, feedback, item.can_transfer ? remove : null));
    function changed() {
      dirty = area.value !== item.area || description.value !== item.description || rules.value !== item.rules[requested];
      create.disabled = remove.disabled = dirty;
      reset.disabled = save.disabled = busy || !dirty;
      feedback.textContent = dirty ? "Есть изменения" : "";
    }
    for (const input of [area, description, rules]) input.oninput = changed;
    scope.onchange = () => {
      select(item, scope.value);
      scope.value = requested;
    };
    form.onsubmit = async event => {
      event.preventDefault();
      if (busy || !dirty) return;
      busy = true;
      const inputs = [area, description, rules, scope, save, reset, picker];
      inputs.forEach(input => { input.disabled = true; });
      feedback.textContent = "Сохраняю…";
      try {
        const result = await api.saveOfficeProject(item.key, requested, {
          area:area.value, description:description.value, rules:rules.value,
          expected_rules:item.rules[requested], rev:item.rev,
        });
        item.area = result.area;
        item.rev = result.rev;
        description.value = item.description = result.description;
        rules.value = item.rules[requested] = result.rules;
        dirty = false;
        feedback.textContent = "Сохранено";
        renderList();
        window.dispatchEvent(new Event("office-projects-changed"));
      } catch (err) {
        feedback.textContent = err.message;
      } finally {
        busy = false;
        inputs.forEach(input => { input.disabled = false; });
        save.disabled = reset.disabled = !dirty;
        create.disabled = remove.disabled = dirty;
      }
    };
    chats = projectChats(item.key);
    editor.replaceChildren(form, chats.node);
  }

  async function refresh(notice) {
    if (busy || dirty || chats?.dirty()) return;
    const ticket = ++generation;
    try {
      const response = await api.officeProjects();
      if (ticket !== generation || dirty || busy || chats?.dirty()) return;
      data = response;
      readAt = Date.now();
      const item = data.projects.find(p => p.key === current?.key) || data.projects[0];
      root.replaceChildren(panel);
      if (item) select(item);
      else {
        current = null;
        renderList();
        editor.replaceChildren();
      }
      if (typeof notice === "string") {
        if (item) editor.querySelector("[role=status]").textContent = notice;
        else editor.prepend(h("p", {role:"status"}, notice));
      }
    } catch (err) {
      if (ticket !== generation) return;
      if (data) showStale(root, readAt, () => refresh());
      else root.replaceChildren(h("p", {role:"alert"}, (typeof notice === "string" ? notice + " " : "") + err.message),
        h("button", {onclick:refresh}, "Повторить"));
    }
  }
  void refresh();
  return {refresh};
}
