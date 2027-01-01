/** Единственный вход в API очереди. Типы ответов — `console/contracts.py`. */

const READ_MS = 25000;
const WRITE_MS = 30000;
/** Сервер сам ждёт чужую систему или очередь дольше обычного срока: проверка ключа, чтение биржи, перенос. */
export const LONG_MS = 75000;
const NO_DATA = "Нет ответа. Проверьте соединение и обновите данные.";
const NO_ANSWER = "Ответа нет. Действие могло выполниться, обновите данные";
const NO_ANSWER_TASK = "Ответа нет. Действие могло выполниться, проверьте карточку";

const SESSION_ENDED = "Сессия закончилась";
const SIGNED_IN_CHECK_MS = 5000;
let sessionNotice = null;

/** Вход снова действует: плашка убирается, экран и набранное остаются как были. */
async function checkSignedIn() {
  if (!sessionNotice || document.hidden) return;
  const response = await fetch("api/prefs", { credentials: "same-origin", cache: "no-store",
    signal: AbortSignal.timeout(5000) }).catch(() => null);
  if (response?.status === 401) {
    handleSession401(response);
    return;
  }
  if (!response?.ok || !sessionNotice) return;
  clearInterval(sessionNotice.timer);
  removeEventListener("focus", checkSignedIn);
  document.removeEventListener("visibilitychange", checkSignedIn);
  sessionNotice.node.remove();
  sessionNotice = null;
}

/** Сервер ответил 401: страница не перезагружается, набранное остаётся. Одна плашка на все запросы;
 * вход открывается в новой вкладке, а эта сама замечает, что он снова действует. */
function sessionEnded() {
  if (sessionNotice) return;
  const text = document.createElement("span");
  text.textContent = SESSION_ENDED + ". Набранное на месте.";
  const enter = document.createElement("a");
  enter.href = "./";
  enter.target = "_blank";
  enter.rel = "noopener";
  enter.textContent = "Войти";
  const node = document.createElement("div");
  node.id = "session-lost";
  node.setAttribute("role", "alert");
  node.append(text, enter);
  document.body.append(node);
  sessionNotice = { node, timer: setInterval(checkSignedIn, SIGNED_IN_CHECK_MS) };
  addEventListener("focus", checkSignedIn);
  document.addEventListener("visibilitychange", checkSignedIn);
}

/** Ошибка запроса после 401: `session` — экран оставляет прежние данные, плашка уже сказала главное. */
let redirecting = false;
export function handleSession401(response) {
  if (redirecting) return;
  if (response.headers.get("X-Vera-Session-Reason") === "expired") {
    sessionEnded();
    return;
  }
  redirecting = true;
  if (sessionNotice) {
    clearInterval(sessionNotice.timer);
    removeEventListener("focus", checkSignedIn);
    document.removeEventListener("visibilitychange", checkSignedIn);
    sessionNotice = null;
  }
  document.body.replaceChildren();
  location.replace("./");
}

export const sessionError = (expired = false) => Object.assign(new Error(SESSION_ENDED),
  { status: 401, session: true, expired });

/** Запрос со сроком на весь ответ, вместе с телом. Сам не повторяется.
 * Запись без ответа могла выполниться, и сообщение говорит об этом. `write: false` у POST, который только читает.
 * `card: true` — запись в карточку задачи. `unknown` у ошибки: прошла ли запись, неизвестно. `late`: вышел срок. Отмену самим экраном получает экран, без замены текста.
 * На 401 показывает плашку `sessionEnded`; `session: false` в `limits` — 401 разбирает сам вызвавший (выход). */
export async function exchange(path, { signal, ...options } = {}, limits = {}) {
  const { write = (options.method ?? "GET") !== "GET" } = limits;
  const own = new AbortController();
  const stop = () => own.abort();
  const timer = setTimeout(stop, limits.ms ?? (write ? WRITE_MS : READ_MS));
  if (signal?.aborted) stop();
  signal?.addEventListener("abort", stop);
  const lost = (more) => Object.assign(new Error(!write ? NO_DATA : limits.card ? NO_ANSWER_TASK : NO_ANSWER), { unknown: write }, more);
  try {
    const response = await fetch(path, { credentials: "same-origin", ...options, signal: own.signal });
    const body = await response.json().catch((error) => {
      if (error instanceof SyntaxError) return null;
      throw error;
    });
    // Ответил не Пульт, а сервер перед ним: дошла ли запись, неизвестно.
    if (write && response.status > 500 && typeof body?.detail !== "string") throw lost({ status: response.status });
    if (response.status === 401 && limits.session !== false) handleSession401(response);
    return { response, body };
  } catch (error) {
    if (error.status || (signal?.aborted && signal.reason?.name !== "TimeoutError")) throw error;
    throw lost({ late: own.signal.aborted, cause: error });
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener("abort", stop);
  }
}

