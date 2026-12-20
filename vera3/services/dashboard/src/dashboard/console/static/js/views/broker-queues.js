/** Брокер → Цепочки. */
import { api, box, button, h, icon, number, usd } from "../kit.js";
import { pickStepModel } from "./broker-step-model.js";
import { stepHandle } from "./broker-step-order.js";

const base = "studio/broker/queues";
const enc = encodeURIComponent;
const CAPABILITIES = ["chat:fast", "chat:smart", "chat:sales", "chat:code", "chat:edit", "chat:batch",
  "structured", "prefilter", "translate", "vision", "video"];
const VIDEO_TIMEOUT_MS = 420_000;
const STATUS = { active: "включена", draft: "черновик", retired: "снята", builtin: "встроенная" };
const KIND = { system: "Системная", agent: "Для агента", request_type: "Для типа запроса" };
const NAMES = { "chat-fast": "Быстрые ответы", "chat-smart": "Сложные запросы", "agent.office": "Диспетчер Офиса",
  "agent.triage": "Разбор входящих", "agent.media-vision": "Распознавание изображений",
  "agent.session-parser": "Разбор сессий", "agent.pult-smoke-20261220": "Проверка редактора",
  "video.generate": "Генерация видео" };
const REQUEST_NAMES = { "chat:fast": "Быстрый ответ", "chat:smart": "Сложный запрос", "chat:sales": "Продажи",
  "chat:code": "Код", "chat:edit": "Редактирование", "chat:batch": "Пакетный запрос",
  structured: "Структурированные данные", prefilter: "Предварительный отбор",
  translate: "Перевод", vision: "Изображения", video: "Видео" };
const percent = share => Math.round(share * 100) + "%";
const subscription = provider => provider === "codex-sub" || provider === "claude-sub";
const queueName = name => Object.hasOwn(NAMES, name) ? NAMES[name] : name;
const requestName = name => Object.hasOwn(REQUEST_NAMES, name) ? REQUEST_NAMES[name] : name;
const modelName = s => s.model?.startsWith(s.provider + "/") ? s.model : [s.provider, s.model].filter(Boolean).join(" / ");
const stepText = s => modelName(s) + (s.tier === "free" ? " · бесплатно" : s.tier === "paid" ? " · платно" : "")
  + " · " + s.timeout_ms / 1000 + " с" + (s.follow_latest ? " · автообновление" : "");
const archived = q => q.kind !== "system" && q.active_version == null &&
  q.versions.length > 0 && q.versions.every(v => v.status === "retired");
const editable = q => q.kind !== "system" || q.editable === true;

function billingType(model) {
  const type = model.billing_type ?? model.price?.kind;
  return type === "subscription" || type === "local" ? type : null;
}

function setModelTier(step, model) {
  const withoutTier = billingType(model) || subscription(model.owned_by);
  const explicitlyFree = model.id?.endsWith(":free");
  if (!withoutTier && (explicitlyFree || step.tier === "free")) step.tier = "free";
  else delete step.tier;
}

const opId = () => crypto.randomUUID().replaceAll("-", "");   // one id per click

