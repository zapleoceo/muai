import { api, box, button, empty, errorPanel, form, h, input, label, modal, number, sub, tool, usd } from "../kit.js";
import { measured } from "./owner-usage.js";
import { projectLimits } from "./project-limits.js";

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
  let revision = 0, detailRevision = 0, selected, limits;
  let projects = [], report = null;
  const list = box("stack");
  const roles = new Map([["vera", "Вера · память и API"], ["office-executor", "Офис · исполнители по подписке"]]);
  const period = sub("Этот месяц · UTC");
  const details = h("aside", { class: "bp-details", "aria-label": "Настройки проекта", hidden: true });
  const reload = tool("Обновить", "refresh", refresh);
  const directory = box("bp-directory", box("bp-toolbar", period,
    button("Новый проект", () => {
      if (!limits || limits.mayLeave()) void openForm("Новый проект", options => projectForm(options, null, load));
    }, "primary", "plus"), reload), list);
  const layout = box("bp-layout", directory, details);
  root.replaceChildren(layout);

  async function openForm(title, render) {
    const panel = modal(title, sub("Загрузка…"));
    try {
      const options = await api(base + "project-options");
      panel.replaceChildren(render(options));
    } catch (err) {
      panel.replaceChildren(errorPanel(err, () => openForm(title, render)));
    }
  }

  function cards() {
    const totals = new Map((report?.by_project ?? []).map(item => [item.project, item]));
    const card = row => {
      const total = totals.get(row.name) ?? {};
      const metric = (name, format) => report ? format(measured(report, total, name)) : "—";
      return h("button", { type: "button", class: "bp-card", "data-project-id": row.id, "aria-label": row.name,
        "aria-pressed": String(row.id === selected), onclick: () => select(row) },
      box("bp-card-heading", h("strong", {}, row.name),
        h("span", { class: "bp-state", "data-active": String(row.is_active) }, row.is_active ? "Активен" : "Выключен")),
      roles.has(row.name) && sub(roles.get(row.name)),
      sub(row.daily_cost_cap_usd == null ? "Без дневного лимита" : "API в сутки · " + usd(row.daily_cost_cap_usd)),
      box("bp-card-metrics",
        box("bp-metric", sub("Запросы"), h("b", {}, metric("requests", number))),
        box("bp-metric", sub("Расходы API"), h("b", {}, metric("cost_usd", usd)))));
    };
    const studio = projects.filter(row => roles.has(row.name));
    const others = projects.filter(row => !roles.has(row.name));
    const grid = rows => box("bp-grid", ...rows.map(card));
    list.replaceChildren();
    if (studio.length) list.append(h("h3", {}, "Вера Студия"), grid(studio));
    if (others.length && studio.length) list.append(h("h3", {}, "Другие проекты"));
    if (others.length) list.append(grid(others));
    if (!projects.length) list.append(empty("Проектов нет."));
  }

  function hide(focus = false) {
    const last = selected;
    selected = limits = null;
    ++detailRevision;
    details.hidden = true;
    details.replaceChildren();
    reload.hidden = false;
    layout.classList.remove("bp-has-details");
    cards();
    if (focus) list.querySelector("[data-project-id=\""+last+"\"]")?.focus({ preventScroll: true });
  }

  function select(row) {
    if (selected !== row.id && (!limits || limits.mayLeave())) show(row, true);
  }

  function show(row, focus = false) {
    selected = row.id;
    const current = ++detailRevision;
    limits = projectLimits(row, project => {
      projects = projects.map(item => item.id === project.id ? project : item);
      cards();
    });
    const title = h("h3", { tabIndex: -1 }, row.name);
    const settings = box("bp-actions", sub("Загрузка настроек…"));
    details.replaceChildren(box("bp-details-head", box("stack", sub("Настройки проекта"), title),
      box("row", tool("Обновить", "refresh", refresh),
        tool("Закрыть настройки", "close", () => { if (limits.mayLeave()) hide(true); }))),
    box("bl-content bp-details-body", limits.view, settings));
    details.hidden = false;
    reload.hidden = true;
    layout.classList.add("bp-has-details");
    cards();
    if (focus) {
      root.scrollTop = 0;
      title.focus({ preventScroll: true });
    }
    void loadSettings(row.id, current, settings);
  }

  async function loadSettings(id, current, target) {
    try {
      const project = await api(path(id) + "/detail");
      if (current !== detailRevision) return;
      const afterLimits = run => () => { if (limits.mayLeave()) return run(); };
      target.replaceChildren(
        h("h3", {}, "Доступ и ключ"),
        project.project_key_prefix && box("row between wrap", sub("Префикс ключа"), h("code", {}, project.project_key_prefix)),
        box("row wrap",
          button("Изменить проект", afterLimits(() => openForm(project.name, options => projectForm(options, project, load))), "plain", "edit"),
          button("Доступ агентов", afterLimits(() => openForm("Доступ агентов", options => agentForm(project, options, load))), "plain"),
          button("Заменить ключ", () => confirmAction("Заменить ключ", "Текущий ключ перестанет работать сразу.", async () => {
            const receipt = await api(path(id) + "/rotate", {});
            if (selected === id) void loadSettings(id, current, target);
            return receipt;
          }), "plain"),
          button("Удалить проект", () => confirmAction("Удалить проект", "Доступ проекта прекратится.",
            async () => { await api(path(id) + "/delete", {}); await load(); }), "danger")));
    } catch (err) {
      if (current === detailRevision) target.replaceChildren(errorPanel(err, () => loadSettings(id, current, target)));
    }
  }

  function refresh() {
    if (!limits || limits.mayLeave()) return load();
  }

  async function load() {
    const current = ++revision;
    if (!projects.length) list.replaceChildren(sub("Загрузка…"));
    const usage = api(base + "usage").catch(() => null);
    try {
      const data = await api(base + "projects");
      if (current !== revision) return;
      if (!Array.isArray(data)) throw Error("Не удалось загрузить проекты.");
      projects = data;
      const active = projects.find(project => project.id === selected);
      if (active) show(active);
      else hide();
    } catch (err) {
      if (current === revision) list.replaceChildren(errorPanel(err, load));
      return;
    }
    const data = await usage;
    if (current !== revision) return;
    report = data?.scope === "owner" && Array.isArray(data.by_project) && data.coverage?.api &&
      data.coverage?.jobs ? data : null;
    period.textContent = report ? "Этот месяц · UTC" : "Статистика недоступна";
    cards();
  }

  load();
  return { refresh: ({ keepInput } = {}) => { if (!keepInput && !limits?.editing()) return load(); } };
}
