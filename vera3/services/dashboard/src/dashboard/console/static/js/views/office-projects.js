/** Project directory. Keep the selection and unsaved drafts across Office section switches. */
import { api } from "../api.js";
import { h } from "../dom.js";

const areas = {work:"Работа", personal:"Личное"};
const option = (value, label) => h("option", {value}, label);
const field = (label, input) => h("label", {class:"pr-field"}, label, input);
const text = (rows, value, placeholder) => h("textarea", {value, rows, placeholder, maxLength:2000});
const norm = value => value.toLowerCase().trim();

export function projectsView(root) {
  let data, current, dirty = false, busy = false, generation = 0;
  const list = h("div", {class:"pr-list"});
  const editor = h("section", {class:"pr-editor", "aria-label":"Настройки проекта"});
  const search = h("input", {type:"search", placeholder:"Найти проект", "aria-label":"Найти проект", oninput:renderList});
  const picker = h("select", {"aria-label":"Выберите проект", onchange:() => {
    select(data.projects.find(p => p.key === picker.value));
    picker.value = current.key;
  }});
  const panel = h("div", {class:"pr-layout"},
    h("nav", {class:"pr-index", "aria-label":"Список проектов"}, search, list, picker), editor);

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
    picker.value = current.key;
  }

  function select(item, requested = item.key) {
    if (busy || (dirty && !confirm("Отменить несохранённые изменения проекта?"))) return;
    current = item;
    dirty = false;
    renderList();
    const scope = h("select", {"aria-label":"Область промпта"}, ...Object.keys(item.rules).map(k => option(k, k)));
    scope.value = requested;
    const area = h("select", {}, ...Object.entries(areas).map(([k, title]) => option(k, title)));
    area.value = item.area;
    const description = text(3, item.description, "Что входит в проект и как его узнать");
    const rules = text(7, item.rules[requested], data.default_rule);
    const feedback = h("span", {class:"muted", role:"status"});
    const save = h("button", {type:"submit", class:"primary", disabled:true}, "Сохранить");
    const reset = h("button", {type:"button", class:"plain", disabled:true, onclick:() => {
      dirty = false;
      select(item, requested);
    }}, "Отменить");
    const form = h("form", {class:"pr-form"},
      h("div", {class:"pr-head"}, h("h2", {}, item.label), field("Тип проекта", area)),
      field("Описание", description),
      scope.length > 1 ? field("Область промпта", scope) : null,
      field("Промпт правил проекта", rules),
      h("p", {class:"muted"}, "Диспетчер и Финансист читают эти правила вместе с правилами агента. Описание служит справкой. Смена типа меняет только группировку."),
      ["itstep", "sinos"].includes(requested) ? h("p", {class:"pr-info"}, data.work_rule) : null,
      h("div", {class:"pr-actions"}, save, reset, feedback));
    function changed() {
      dirty = area.value !== item.area || description.value !== item.description || rules.value !== item.rules[requested];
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
      }
    };
    editor.replaceChildren(form);
  }

  async function refresh() {
    if (busy || dirty) return;
    const ticket = ++generation;
    try {
      const response = await api.officeProjects();
      if (ticket !== generation || dirty || busy) return;
      data = response;
      const item = data.projects.find(p => p.key === current?.key) || data.projects[0];
      root.replaceChildren(panel);
      select(item);
    } catch (err) {
      if (!data && ticket === generation) root.replaceChildren(h("p", {role:"alert"}, err.message),
        h("button", {onclick:refresh}, "Повторить"));
    }
  }
  void refresh();
  return {refresh};
}