export function brokerQueues(root, ctx) {
  let queues = [], current = null, stats, checks = {}, busy = false;
  let showArchive = false, requested = ctx?.params?.name || null;
  const status = h("div", { class: "bq-status", role: "status", "aria-live": "polite" });
  const list = box("bq-list"), detail = box("bq-detail");
  root.replaceChildren(box("bq-wrap",
    box("bq-bar", icon("links", 19), h("h2", {}, "Цепочки"),
      h("button", { type: "button", class: "bq-reload", "aria-label": "Обновить цепочки",
        title: "Обновить цепочки", onclick: () => load() }, icon("refresh", 17)),
      button("Новая цепочка", () => newQueue(), "bq-new", "plus")),
    status, box("bq-body", list, detail)));

  function say(text, error = false) {
    status.textContent = text;
    status.classList.toggle("bq-error", error);
  }
  async function run(label, fn) {
    if (busy) return;
    busy = true;
    say(label);
    try { await fn(); } catch (err) { say(err.message, true); } finally { busy = false; }
  }
  function renderList() {
    const archivedCount = queues.filter(archived).length;
    const visible = showArchive ? queues : queues.filter(q => !archived(q));
    list.replaceChildren(...visible.map(q => {
      const active = q.versions.find(v => v.version === q.active_version);
      return h("button", { type: "button", class: "bq-row" + (current?.name === q.name ? " bq-on" : ""),
        onclick: () => select(q.name) },
        h("strong", {}, queueName(q.name)),
        h("small", {}, active ? requestName(active.capability) + " · v" + active.version : "нет активной версии"));
    }));
    if (archivedCount) list.append(button(showArchive ? "Скрыть архив" : "Архив · " + archivedCount, () => {
      showArchive = !showArchive;
      if (!showArchive && current && archived(current)) void select(visible.find(q => !archived(q))?.name);
      else renderList();
    }, "bq-archive"));
  }
  async function load(keep = current?.name) {
    await run("Загружаем цепочки…", async () => {
      queues = await api(base);
      say("");
      const selected = queues.find(q => q.name === (requested || keep)) ||
        queues.find(q => q.name === "agent.office" && q.active_version != null) ||
        queues.find(q => !archived(q));
      requested = null;
      if (selected) {
        if (archived(selected)) showArchive = true;
        void select(selected.name);
      }
      else renderList();
    });
  }
  async function select(name) {
    current = queues.find(q => q.name === name) || null;
    renderList();
    await loadStats(current);
  }
  async function loadStats(chain) {
    stats = undefined;
    renderDetail();
    if (!chain) return;
    const result = await api(`${base}/${enc(chain.name)}/stats`).catch(() => null);
    if (current !== chain) return;
    stats = result;
    detail.querySelector(".bq-stats")?.replaceWith(statsBlock());
  }
  function apply(updated, text) {
    queues = queues.some(q => q.name === updated.name)
      ? queues.map(q => q.name === updated.name ? updated : q) : [...queues, updated];
    current = updated;
    renderList();
    void loadStats(updated);
    say(text);
  }

  function renderDetail() {
    if (!current) return void detail.replaceChildren(box("bq-empty", "Выберите цепочку или создайте новую."));
    const q = current;
    const canRollback = q.rollback_to != null;
    const active = q.versions.find(v => v.version === q.active_version);
    const oldHistory = detail.querySelector(".bq-history");
    detail.replaceChildren(...[
      box("bq-head", box("bq-heading", h("h3", {}, queueName(q.name)), queueName(q.name) !== q.name && h("small", {}, q.name)),
        h("small", {}, KIND[q.kind] || q.kind),
        button("Откатить", () => rollback(q), "bq-rollback", "refresh")),
      q.kind === "system" ? box("bq-locked", h("small", {},
        "Системная цепочка для обычного чата всех проектов.")) : null,
      editable(q) ? editor(q) : active && box("bq-steps", active.steps.map(step => stepText(step)).join(" → ")),
      statsBlock(), versionSummary(q, oldHistory?.dataset.queue === q.name && oldHistory.open),
    ].filter(Boolean));
    detail.querySelector(".bq-rollback").disabled = !canRollback;
  }
  function statsBlock() {
    if (stats === undefined) return box("bq-stats", h("small", {}, "Расход за сутки загружается…"));
    if (stats === null) return box("bq-stats", h("small", {}, "Данные о расходе временно недоступны."));
    return box("bq-stats",
      h("small", {}, `За сутки: ${number(stats.jobs)} заданий, расход ${usd(stats.spend_usd)}`),
      ...stats.answered.map(a => h("small", {}, `${a.step} — ${a.count} (${percent(a.share)})`)));
  }
  function versionSummary(q, historyOpen) {
    const versions = [...q.versions].reverse();
    const draft = versions.find(v => v.status === "draft");
    return box("bq-version-summary",
      draft && box("bq-current-draft", h("b", {}, "Черновик v" + draft.version),
        versionActions(q, draft), versionCheck(q, draft)),
      h("details", { class: "bq-history", open: historyOpen || false, "data-queue": q.name },
        h("summary", {}, "История версий"),
        box("bq-versions", ...versions.map(v => box("bq-version",
        box("bq-vhead", h("strong", {}, "v" + v.version), h("span", { class: "bq-badge bq-" + v.status }, STATUS[v.status] || v.status),
          h("small", {}, `${requestName(v.capability)} · дедлайн ${v.deadline_ms / 1000} с`)),
        h("div", { class: "bq-steps" }, v.steps.map((s, i) => `${i + 1}. ${stepText(s)}`).join("  ·  ")),
        v.note ? h("small", {}, v.note) : null,
        v.problems.length ? box("bq-problems", ...v.problems.map(p => h("small", {}, p))) : null,
        v === draft ? null : versionCheck(q, v),
        v.version === 0 || v === draft ? null : versionActions(q, v))))));
  }
  function versionActions(q, v) {
    return box("bq-actions", button("Проверить", () => check(q, v), "bq-check", "check"),
      v.status === "active" || !editable(q) ? null : button("Включить", () => activate(q, v), "bq-activate", "play"));
  }
  function versionCheck(q, v) {
    const result = checks[q.name + ":" + v.version];
    return result ? checkResult(result) : null;
  }
  function checkResult(result) {
    if (result.problems.length) return box("bq-problems", ...result.problems.map(p => h("small", {}, p)));
    return box("bq-check-result", h("strong", {}, "Правила соблюдены, запросы к поставщикам не отправлялись"),
      ...result.steps.map(s => h("small", {},
        `${s.step}. ${modelName(s)} · ${Math.round(s.timeout_ms / 1000)} с`)));
  }
  const url = (q, v, action) => `${base}/${enc(q.name)}/versions/${v.version}/${action}`;
  const check = (q, v) => run("Проверяем правила…", async () => {
    checks[q.name + ":" + v.version] = await api(url(q, v, "check"), {});
    if (current === q) detail.querySelector(".bq-version-summary")?.replaceWith(
      versionSummary(q, detail.querySelector(".bq-history")?.open));
    say("");
  });
  const activate = (q, v) => {
    if (!window.confirm(`Включить версию ${v.version} цепочки «${q.name}»? Новые задания пойдут по ней сразу.`)) return;
    return run("Включаем…", async () => apply(await api(url(q, v, "activate"), { op: opId() }), `Версия ${v.version} включена`));
  };
  const rollback = q => {
    const target = q.rollback_to === 0 ? (q.kind === "system" ? "встроенную цепочку" : "выключенное состояние") : "версию " + q.rollback_to;
    if (!window.confirm(`Откатить цепочку «${q.name}» с версии ${q.active_version} на ${target}?`)) return;
    return run("Откатываем…", async () => apply(await api(`${base}/${enc(q.name)}/rollback`,
      { expected_current: q.active_version, to: q.rollback_to, op: opId() }), "Цепочка откатена"));
  };

  function editor(q) {
    const source = q.versions.find(v => v.version === q.active_version && v.version > 0)
      || [...q.versions].reverse().find(v => v.version > 0) || q.versions[0] || null;
    return stepsForm(q.name, source, true, q.kind === "system");
  }
  function stepsForm(name, source, existing, system = false) {
    const sourceIsVideo = source?.capability === "video";
    const initialSteps = source?.steps?.map(step => ({ ...step })) || [];
    const otherDraft = {
      steps: !sourceIsVideo && initialSteps.length ? initialSteps : [{ provider: "", timeout_ms: 8000 }],
      deadline: (sourceIsVideo ? 30000 : source?.deadline_ms ?? 30000) / 1000,
      kind: "agent",
    };
    const videoDraft = {
      steps: sourceIsVideo && initialSteps.length ? initialSteps :
        [{ provider: "gemini", tier: "paid", timeout_ms: VIDEO_TIMEOUT_MS }],
      deadline: (sourceIsVideo ? source.deadline_ms : VIDEO_TIMEOUT_MS) / 1000,
      kind: "request_type",
    };
    let draft = sourceIsVideo ? videoDraft : otherDraft;
    const selectedModels = new WeakMap();
    const nameInput = existing ? null : h("input", { name: "name", placeholder: "agent.triage", "aria-label": "Имя цепочки" });
    const kindSelect = existing ? null : h("select", { "aria-label": "Тип" },
      ...["agent", "request_type"].map(k => h("option", { value: k }, KIND[k])));
    const options = [...new Set([...CAPABILITIES, ...(source ? [source.capability] : [])])];
    const cap = h("select", { "aria-label": "Тип запроса", disabled: system },
      ...options.map(c => h("option", { value: c }, requestName(c))));
    cap.value = source?.capability || "chat:fast";
    const deadline = h("input", { type: "number", "aria-label": "Дедлайн, с", value: draft.deadline });
    const conc = h("input", { type: "number", min: "1", step: "1", placeholder: "без лимита", "aria-label": "Параллельность", value: source?.max_concurrency ?? "" });
    const budget = h("input", { type: "number", min: "0", step: "any", placeholder: "без лимита",
      "aria-label": "Дневной бюджет, USD", value: source?.budget_usd_day ?? "" });
    const output = h("select", { "aria-label": "Формат ответа" },
      h("option", { value: "auto" }, "По типу запроса"),
      h("option", { value: "json" }, "Строго JSON"),
      h("option", { value: "plain" }, "Обычный ответ"));
    output.value = source ? (source.json_required ? "json" : "plain") : "auto";
    const personal = h("select", { "aria-label": "Политика данных" },
      h("option", { value: "personal_ok" }, "Личные данные разрешены"),
      h("option", { value: "no_personal" }, "Без личных данных"));
    personal.value = source?.data_policy || "personal_ok";
    const note = h("input", { "aria-label": "Заметка", placeholder: "Что меняем", maxlength: "2000" });
    const rows = box("bq-edit-steps");
    const timeouts = box("bq-timeouts");
    const manualSteps = box("bq-manual-steps");
    const add = button("Добавить шаг", () => {
      draft.steps.push({ provider: "", timeout_ms: 8000 });
      drawSteps();
    }, "bq-add", "plus");
    const concurrencyField = h("label", {}, "Параллельность", conc, h("small", {}, "Сколько запросов выполняются одновременно."));
    const budgetField = h("label", {}, "Дневной бюджет, USD", budget);
    const formatField = h("label", {}, "Формат ответа", output);
    const policyField = h("label", {}, "Политика данных", personal);
    const manual = h("details", { class: "bq-manual" }, h("summary", {}, "Модели вручную"), manualSteps);
    const deadlineHelp = h("small", {});
    const stepHelp = h("p", { class: "bq-help" });
    function move(from, to) {
      const { steps } = draft;
      if (to < 0 || to >= steps.length || from === to) return;
      const [step] = steps.splice(from, 1);
      steps.splice(to, 0, step);
      drawSteps();
      rows.children[to].querySelector(".bq-grip")?.focus({ preventScroll: true });
      say(`Шаг перемещён на позицию ${to + 1}`);
    }
    function drawSteps() {
      const { steps } = draft;
      const video = draft === videoDraft;
      add.disabled = video || steps.length >= (system ? 20 : 6);
      const manualRows = [];
      rows.replaceChildren(...steps.map((s, i) => {
        const pick = h("button", { type: "button", class: "bq-model-picker" });
        function displayModel() {
          const model = selectedModels.get(s);
          const title = model?.name || s.model?.split("/").at(-1) || (!video && s.provider ? "Модель по умолчанию" : "");
          const billing = billingType(model || {});
          const tier = billing === "local" ? "Локальная" : billing === "subscription" || subscription(s.provider)
            ? "Подписка" : s.tier === "free" ? "Бесплатно" : s.tier === "paid" ? "Платный ключ" : "Авто";
          pick.setAttribute("aria-label", title ? "Выбрать модель: " + title : "Выбрать модель");
          pick.replaceChildren(box("bq-model-copy", h("b", {}, title || "Выбрать модель"),
            (title || video) && h("small", {}, [s.provider, tier, s.follow_latest && "Обновляется"].filter(Boolean).join(" · "))),
          icon("search", 15));
        }
        pick.onclick = () => pickStepModel(cap.value, s, model => {
          if (s.provider !== model.owned_by) delete s.follow_latest;
          s.provider = model.owned_by;
          s.model = model.id;
          if (video) s.tier = "paid";
          else setModelTier(s, model);
          selectedModels.set(s, model);
          drawSteps();
          rows.children[i].querySelector(".bq-model-picker")?.focus({ preventScroll: true });
        });
        if (video) {
          displayModel();
          return box("bq-edit-step bq-edit-video", pick);
        }
        const followInput = h("input", { type: "checkbox", checked: !!s.follow_latest,
          onchange: event => {
            if (event.target.checked) s.follow_latest = true;
            else delete s.follow_latest;
            displayModel();
          } });
        const follow = h("label", { class: "bq-check-label bq-follow", hidden: !subscription(s.provider) },
          followInput, "Автообновление в рамках семейства");
        function applyManual() {
          selectedModels.delete(s);
          const owner = provider.value.trim();
          if (s.provider !== owner) {
            followInput.checked = false;
            delete s.follow_latest;
          }
          s.provider = owner;
          if (modelId.value.trim()) s.model = modelId.value.trim();
          else delete s.model;
          setModelTier(s, { id: s.model, owned_by: owner });
          follow.hidden = !subscription(owner);
          displayModel();
        }
        const provider = h("input", { value: s.provider, placeholder: "gemini", "aria-label": "Поставщик",
          oninput: applyManual });
        const modelId = h("input", { value: s.model || "", placeholder: "Модель по умолчанию",
          "aria-label": "ID модели", oninput: applyManual });
        manualRows.push(box("bq-manual-step", h("b", {}, "Шаг " + (i + 1)),
          box("bq-fields", h("label", {}, "Поставщик", provider), h("label", {}, "ID модели", modelId)), follow));
        displayModel();
        return box("bq-edit-step", stepHandle(i, rows, move),
          pick, h("button", { type: "button", class: "bq-del", hidden: steps.length < 2, disabled: steps.length < 2,
            "aria-label": "Удалить шаг " + (i + 1), onclick: () => { steps.splice(i, 1); drawSteps(); } },
          icon("close", 16)));
      }));
      manualSteps.replaceChildren(...manualRows);
      timeouts.replaceChildren(...steps.map((s, i) => h("label", {}, "Шаг " + (i + 1),
        h("input", { type: "number", min: "0.2", step: "any", max: video ? "3600" : null,
          required: video, value: s.timeout_ms / 1000,
          "aria-label": "Таймаут шага " + (i + 1) + ", с",
          oninput: e => { s.timeout_ms = Math.round(e.target.valueAsNumber * 1000); } }))));
    }
    function drawCapability() {
      const video = draft === videoDraft;
      deadline.min = video ? "0.2" : "1";
      deadline.step = video ? "any" : "1";
      deadline.max = video ? "3600" : "";
      deadline.required = video;
      deadlineHelp.textContent = video ? "Время первоначальной попытки." : "Максимальное время всей цепочки.";
      [add, concurrencyField, budgetField, formatField, policyField, manual].forEach(field => { field.hidden = video; });
      stepHelp.textContent = video
        ? "Таймаут охватывает запуск и получение клипа. Действуют бюджет проекта и лимиты платного ключа."
        : "Таймаут задаёт максимальное время отдельного шага, прежде чем цепочка перейдёт к следующему.";
      if (nameInput) {
        nameInput.placeholder = video ? "video.generate" : "agent.triage";
        kindSelect.value = draft.kind;
      }
      drawSteps();
    }
    cap.onchange = () => {
      draft.deadline = deadline.value;
      if (kindSelect) draft.kind = kindSelect.value;
      draft = cap.value === "video" ? videoDraft : otherDraft;
      deadline.value = draft.deadline;
      drawCapability();
    };
    drawCapability();
    const save = async event => {
      event.preventDefault();
      const target = existing ? name : nameInput.value.trim();
      if (!target) return say("Укажите имя цепочки", true);
      const { steps } = draft;
      const video = draft === videoDraft;
      if (video && !steps[0].model) return say("Выберите модель Gemini для генерации видео.", true);
      const deadlineMs = Math.round(Number(deadline.value) * 1000);
      if (video && steps[0].timeout_ms > deadlineMs) return say("Таймаут шага должен укладываться в дедлайн.", true);
      if (steps.some(step => !step.provider)) return say("Выберите модель или укажите поставщика для каждого шага.", true);
      const body = {
        capability: cap.value, steps: steps.map(s => ({ ...s, timeout_ms: s.timeout_ms || 8000 })),
        deadline_ms: deadlineMs,
        ...(!video ? {
          json_required: output.value === "json" || (output.value === "auto" && cap.value === "structured"),
          data_policy: personal.value,
          ...(conc.value ? { max_concurrency: Number(conc.value) } : {}),
          ...(budget.value !== "" ? { budget_usd_day: budget.valueAsNumber } : {}),
        } : {}),
        ...(note.value.trim() ? { note: note.value.trim() } : {}),
        ...(!existing ? { kind: kindSelect.value } : {}),
      };
      await run("Сохраняем черновик…", async () => {
        const saved = await api(`${base}/${enc(target)}/versions`, body);
        apply(saved, "Черновик сохранён. Проверьте его и включите.");
      });
    };
    return h("form", { class: "bq-edit", onsubmit: save },
      h("h4", {}, existing ? "Новая версия" : "Новая цепочка"),
      existing ? null : box("bq-edit-top", h("label", {}, "Имя", nameInput), h("label", {}, "Тип", kindSelect)),
      box("bq-edit-top", h("label", {}, "Тип запроса", cap)),
      rows,
      add,
      h("details", { class: "bq-parameters" }, h("summary", {}, "Параметры"),
        box("bq-fields", h("label", {}, "Дедлайн, с", deadline, deadlineHelp),
          concurrencyField, budgetField),
        stepHelp,
        timeouts,
        manual,
        box("bq-fields", formatField, policyField, h("label", {}, "Заметка", note))),
      h("button", { type: "submit", class: "bq-save" }, icon("check"), "Сохранить черновик"));
  }
  function newQueue() {
    current = null;
    renderList();
    detail.replaceChildren(stepsForm("", null, false));
  }
  load();
  return {
    refresh: ({ keepInput } = {}) => { if (!keepInput && !busy) return load(); },
    aim: ({ name } = {}) => {
      const chain = queues.find(q => q.name === name);
      if (chain) {
        if (archived(chain)) showArchive = true;
        return select(name);
      }
      if (name) {
        requested = name;
        if (!busy) return load();
      }
    },
  };
}