/** Код этой вкладки сервер больше не отдаёт: вышла новая сборка. Метка в адресе обходит копию в Cloudflare. */
export const foreignBuild = () => fetch(new URL("./kit.js?check=" + Date.now(), import.meta.url),
  { cache: "no-store", signal: AbortSignal.timeout(5000) }).then((r) => r.status === 404, () => false);

async function request(path, options, { badGatewayDelays = [], ...limits } = {}) {
  let { response, body } = await exchange(path, options, limits);
  for (const delay of badGatewayDelays) {
    if (response.status !== 502) break;
    await new Promise(resolve => setTimeout(resolve, delay));
    ({ response, body } = await exchange(path, options, limits));
  }
  if (response.status === 401) throw sessionError(response.headers.get("X-Vera-Session-Reason") === "expired");
  if (!response.ok) {
    const detail = typeof body?.detail === "string" ? body.detail : `Ошибка ${response.status}`;
    throw Object.assign(new Error(detail), {status:response.status});
  }
  return body;
}

const post = (path, payload, signal, limits) => request(path, {
  method: "POST", signal,
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify(payload ?? {}),
}, limits);

const put = (path, payload, limits) => request(path, {
  method: "PUT",
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify(payload ?? {}),
}, limits);

const enc = encodeURIComponent;
const taskPath = (room, id) => `api/tasks/${enc(room)}/${enc(id)}`;
const postTask = (room, id, path, payload) => post(`${taskPath(room, id)}/${path}`, payload, undefined, {card:true});

async function queueRequest(path) {
  try {
    return await request(path);
  } catch (error) {
    if (error.late) throw new Error("Задачи не загрузились за 25 с. Обновите доску.");
    throw error;
  }
}

