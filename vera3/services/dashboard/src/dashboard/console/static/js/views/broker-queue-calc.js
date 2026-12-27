/** Брокер → Цепочки: подписи и расчёты без DOM. */
import { chainName } from "./broker-labels.js";

export const QUEUES_PATH = "studio/broker/queues";
export const CAPABILITIES = ["chat:fast", "chat:smart", "chat:sales", "chat:code", "chat:edit", "chat:batch",
  "structured", "prefilter", "translate", "vision", "video"];
export const OPENCODE_TIMEOUT_MS = 300_000; // отвечает дольше других и выполняет задания по одному
const VIDEO_TIMEOUT_MS = 420_000;
export const STEP_TIMEOUT_MS = 8000;
export const SUBSCRIPTION_TIMEOUT_MS = 60_000; // подписочный CLI только запускается несколько секунд
export const MAX_DEADLINE_MS = 3_600_000;
const AGENT_SERVICE_MS = 30_000; // столько Брокер добавляет цепочке агента на ожидание слота и передачу подписке
const NO_RETRY_MS = 60_000; // цепочку со сроком не длиннее Брокер не повторяет
export const KIND = { system: "Системная", agent: "Для агента", request_type: "Для типа запроса" };
const REQUEST_NAMES = { "chat:fast": "Быстрый ответ", "chat:smart": "Сложный запрос", "chat:sales": "Продажи",
  "chat:code": "Код", "chat:edit": "Редактирование", "chat:batch": "Пакетный запрос",
  structured: "Структурированные данные", prefilter: "Предварительный отбор",
  translate: "Перевод", vision: "Изображения", video: "Видео" };
export const percent = share => Math.round(share * 100) + "%";
export const subscription = provider => provider === "codex-sub" || provider === "claude-sub" || provider === "opencode-sub";
/** «Автообновление в рамках семейства» есть не у всех подписок. */
export const followable = provider => subscription(provider) && provider !== "opencode-sub";
export const named = name => chainName(name) !== name;
export const requestName = name => Object.hasOwn(REQUEST_NAMES, name) ? REQUEST_NAMES[name] : name;
const modelName = s => s.model?.startsWith(s.provider + "/") ? s.model : [s.provider, s.model].filter(Boolean).join(" / ");
export const stepText = s => modelName(s) + (s.tier === "free" ? " · бесплатно" : s.tier === "paid" ? " · платно" : "")
  + " · " + s.timeout_ms / 1000 + " с" + (s.follow_latest ? " · автообновление" : "");
export const activeSettings = q => q.versions.find(v => v.version === q.active_version);
const smoke = q => /(^|[.-])smoke([.-]|$)/.test(q.name);
export const archived = q => q.kind !== "system" && q.active_version == null &&
  (smoke(q) || (q.versions.length > 0 && q.versions.every(v => v.status === "retired")));
export const editable = q => q.editable !== false && (q.kind !== "system" || q.editable === true);

function billingType(model) {
  const type = model.billing_type ?? model.price?.kind;
  return type === "subscription" || type === "local" ? type : null;
}

export function setModelTier(step, model) {
  const withoutTier = billingType(model) || subscription(model.owned_by);
  const explicitlyFree = model.id?.endsWith(":free");
  if (!withoutTier && (explicitlyFree || step.tier === "free")) step.tier = "free";
  else delete step.tier;
}

/** Черновики формы: у видео и остальных типов свои шаги и дедлайн. Шаги черновика — те же объекты, что initialSteps. */
export function formDrafts(source) {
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
  return { sourceIsVideo, initialSteps, otherDraft, videoDraft };
}

export const neededMs = steps => steps.reduce((sum, s) => sum + (s.timeout_ms || STEP_TIMEOUT_MS), 0);

/** При сохранении Брокер не укорачивает срок, заданный больше суммы шагов, и не убирает повторы. */
export function keptMs(source, steps) {
  const savedMs = steps.reduce((sum, s) => sum + s.timeout_ms, 0);
  return !source ? 0 : source.deadline_ms > savedMs ? source.deadline_ms
    : source.deadline_ms > NO_RETRY_MS ? NO_RETRY_MS + 1 : 0;
}

/** «Всего до N с» у цепочки агента: `run_deadline_ms` Брокера. */
export const totalMs = (steps, kept) => Math.max(neededMs(steps) + AGENT_SERVICE_MS, kept);

/** Таймаут нового шага видео в пределах 3600 с на всю цепочку. */
export function videoStepTimeout(steps) {
  const used = steps.reduce((sum,s)=>sum + s.timeout_ms, 0);
  return { used, timeout: Math.min(VIDEO_TIMEOUT_MS, 3600000 - used) };
}

/** Первое нарушенное правило шагов перед сохранением или null. */
export function stepsProblem({ steps, video, needed, deadlineMs }) {
  if (video && steps.some(s=>!s.model)) return "Выберите видеомодель для каждого шага.";
  if (video && new Set(steps.map(s=>s.model)).size !== steps.length)
    return "Выберите разные видеомодели для каждого шага.";
  if (video && needed > deadlineMs)
    return "Сумма таймаутов шагов должна укладываться в дедлайн.";
  if (steps.some(step => !step.provider)) return "Выберите модель или укажите поставщика для каждого шага.";
  return null;
}

/** Тело `{name}/save` без `op`; `kind` только у новой цепочки. */
export function saveBody({ queue, agent, video, steps, capability, deadlineMs, output, dataPolicy,
  concurrency, budget, budgetNumber, kind }) {
  return {
    expected_current: queue?.active_version ?? null,
    steps: steps.map(s => ({ ...s, timeout_ms: s.timeout_ms || STEP_TIMEOUT_MS })),
    ...(agent ? {} : { capability, deadline_ms: deadlineMs }),
    ...(!video ? {
      json_required: output === "json" || (!agent && output === "auto" && capability === "structured"),
      data_policy: dataPolicy,
      ...(concurrency ? { max_concurrency: Number(concurrency) } : {}),
      ...(budget !== "" ? { budget_usd_day: budgetNumber } : {}),
    } : {}),
    ...(!queue ? { kind } : {}),
  };
}
