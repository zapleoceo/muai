/** Брокер → Цепочки: форма цепочки — тип, настройки, дедлайн и общий срок. */
import { box, h, icon } from "../kit.js";
import {
  CAPABILITIES, KIND, activeSettings, formDrafts, keptMs, neededMs, requestName, subscription, totalMs,
} from "./broker-queue-calc.js";
import { saveQueue } from "./broker-queue-save.js";
import { addStepButton, drawSteps } from "./broker-queue-steps.js";

/** Форма правки `queue` или новой цепочки. Состояние формы — объект `form`, его получают шаги и сохранение. */
export function stepsForm(screen, queue) {
  const { say } = screen;
  const existing = Boolean(queue);
  const system = queue?.kind === "system";
  const source = queue && (activeSettings(queue) ?? queue.versions.at(-1));
  const { sourceIsVideo, initialSteps, otherDraft, videoDraft } = formDrafts(source);
  const form = { screen, queue, existing, system, source, otherDraft, videoDraft,
    draft: sourceIsVideo ? videoDraft : otherDraft,
    // чей таймаут выбран человеком: правленный здесь и сохранённый у подписочного шага
    ownTimeout: new WeakSet(initialSteps.filter(s => subscription(s.provider))),
    // цепочка агента: модели, порядок и таймауты; тип запроса и общее время следуют из них
    agent: existing ? queue.kind === "agent" && !sourceIsVideo : true,
    lastSave: undefined };
  const nameInput = existing ? null : h("input", { name: "name", placeholder: "agent.triage", "aria-label": "Имя цепочки" });
  const kindSelect = existing ? null : h("select", { "aria-label": "Тип", onchange: () => {
    form.agent = kindSelect.value === "agent";
    switchDraft();
  } },
    ...["agent", "request_type"].map(k => h("option", { value: k }, KIND[k])));
  const options = [...new Set([...CAPABILITIES, ...(source ? [source.capability] : [])])];
  const cap = h("select", { "aria-label": "Тип запроса", disabled: system },
    ...options.map(c => h("option", { value: c }, requestName(c))));
  cap.value = source?.capability || "chat:fast";
  const deadline = h("input", { type: "number", "aria-label": "Дедлайн, с", value: form.draft.deadline,
    oninput: () => { delete form.draft.deadlineBefore; } });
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
  Object.assign(form, { nameInput, kindSelect, cap, deadline, conc, budget, output, personal, rows, timeouts, manualSteps });
  const add = form.add = addStepButton(form);
  const concurrencyField = h("label", {}, "Параллельность", conc, h("small", {}, "Сколько запросов выполняются одновременно."));
  const budgetField = h("label", {}, "Дневной бюджет, USD", budget);
  const formatField = h("label", {}, "Формат ответа", output);
  const policyField = h("label", {}, "Политика данных", personal);
  const manual = h("details", { class: "bq-manual" }, h("summary", {}, "Модели вручную"), manualSteps);
  const deadlineHelp = h("small", {});
  const typeField = box("bq-edit-top", h("label", {}, "Тип запроса", cap));
  const deadlineField = h("label", {}, "Дедлайн, с", deadline, deadlineHelp);
  const stepHelp = h("p", { class: "bq-help" });
  const kept = keptMs(source, form.draft.steps);
  form.drawTotal = () => {
    total.textContent = `Всего до ${Math.ceil(totalMs(form.draft.steps, kept) / 1000)} с: таймауты шагов и время на ожидание.`;
  };
  // deadlineBefore — дедлайн до подъёма под сумму таймаутов, пока цепочка с ним не сохранена
  form.restoreDeadline = () => {
    const { draft } = form;
    if (draft.deadlineBefore === undefined || !(neededMs(draft.steps) <= Number(draft.deadlineBefore) * 1000)) return;
    deadline.value = draft.deadlineBefore;
    delete draft.deadlineBefore;
    say(`Дедлайн снова ${deadline.value} с: сумма таймаутов в него укладывается.`);
  };
  function drawCapability() {
    const video = form.draft === videoDraft;
    const { agent } = form;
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
    drawSteps(form);
  }
  function switchDraft() {
    say("");
    form.draft.deadline = deadline.value;
    form.draft = !form.agent && cap.value === "video" ? videoDraft : otherDraft;
    deadline.value = form.draft.deadline;
    drawCapability();
  }
  cap.onchange = switchDraft;
  drawCapability();
  const saveButton = form.saveButton = h("button", { type: "submit", class: "primary bq-save" }, icon("check"), "Сохранить цепочку");
  return h("form", { class: "bq-edit", onsubmit: event => saveQueue(form, event) },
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