export const api = {
  names: () => request("api/names"),
  promptProposals: () => request("api/prompt-proposals", {cache:"no-store",signal:AbortSignal.timeout(15000)}),
  decidePrompt: (id, decision) => post("api/prompt-proposals/" + enc(id), decision, undefined, {ms:LONG_MS}),
  officeProjects: () => request("api/office-projects"),
  createOfficeProject: data => post("api/office-projects/create", data, undefined, {ms:LONG_MS}),
  previewOfficeTransfer: data => post("api/office-projects/preview", data, undefined, {write:false}),
  transferOfficeProject: data => post("api/office-projects/transfer", data, undefined, {ms:LONG_MS}),
  saveOfficeProject: (key, scope, data) => put("api/office-projects/" + enc(key) + "?scope=" + enc(scope), data, {ms:LONG_MS}),
  connectors: () => request("api/connectors"),
  threadsStatus: () => request("threads/status"),
  threadsConnect: () => post("threads/connect", {}),
  threadsSecret: secret => post("threads/secret", {secret}),
  threadsProbe: () => post("threads/probe", {}),
  telegramRevoke: (id, revision) => post("api/connectors/telegram/revoke", {id, revision, confirmed:true}),
  whatsapp: (action, target = {}) => post("api/connectors/whatsapp/" + enc(action),
    {...target, confirmed:action === "start" || action === "revoke"}),
  listener: (mode, id, data) => post("api/connectors/listener/" +
    (mode === "approve" ? "approve" : enc(id) + "/" + mode), id && mode === "approve" ? {...data, expected:id} : data),
  disconnect: (key, active) => post("api/connectors/" + enc(key) + "/disconnect", {confirmed:true, active}),
  zaloPersonal: action => post("api/connectors/zalo/personal/" + enc(action),
    {confirmed:action === "start" || action === "revoke"}),
  inbox: (options = {}, requestOptions) => {
    const query = new URLSearchParams();
    for (const [k,v] of Object.entries(options)) if (v) query.set(k,v);
    return request("api/inbox?" + query, requestOptions);
  },
  inboxFeed: (since = "") => request("api/inbox/feed?" + new URLSearchParams({ since })),
  inboxDispatcherRoute: signal => request("api/inbox/dispatcher-route", {signal}),
  inboxMessage: (id, signal) => request("api/inbox/" + enc(id) + "/message",
    {signal, cache:"no-store", redirect:"error"}),
  inboxTask: id => post("api/inbox/" + enc(id) + "/task", {}),
  agentRules: agent => request("api/inbox/rules?" + new URLSearchParams({agent})),
  saveAgentRules: (text, agent) => put("api/inbox/rules", {text, agent}),
  revertAgentRules: agent => post("api/inbox/rules/revert", {agent}),
  inboxRecovery: (before, signal) => request("api/inbox/recovery?before=" + enc(before || 0), {signal}),
  retryInbox: id => post("api/inbox/" + enc(id) + "/retry", {}),
  closeInboxWithoutTask: id => post("api/inbox/" + enc(id) + "/close-without-task", {}),
  chatRules: project => request("api/inbox/rules/chats?" + new URLSearchParams({project})),
  saveChatRules: (text, chat) => put("api/inbox/rules", {text, chat}),
  inboxRuleProjects: () => request("api/inbox/rules/projects"),
  inboxRules: project => request(project ? "api/inbox/rules?" + new URLSearchParams({project}) : "api/inbox/rules"),
  saveInboxRules: (text, project) => put("api/inbox/rules", project ? {text, project} : {text}),
  revertInboxRules: project => post("api/inbox/rules/revert", project ? {project} : {}),
  inboxAnswer: (id, answer) => post("api/inbox/" + enc(id) + "/clarification", {answer}),
  inboxExpected: id => post("api/inbox/" + enc(id) + "/expected", {}),
  inboxDismissReply: (id, revision) => post("api/inbox/" + enc(id) + "/dismiss-reply", {revision}),
  queue: (tab, area = null, project = null) => {
    const query = new URLSearchParams({ tab });
    if (area) query.set("area", area);
    if (project !== null) query.set("project", project);
    return queueRequest(`api/queue?${query}`);
  },
  boardQueue: () => queueRequest("api/queue/board"),
  attention: () => request("api/desktop/attention", { cache: "no-store" }),
  ownerQuestions: () => request("api/desktop/questions", { cache: "no-store" }),
  queueCompleted: (before = null, filters = {}) => {
    const query = new URLSearchParams();
    if (before !== null) query.set("before", before);
    for (const [key, value] of Object.entries(filters)) if (value) query.set(key, value);
    return queueRequest("api/queue/completed" + (query.size ? "?" + query : ""));
  },
  queueSearch: (text, before = null, signal) => {
    const query = new URLSearchParams({q: text});
    if (before !== null) query.set("before", before);
    return request("api/queue/search?" + query, {signal, cache: "no-store"});
  },
  queueChanges: (since, activeOnly = false) =>
    request(`api/queue/changes?since=${enc(since)}${activeOnly ? "&active_only=true" : ""}`),
  prefs: () => request("api/prefs"),
  setPref: (key, value, { updatedAt, ...options } = {}) => request(`api/prefs/${enc(key)}`, {
    method: "PUT", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ value, updated_at: updatedAt }), ...options }),
  taskSource: (room, id, signal) => request(taskPath(room, id) + "/source",
    {signal, cache:"no-store", redirect:"error"}),
  taskOrigin: (room, id, area) => request(taskPath(room, id) + "/origin" + (area === "all" ? "" : "?area=" + enc(area)),
    {cache:"no-store", redirect:"error"}),
  task: (room, id) => request(taskPath(room, id)),
  act: (room, id, action, reason, request_id) => postTask(room, id, "actions/" + enc(action), { reason, request_id }),
  handoff: (room, id, to, hours, version) => postTask(room, id, "handoff",
    {to, estimate_hours: hours, expected_fencing_token: version}),
  closeQuestion: (room, id, qid, reason, version) =>
    postTask(room, id, "close-question", {qid, reason, expected_fencing_token: version}),
  answer: (room, id, qid, text) => postTask(room, id, "answer", { qid, text }),
  addNote: (room, id, text, client_id, rework = false) => postTask(room, id, "notes", { text, client_id, rework }),
  linkTask: (room, id, link) => postTask(room, id, "links", link),
  personalTask: (room, id, personal) => postTask(room, id, "personal", { personal }),
  personalEvent: (id, personal) => post("api/inbox/" + enc(id) + "/personal", { personal }),
  overview: () => request("api/overview"),
  // Стол берёт те же сведения без ушедших сессий и дневных графиков.
  deskOverview: () => request("api/overview?desk=true"),
  desktopGantt: (period,offset) => request("api/desktop/gantt?" + new URLSearchParams(offset ? {period,offset} : {period}),
    {signal:AbortSignal.timeout(10000)}),
  sniffer: (part, signal) => request("api/sniffer/" + part,
    { signal, cache: "no-store", redirect: "error" }, { badGatewayDelays: [2000, 4000, 8000] }),
  snifferRetry: (key, op) => post("api/sniffer/reject-retry", { key, request_id: op }),
  snifferSessionStart: phone => post("api/sniffer/session/start", { phone }),
  snifferSessionVerify: (flowId, code, password) =>
    post("api/sniffer/session/verify", { flow_id: flowId, code, password }),
  hubStatus: () => request("api/hub/status"),
  hubCheck: (project, slug) => post("api/hub/check", { project, slug }),
  hubAccess: signal => request("api/vera/hub/access", { signal, cache:"no-store" }),
  hubAccessLog: signal => request("api/vera/hub/access/log", { signal, cache:"no-store" }),
  setHubAccess: (change, signal) => post("api/vera/hub/access", change, signal),
  grantAllHubAccess: (target, signal) => post("api/vera/hub/access/all", target, signal),
  agents: signal => request("api/agents", { signal }),
  deskAgents: signal => request("api/agents?desk=true", { signal }),
  financier: signal => request("api/finance/financier", {signal}),
  hubAgents: signal => request("api/vera/hub/admin", {signal, cache:"no-store"}),
  agentActivity: signal => request("api/agents/activity", { signal }),
  agentRoles: signal => request("api/agents/roles", { signal }),
  agentConnectors: signal => request("api/agents/connectors", { signal, cache:"no-store" }),
  setAgentConnector: (payload, signal) => post("api/agents/connectors", payload, signal),
  assignAgent: payload => post("api/agents/assign", payload),
  assignments: signal => request("api/agents/assignments", {signal, cache:"no-store"}),
  assignment: (id, signal) => request("api/agents/assignments/" + enc(id), {signal, cache:"no-store"}),
  personalKeepers: signal => request("api/agents/personal-keepers", {signal, cache:"no-store"}),
  setPersonalKeepers: sessions => put("api/agents/personal-keepers", {sessions}),
  setPersonalWait: minutes => put("api/agents/personal-keepers/wait", {minutes}),
  setDispatcherMode: mode => put("api/agents/dispatcher-mode", { mode }),
  agentQueueChain: signal => request("api/studio/broker/queues", {signal}),
  sla: (days) => request(`api/sla?days=${enc(days)}`),
  sites: (host, days) => request(`api/sites?host=${enc(host)}&days=${enc(days)}`),
  dotSubscription: () => request("api/dot-subscription"),
  cloudPickup: () => request("api/cloud-pickup"),
  cloudPickupSave: (record) => post("api/cloud-pickup", record),
  cloudPickupRemove: (name) => post("api/cloud-pickup/remove", { name }),
  cloudPickupCheck: (name) => post("api/cloud-pickup/check", { name }),
  duetWake: () => request("api/duet-wake"),
  duetWakeSave: (address, token) => post("api/duet-wake", { address, token }),
  duetWakeCheck: () => post("api/duet-wake/check", {}),
  cloudflare: () => request("api/sites/cloudflare"),
  cloudflareConnect: (token) => post("api/sites/cloudflare", { token }, undefined, {ms:LONG_MS}),
  cloudflareDisconnect: () => request("api/sites/cloudflare", { method: "DELETE" }),
  logout: () => post("logout", undefined, undefined, {session:false}),
  logoutAll: () => post("logout-all", undefined, undefined, {session:false}),
};
