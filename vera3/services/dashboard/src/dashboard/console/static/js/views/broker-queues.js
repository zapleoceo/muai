/** Брокер → Цепочки. */
import { api, box, button, h, icon, number, usd } from "../kit.js";
import { chainName, chainTitle } from "./broker-labels.js";
import { stepModelSelect } from "./broker-step-model.js";
import { stepHandle } from "./broker-step-order.js";

const base = "studio/broker/queues";
const enc = encodeURIComponent;
const CAPABILITIES = ["chat:fast", "chat:smart", "chat:sales", "chat:code", "chat:edit", "chat:batch",
  "structured", "prefilter", "translate", "vision", "video"];
const VIDEO_TIMEOUT_MS = 420_000;
const STEP_TIMEOUT_MS = 8000;
const SUBSCRIPTION_TIMEOUT_MS = 60_000; // подписочный CLI только запускается несколько секунд
const MAX_DEADLINE_MS = 3_600_000;
const AGENT_SERVICE_MS = 30_000; // столько Брокер добавляет цепочке агента на ожидание слота и передачу подписке
const NO_RETRY_MS = 60_000; // цепочку со сроком не длиннее Брокер не повторяет
const KIND = { system: "Системная", agent: "Для агента", request_type: "Для типа запроса" };
const REQUEST_NAMES = { "chat:fast": "Быстрый ответ", "chat:smart": "Сложный запрос", "chat:sales": "Продажи",
  "chat:code": "Код", "chat:edit": "Редактирование", "chat:batch": "Пакетный запрос",
  structured: "Структурированные данные", prefilter: "Предварительный отбор",
  translate: "Перевод", vision: "Изображения", video: "Видео" };
const percent = share => Math.round(share * 100) + "%";
const subscription = provider => provider === "codex-sub" || provider === "claude-sub";
const named = name => chainName(name) !== name;
const requestName = name => Object.hasOwn(REQUEST_NAMES, name) ? REQUEST_NAMES[name] : name;
const modelName = s => s.model?.startsWith(s.provider + "/") ? s.model : [s.provider, s.model].filter(Boolean).join(" / ");
const stepText = s => modelName(s) + (s.tier === "free" ? " · бесплатно" : s.tier === "paid" ? " · платно" : "")
  + " · " + s.timeout_ms / 1000 + " с" + (s.follow_latest ? " · автообновление" : "");
const activeSettings = q => q.versions.find(v => v.version === q.active_version);
const smoke = q => /(^|[.-])smoke([.-]|$)/.test(q.name);
const archived = q => q.kind !== "system" && q.active_version == null &&
  (smoke(q) || (q.versions.length > 0 && q.versions.every(v => v.status === "retired")));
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

