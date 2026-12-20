import { api, box, button, empty, errorPanel, form, h, input, label, modal, number, sub } from "../kit.js";

const base = "studio/broker/";
const path = id => base + "projects/" + id;
const checkbox = (text, checked) => {
  const control = h("input", { type: "checkbox", checked });
  return [h("label", { class: "row start" }, control, text), control];
};

function choices(title, options, current) {
  const controls = options.map(option => {
    const value = typeof option === "string" ? option : option.value;
    const title = typeof option === "string" ? option : [option.label, option.provider].filter(Boolean).join(" · ");
    return [value, checkbox(title, current.includes(value))];
  });
  return {
    view: h("details", {}, h("summary", {}, title), box("stack", ...controls.map(([, [node]]) => node))),
    values: () => controls.filter(([, [, control]]) => control.checked).map(([value]) => value),
  };
}

function receipt(project) {
  const key = h("textarea", { readOnly: true, rows: 2, value: project.project_key, "aria-label": "Ключ проекта" });
  const message = h("p", { role: "status" });
  modal("Новый ключ · " + project.name,
    sub("Сохраните ключ. Он показывается один раз."), key,
    button("Скопировать", async () => {
      try {
        await navigator.clipboard.writeText(key.value);
        message.textContent = "Ключ скопирован.";
      } catch {
        key.select();
        message.textContent = "Ключ выделен. Скопируйте его вручную.";
      }
    }), message);
}

function projectForm(options, project, refresh) {
  const isNew = !project;
  const name = input("", { required: true, maxLength: 100, value: project?.name ?? "" });
  const email = input("", { type: "email", maxLength: 254, value: project?.owner_email ?? "" });
  const notes = h("textarea", { rows: 2, value: project?.notes ?? "" });
  const cap = h("input", { type: "number", min: "0", step: "any", required: true });
  const requests = h("input", { type: "number", min: "0", max: "2147483647", step: "1" });
  const [activeRow, active] = checkbox("Проект включён", project?.is_active ?? true);
  const scopes = choices("Разрешения API", options.scopes, project?.allowed_scopes ?? ["llm:chat", "llm:embed"]);
  return form(isNew ? "Создать проект" : "Сохранить", async close => {
    const body = {
      name: name.value.trim(), owner_email: email.value.trim() || null,
      notes: notes.value.trim(), allowed_scopes: scopes.values(),
    };
    if (isNew) {
      body.daily_cost_cap_usd = cap.valueAsNumber;
      body.total_request_cap = requests.value === "" ? null : requests.valueAsNumber;
    } else body.is_active = active.checked;
    const result = await api(isNew ? base + "projects/create" : path(project.id) + "/edit", body);
    const visible = close();
    if (isNew && visible) receipt(result);
    await refresh();
  }, label("Название", name), label("Почта владельца", email),
    isNew ? label("Дневной лимит, USD", cap) : activeRow,
    isNew && label("Лимит запросов", requests), label("Заметка", notes), scopes.view);
}

function agentForm(project, options, refresh) {
  const access = project.agent;
  const [enabledRow, enabled] = checkbox("Разрешить запуски агентов", access.enabled);
  const [modeRow, mode] = checkbox("Режим доступа по аккаунтам", access.account_only);
  const exact = choices("Модели", options.models, access.models);
  const legacy = choices("Аккаунты", options.accounts, access.accounts);
  const qualified = choices("Подписочные аккаунты", options.account_choices, access.accounts);
  const syncMode = () => {
    exact.view.hidden = legacy.view.hidden = mode.checked;
    qualified.view.hidden = !mode.checked;
  };
  mode.disabled = access.account_only;
  mode.onchange = syncMode;
  syncMode();
  return form("Сохранить доступ", async close => {
    await api(path(project.id) + "/agent", {
      enabled: enabled.checked, account_only: mode.checked, models: mode.checked ? [] : exact.values(),
      accounts: mode.checked ? qualified.values() : legacy.values(),
    });
    close();
    await refresh();
  }, enabledRow, modeRow, exact.view, legacy.view, qualified.view);
}

function confirmAction(title, description, run) {
  modal(title, form(title, async close => {
    const result = await run();
    const visible = close();
    if (result?.project_key && visible) receipt(result);
  }, sub(description)));
}

export function brokerProjects(root) {
  let revision = 0;
  const list = box("bl-content stack");
  const create = button("Новый проект", async () => {
    const panel = modal("Новый проект", sub("Загрузка…"));
    try {
      const options = await api(base + "project-options");
      panel.replaceChildren(projectForm(options, null, load));
    } catch (err) {
      panel.replaceChildren(h("p", { role: "alert" }, err.message));
    }
  }, "plain", "plus");
  root.replaceChildren(box("ba-bar", create, button("Обновить", () => load(), "plain", "refresh")), list);

  async function details(row) {
    const target = modal(row.name, sub("Загрузка…"));
    try {
      const [project, options] = await Promise.all([api(path(row.id) + "/detail"), api(base + "project-options")]);
      target.replaceChildren(
        sub(project.is_active ? "Проект включён" : "Проект выключен"),
        sub("Запросов · " + number(project.total_requests_used)),
        h("code", { hidden: !project.project_key_prefix }, project.project_key_prefix ?? ""),
        box("row",
          button("Изменить", () => modal(project.name, projectForm(options, project, load)), "plain", "edit"),
          button("Доступ агентов", () => modal(project.name, agentForm(project, options, load)), "plain"),
          button("Заменить ключ", () => confirmAction("Заменить ключ", "Текущий ключ перестанет работать сразу.",
            () => api(path(row.id) + "/rotate", {})), "plain"),
          button("Удалить проект", () => confirmAction("Удалить проект", "Доступ проекта прекратится.",
            async () => { await api(path(row.id) + "/delete", {}); await load(); }), "danger")));
    } catch (err) {
      target.replaceChildren(h("p", { role: "alert" }, err.message));
    }
  }

  async function load() {
    const current = ++revision;
    list.replaceChildren(sub("Загрузка…"));
    try {
      const projects = await api(base + "projects");
      if (current !== revision) return;
      list.replaceChildren(...(projects.length ? projects.map(row => button(
        row.name + (row.is_active ? "" : " · Выключен"), () => details(row), "record")) : [empty("Проектов нет.")]));
    } catch (err) {
      if (current === revision) list.replaceChildren(errorPanel(err, load));
    }
  }
  load();
  return { refresh: ({ keepInput } = {}) => { if (!keepInput) return load(); } };
}