export function brokerQueues(root, ctx) {
  const fixed = ctx?.fixedQueue;
  let queues = [], current = null, stats, busy = false;
  let showArchive = false, requested = ctx?.params?.name || null;
  const status = h("div", { class: "bq-status", role: "status", "aria-live": "polite" });
  const list = box("bq-list"), detail = box("bq-detail");
  root.replaceChildren(box("bq-wrap",
    box("bq-bar", icon("links", 19), h("h2", {}, "Цепочки"),
      h("button", { type: "button", class: "bq-reload", "aria-label": "Обновить цепочки",
        title: "Обновить цепочки", onclick: () => load() }, icon("refresh", 17)),
      !fixed && button("Новая цепочка", () => newQueue(), "bq-new", "plus")),
    status, fixed ? detail : box("bq-body", list, detail)));

  function say(text, error = false) {
    status.textContent = text;
    status.classList.toggle("bq-error", error);
  }
  async function run(label, fn, origin) {
    if (busy) return;
    busy = true;
    say(label);
    try { await fn(); } catch (err) {
      if (!origin || detail.contains(origin)) say(err.message, true);
      if (origin && detail.contains(origin)) status.scrollIntoView({ block: "nearest" }); // кнопка ниже сообщения
    } finally { busy = false; }
  }
  function renderList() {
    if (fixed) return;
    const archivedCount = queues.filter(archived).length;
    const visible = showArchive ? queues : queues.filter(q => !archived(q));
    list.replaceChildren(...visible.map(q => {
      const active = activeSettings(q);
      return h("button", { type: "button", class: "bq-row" + (current?.name === q.name ? " bq-on" : ""),
        onclick: () => select(q.name) },
        h("strong", {}, chainName(q.name)),
        h("small", {}, named(q.name) && h("span", { class: "bq-key" }, q.name), named(q.name) && " · ",
          !active ? "Выключена" : q.kind === "agent" ? KIND.agent : requestName(active.capability)));
    }));
    if (archivedCount) list.append(button(showArchive ? "Скрыть архив" : "Архив · " + archivedCount, () => {
      showArchive = !showArchive;
      if (!showArchive && current && archived(current)) void select(visible.find(q => !archived(q))?.name);
      else renderList();
    }, "plain bq-archive"));
  }
  async function load(keep = current?.name) {
    await run("Загружаем цепочки…", async () => {
      queues = await api(base);
      if (fixed) {
        queues = queues.filter(q => q.name === fixed);
        if (!queues.length) {
          current = null;
          detail.replaceChildren(box("bq-empty", "Цепочка " + chainTitle(fixed) + " недоступна"));
          return;
        }
        return select(fixed);
      }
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
    say("");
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
  function apply(updated, text, origin) {
    queues = queues.some(q => q.name === updated.name)
      ? queues.map(q => q.name === updated.name ? updated : q) : [...queues, updated];
    if (!detail.contains(origin)) return renderList();
    current = updated;
    renderList();
    void loadStats(updated);
    say(text);
  }

  function renderDetail() {
    if (!current) return void detail.replaceChildren(box("bq-empty", "Выберите цепочку или создайте новую."));
    const q = current;
    const active = activeSettings(q);
    detail.replaceChildren(...[
      box("bq-head", box("bq-heading", h("h3", {}, chainName(q.name)), named(q.name) && h("small", {}, q.name)),
        h("small", {}, KIND[q.kind] || q.kind)),
      q.kind === "system" ? box("bq-locked", h("small", {},
        "Системная цепочка для обычного чата всех проектов.")) : null,
      editable(q) ? stepsForm(q) : active && box("bq-steps", active.steps.map(step => stepText(step)).join(" → ")),
      statsBlock(),
    ].filter(Boolean));
  }
  function statsBlock() {
    if (stats === undefined) return box("bq-stats", h("small", {}, "Расход за сутки загружается…"));
    if (stats === null) return box("bq-stats", h("small", {}, "Данные о расходе временно недоступны."));
    const served = typeof stats.last_served_model === "string" ? stats.last_served_model.trim() : "";
    return box("bq-stats",
      h("small", {}, served ? "Последняя подтверждённая модель за сутки — " + served :
        "За сутки нет подтверждённых данных о модели ответа."),
      h("small", {}, `За сутки: ${number(stats.jobs)} заданий, расход ${usd(stats.spend_usd)}`),
      ...stats.answered.map(a => h("small", {}, `Выбранный шаг ${a.step} — ${a.count} (${percent(a.share)})`)));
  }
  function stepsForm(queue) {
    const existing = Boolean(queue);
    const system = queue?.kind === "system";
    const source = queue && (activeSettings(queue) ?? queue.versions.at(-1));
    const sourceIsVideo = source?.capability === "video";
    const initialSteps = source?.steps?.map(step => ({ ...step })) || [];
    const otherDraft = {
      steps: !sourceIsVideo && initialSteps.length ? initialSteps : [{ provider: "", timeout_ms: STEP_TIMEOUT_MS }],
      deadline: (sourceIsVideo ? 30000 : source?.deadline_ms ?? 30000) / 1000,
    };
    const videoDraft = {
      steps: sourceIsVideo && initialSteps.length ? initialSteps :
        [{ provider: "", tier: "paid", timeout_ms: VIDEO_TIMEOUT_MS }],
      deadline: (sourceIsVideo ? source.deadline_ms : VIDEO_TIMEOUT_MS) / 1000,
    };
    let draft = sourceIsVideo ? videoDraft : otherDraft;
    // чей таймаут выбран человеком: правленный здесь и сохранённый у подписочного шага
    const ownTimeout = new WeakSet(initialSteps.filter(s => subscription(s.provider)));
    // цепочка агента: модели, порядок и таймауты; тип запроса и общее время следуют из них
    let agent = existing ? queue.kind === "agent" && !sourceIsVideo : true;
    const nameInput = existing ? null : h("input", { name: "name", placeholder: "agent.triage", "aria-label": "Имя цепочки" });
    const kindSelect = existing ? null : h("select", { "aria-label": "Тип", onchange: () => {
      agent = kindSelect.value === "agent";
      switchDraft();
    } },
      ...["agent", "request_type"].map(k => h("option", { value: k }, KIND[k])));
    const options = [...new Set([...CAPABILITIES, ...(source ? [source.capability] : [])])];
    const cap = h("select", { "aria-label": "Тип запроса", disabled: system },
      ...options.map(c => h("option", { value: c }, requestName(c))));
    cap.value = source?.capability || "chat:fast";
    const deadline = h("input", { type: "number", "aria-label": "Дедлайн, с", value: draft.deadline,
      oninput: () => { delete draft.deadlineBefore; } });
    const conc = h("input", { type: "number", min: "1", step: "1", placeholder: "без лимита", "aria-label": "Параллельность", value: source?.max_concurrency ?? "" });
    const budget = h("input", { type: "number", min: "0", step: "any", placeholder: "без лимита",
      "aria-label": "Дневной бюджет, USD", value: source?.budget_usd_day ?? "" });
    const output = h("select", { "aria-label": "Формат ответа", onchange: () => { delete output.dataset.auto; } },
      h("option", { value: "auto" }, "По типу запроса"),
      h("option", { value: "json" }, "Строго JSON"),
      h("option", { value: "plain" }, "Обычный ответ"));
    output.value = source ? (source.json_required ? "json" : "plain") : "auto";
    const personal = h("select", { "aria-label": "Политика данных" },
      h("option", { value: "personal_ok" }, "Личные данные разрешены"),
      h("option", { value: "no_personal" }, "Без личных данных"));
    personal.value = source?.data_policy || "personal_ok";
    const rows = box("bq-edit-steps");
    const timeouts = box("bq-timeouts");
    const total = h("p", { class: "bq-help bq-total" });
    const manualSteps = box("bq-manual-steps");
    const add = button("Добавить шаг", () => {
      if (draft === videoDraft) {
        const used = draft.steps.reduce((sum,s)=>sum + s.timeout_ms, 0);
        const timeout = Math.min(VIDEO_TIMEOUT_MS, 3600000 - used);
        if (!(timeout >= 200)) return say("Уменьшите таймауты в параметрах. Общий предел — 3600 с.", true);
        draft.steps.push({provider:"", tier:"paid", timeout_ms:timeout});
        if (deadline.valueAsNumber * 1000 < used + timeout) {
          deadline.value = (used + timeout) / 1000;
          say("Дедлайн увеличен до " + deadline.value + " с по сумме таймаутов.");
        }
      } else draft.steps.push({ provider: "", timeout_ms: STEP_TIMEOUT_MS });
      drawSteps();
    }, "plain bq-add", "plus");
    const concurrencyField = h("label", {}, "Параллельность", conc, h("small", {}, "Сколько запросов выполняются одновременно."));
    const budgetField = h("label", {}, "Дневной бюджет, USD", budget);
    const formatField = h("label", {}, "Формат ответа", output);
    const policyField = h("label", {}, "Политика данных", personal);
    const manual = h("details", { class: "bq-manual" }, h("summary", {}, "Модели вручную"), manualSteps);
    const deadlineHelp = h("small", {});
    const typeField = box("bq-edit-top", h("label", {}, "Тип запроса", cap));
    const deadlineField = h("label", {}, "Дедлайн, с", deadline, deadlineHelp);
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
    const savedMs = draft.steps.reduce((sum, s) => sum + s.timeout_ms, 0);
    // при сохранении Брокер не укорачивает срок, заданный больше суммы шагов, и не убирает повторы
    const keptMs = !source ? 0 : source.deadline_ms > savedMs ? source.deadline_ms
      : source.deadline_ms > NO_RETRY_MS ? NO_RETRY_MS + 1 : 0;
    function drawTotal() {
      const ms = Math.max(neededMs() + AGENT_SERVICE_MS, keptMs);
      total.textContent = `Всего до ${Math.ceil(ms / 1000)} с: таймауты шагов и время на ожидание.`;
    }
    const neededMs = () => draft.steps.reduce((sum, s) => sum + (s.timeout_ms || STEP_TIMEOUT_MS), 0);
    // deadlineBefore — дедлайн до подъёма под сумму таймаутов, пока цепочка с ним не сохранена
    function restoreDeadline() {
      if (draft.deadlineBefore === undefined || !(neededMs() <= Number(draft.deadlineBefore) * 1000)) return;
      deadline.value = draft.deadlineBefore;
      delete draft.deadlineBefore;
      say(`Дедлайн снова ${deadline.value} с: сумма таймаутов в него укладывается.`);
    }
    function drawSteps() {
      const { steps } = draft;
      const video = draft === videoDraft;
      add.disabled = steps.length >= (system ? 20 : 6);
      const manualRows = [];
      rows.replaceChildren(...steps.map((s, i) => {
        const pick = stepModelSelect(agent && !source ? "agent" : cap.value, s, i, model => {
          const before = s.provider;
          if (s.provider !== model.owned_by) delete s.follow_latest;
          s.provider = model.owned_by;
          s.model = model.id;
          if (video) s.tier = "paid";
          else {
            setModelTier(s, model);
            subscriptionTimeout(before);
            provider.value = s.provider;
            modelId.value = s.model;
            updateFollow();
          }
        });
        const row = box("bq-edit-step", stepHandle(i, rows, move),
          pick.control, agent && h("span", { class: "bq-step-time" }), h("button", { type: "button", class: "bq-del", hidden: steps.length < 2, disabled: steps.length < 2,
            "aria-label": "Удалить шаг " + (i + 1), onclick: () => { steps.splice(i, 1); drawSteps(); if (!agent) restoreDeadline(); } },
          icon("close", 16)), pick.note);
        if (video) return row;
        const followInput = h("input", { type: "checkbox", checked: !!s.follow_latest,
          onchange: event => {
            if (event.target.checked) s.follow_latest = true;
            else delete s.follow_latest;
          } });
        const follow = h("label", { class: "bq-check-label bq-follow", hidden: !subscription(s.provider) },
          followInput, "Автообновление в рамках семейства");
        function subscriptionTimeout(before) {
          // подписочному CLI мало таймаута по умолчанию: и из каталога, и при вводе вручную
          if (subscription(s.provider) && !subscription(before) && !ownTimeout.has(s) && s.timeout_ms === STEP_TIMEOUT_MS) {
            s.timeout_ms = SUBSCRIPTION_TIMEOUT_MS;
            drawTimeouts();
          }
        }
        function updateFollow() {
          followInput.checked = Boolean(s.follow_latest);
          follow.hidden = !subscription(s.provider);
        }
        function applyManual() {
          const owner = provider.value.trim(), before = s.provider;
          if (s.provider !== owner) delete s.follow_latest;
          s.provider = owner;
          if (modelId.value.trim()) s.model = modelId.value.trim();
          else delete s.model;
          setModelTier(s, { id: s.model, owned_by: owner });
          subscriptionTimeout(before);
          updateFollow();
          pick.update();
        }
        const provider = h("input", { value: s.provider, placeholder: "gemini", "aria-label": "Поставщик",
          oninput: applyManual });
        const modelId = h("input", { value: s.model || "", placeholder: "Модель по умолчанию",
          "aria-label": "ID модели", oninput: applyManual });
        manualRows.push(box("bq-manual-step", h("b", {}, "Шаг " + (i + 1)),
          box("bq-fields", h("label", {}, "Поставщик", provider), h("label", {}, "ID модели", modelId)), follow));
        return row;
      }));
      manualSteps.replaceChildren(...manualRows);
      drawTimeouts();
    }
    function drawTimeouts() {
      const video = draft === videoDraft;
      const fields = draft.steps.map((s, i) => h("label", {}, agent ? "Таймаут, с" : "Шаг " + (i + 1),
        h("input", { type: "number", min: "0.2", step: "any", max: video ? "3600" : null,
          required: video, value: s.timeout_ms / 1000,
          "aria-label": "Таймаут шага " + (i + 1) + ", с",
          onchange: () => { if (!agent) restoreDeadline(); },
          oninput: e => {
            ownTimeout.add(s);
            s.timeout_ms = Math.round(e.target.valueAsNumber * 1000);
            drawTotal();
          } })));
      timeouts.replaceChildren(...(agent ? [] : fields));
      if (agent) fields.forEach((field, i) => rows.children[i].querySelector(".bq-step-time").replaceChildren(field));
      drawTotal();
    }
    function drawCapability() {
      const video = draft === videoDraft;
      deadline.min = video ? "0.2" : "1";
      deadline.step = video ? "any" : "1";
      deadline.max = video ? "3600" : "";
      deadline.required = video;
      deadlineHelp.textContent = "Максимальное время всей цепочки.";
      [concurrencyField, budgetField, formatField, policyField, manual].forEach(field => { field.hidden = video; });
      typeField.hidden = deadlineField.hidden = agent;
      total.hidden = !agent;
      rows.classList.toggle("bq-agent-steps", agent);
      output.options[0].hidden = agent;
      // «По типу запроса» не для агента; при возврате к типу запроса оно восстанавливается
      if (agent && output.value === "auto") {
        output.value = "plain";
        output.dataset.auto = "1";
      } else if (!agent && output.dataset.auto) {
        output.value = "auto";
        delete output.dataset.auto;
      }
      stepHelp.textContent = video
        ? "Брокер выбирает подходящий шаг до платной отправки. После отправки на другую модель не переключается."
        : "Таймаут задаёт максимальное время отдельного шага, прежде чем цепочка перейдёт к следующему.";
      if (nameInput) {
        nameInput.placeholder = video ? "video.generate" : "agent.triage";
      }
      drawSteps();
    }
    function switchDraft() {
      say("");
      draft.deadline = deadline.value;
      draft = !agent && cap.value === "video" ? videoDraft : otherDraft;
      deadline.value = draft.deadline;
      drawCapability();
    }
    cap.onchange = switchDraft;
    drawCapability();
    let lastSave;
    const save = async event => {
      event.preventDefault();
      if (busy) return;
      const target = existing ? queue.name : nameInput.value.trim();
      if (!target) return say("Укажите имя цепочки", true);
      if (!existing && queues.some(chain => chain.name === target)) return say("Цепочка с таким именем уже есть.", true);
      const { steps } = draft;
      const video = draft === videoDraft;
      if (video && steps.some(s=>!s.model)) return say("Выберите видеомодель для каждого шага.", true);
      if (video && new Set(steps.map(s=>s.model)).size !== steps.length)
        return say("Выберите разные видеомодели для каждого шага.", true);
      let deadlineMs = Math.round(Number(draft.deadlineBefore ?? deadline.value) * 1000);
      const needed = neededMs();
      if (video && needed > deadlineMs)
        return say("Сумма таймаутов шагов должна укладываться в дедлайн.", true);
      if (steps.some(step => !step.provider)) return say("Выберите модель или укажите поставщика для каждого шага.", true);
      let savedText = "Цепочка сохранена и включена", raised = "";
      if (!agent && needed > deadlineMs) {
        if (needed > MAX_DEADLINE_MS)
          return say("Уменьшите таймауты в параметрах. Общий предел — 3600 с.", true);
        draft.deadlineBefore ??= deadline.value;
        deadlineMs = Math.ceil(needed / 1000) * 1000;
        deadline.value = deadlineMs / 1000;
        raised = `Дедлайн увеличен до ${deadline.value} с по сумме таймаутов`;
        savedText += `. ${raised}.`;
      }
      const body = {
        expected_current: queue?.active_version ?? null,
        steps: steps.map(s => ({ ...s, timeout_ms: s.timeout_ms || STEP_TIMEOUT_MS })),
        ...(agent ? {} : { capability: cap.value, deadline_ms: deadlineMs }),
        ...(!video ? {
          json_required: output.value === "json" || (!agent && output.value === "auto" && cap.value === "structured"),
          data_policy: personal.value,
          ...(conc.value ? { max_concurrency: Number(conc.value) } : {}),
          ...(budget.value !== "" ? { budget_usd_day: budget.valueAsNumber } : {}),
        } : {}),
        ...(!existing ? { kind: kindSelect.value } : {}),
      };
      const fingerprint = JSON.stringify([target, body]);
      if (lastSave?.fingerprint !== fingerprint) lastSave = { fingerprint, op: crypto.randomUUID().replaceAll("-", "") };
      saveButton.disabled = true;
      try {
        await run("Проверяем и сохраняем цепочку…", async () => {
          let saved;
          try {
            saved = await api(`${base}/${enc(target)}/save`, { ...body, op: lastSave.op });
          } catch (err) {
            // поле уже поднято: без пояснения новое значение выглядело бы сохранённым
            if (!raised) throw err;
            const reason = String(err?.message ?? err).replace(/[.\s]+$/, "");
            throw Object.assign(new Error(`${reason}. ${raised}, но цепочка не сохранена.`, { cause: err }),
              { status: err?.status });
          }
          apply(saved, savedText, saveButton);
          ctx?.onQueueSaved?.(saved);
        }, saveButton);
      } finally {
        saveButton.disabled = false;
      }
    };
    const saveButton = h("button", { type: "submit", class: "primary bq-save" }, icon("check"), "Сохранить цепочку");
    return h("form", { class: "bq-edit", onsubmit: save },
      existing ? null : h("h4", {}, "Новая цепочка"),
      existing ? null : box("bq-edit-top", h("label", {}, "Имя", nameInput), h("label", {}, "Тип", kindSelect)),
      typeField,
      rows,
      total,
      add,
      h("details", { class: "bq-parameters" }, h("summary", {}, "Параметры"),
        box("bq-fields", deadlineField,
          concurrencyField, budgetField),
        stepHelp,
        timeouts,
        manual,
        box("bq-fields", formatField, policyField)),
      saveButton);
  }
  function newQueue() {
    say("");
    current = null;
    renderList();
    detail.replaceChildren(stepsForm());
  }
  load();
  return {
    refresh: ({ keepInput } = {}) => { if (!keepInput && !busy) return load(); },
    aim: ({ name } = {}) => {
      if (fixed) return;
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
