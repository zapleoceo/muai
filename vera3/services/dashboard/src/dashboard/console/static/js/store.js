/** Клиентское хранилище пульта (docs/console-live-store.md): ресурсы по ключам, темы потока,
 * только изменения. Экраны и виджеты подписаны на ресурс и сами в сеть не ходят. */
import { api } from "./api.js";
import { boardColumn, GROUPS, statusOf } from "./ui.js";

const resources = new Map();
const RETRY_MS = 10_000;
const readWatchers = new Set();
let generation = 0;

const same = (a, b) => a === b || JSON.stringify(a) === JSON.stringify(b);

function resource(key) {
  const r = resources.get(key);
  if (!r) throw new Error(`store: ресурс ${key} не объявлен`);
  return r;
}

function emptyDiff(full) {
  return { added: new Set(), changed: new Set(), removed: new Set(), full };
}

const tell = (r, diff) => { for (const listener of [...r.listeners]) listener(r.state, diff); };

function reportRead(r, pending) {
  for (const observe of readWatchers) observe(r.key, pending);
  return pending;
}

/** Чтение удалось: время данных и снятая ошибка. Подписчик узнаёт о снятой ошибке, даже если строки те же. */
function confirmed(r) {
  const failed = r.state.error;
  r.state = { ...r.state, error: null, lost: false, denied: false, at: Date.now() };
  if (failed) tell(r, emptyDiff(false));
}

/** Данные на экране остаются прежними, время их чтения — в `at`.
 * `lost` — сорвалось чтение целиком, а не одни изменения. `denied` — отказ в доступе: держится до удачного чтения. */
function missed(r, error, whole) {
  // Сессия закончилась: о ней говорит плашка из api.js, уже показанные данные не меняются.
  if (error?.session && r.state.ready && !r.spec.clearOnDenied) return;
  // A signed but expired session preserves the draft in this tab (#1020).
  // Revoked/unknown 401 and explicit 403 are real access denials.
  const denied = ([401, 403].includes(error?.status) && !error?.expired) || r.state.denied;
  r.state = { ...r.state, error, denied, lost: whole || r.state.lost };
  // Question text is private. No stale data after an explicit denial, including 401.
  if (denied && r.spec.clearOnDenied) {
    r.state = { ...r.state, items: new Map(), order: [], ready: true };
  }
  age(r);
  tell(r, emptyDiff(false));
}

function publish(r, diff, metaChanged) {
  if (!diff.added.size && !diff.changed.size && !diff.removed.size && !metaChanged && !diff.full) return;
  r.version += 1;
  tell(r, diff);
}

/** Целиком: новый набор сверяется со старым, подписчик получает точный список правок. */
function applyFull(r, data) {
  const { items = [], meta = null, cursor = null } = data;
  const next = new Map(items.map((item) => [r.spec.keyOf(item), item]));
  // Новые параметры — новый экран, даже если строки совпали: подписчик перерисует фильтры.
  const diff = emptyDiff(!r.state.ready || r.shownParams !== r.params);
  r.shownParams = r.params;
  for (const [key, item] of next) {
    if (!r.state.items.has(key)) diff.added.add(key);
    else if (!same(r.state.items.get(key), item)) diff.changed.add(key);
  }
  for (const key of r.state.items.keys()) if (!next.has(key)) diff.removed.add(key);
  const metaChanged = !same(r.state.meta, meta);
  r.state = { ...r.state, items: next, order: [...next.keys()], meta, cursor, ready: true };
  publish(r, diff, metaChanged);
}

function applyDelta(r, data) {
  const items = new Map(r.state.items);
  const diff = emptyDiff(false);
  for (const item of data.items ?? []) {
    const key = r.spec.keyOf(item);
    if (!items.has(key)) diff.added.add(key);
    else if (!same(items.get(key), item)) diff.changed.add(key);
    else continue;
    items.set(key, item);
  }
  for (const key of data.removed ?? []) if (items.delete(key)) diff.removed.add(key);
  const meta = data.meta === undefined ? r.state.meta : data.meta;
  const metaChanged = !same(r.state.meta, meta);
  r.state = { ...r.state, items, order: [...items.keys()], meta, cursor: data.cursor ?? r.state.cursor };
  publish(r, diff, metaChanged);
}

/** Полное чтение не ждёт предыдущего: зависший ответ не держит экран, а опоздавший отбрасывается (null вместо true). */
function full(r) {
  const gen = ++generation;
  r.fullGen = gen;
  r.startedAt = Date.now();
  const asked = r.params;
  const promise = r.spec.load(asked, r.state.ready ? r.state.cursor : null).then((data) => {
    // Ответ на прежние параметры (фильтр уже сменили) или опередивший более новое чтение — не нужен.
    if (gen < r.applied || asked !== r.params) return null;
    r.applied = gen;
    r.fullAt = Date.now();
    confirmed(r);
    age(r);
    if (data?.unchanged) r.state = { ...r.state, cursor: data.cursor ?? r.state.cursor };
    else applyFull(r, data);
    return true;
  }, (error) => {
    if (gen < r.applied || asked !== r.params) return false;
    // An older successful read must never restore cleared private questions.
    if (r.spec.clearOnDenied && !error?.expired && [401, 403].includes(error?.status)) r.applied = gen;
    missed(r, error, true);
    return false;
  });
  r.loading = promise.finally(() => { if (r.fullGen === gen) r.loading = null; });
  return reportRead(r, promise);
}

/** Фоновое чтение целиком (поток, таймер, опрос): пока идёт одно, второе такое же не начинается.
 * Сигналы за это время сливаются в одно чтение сразу после него: оно увидит всё, что изменилось. */
function background(r) {
  const running = r.loading ?? r.deltaRun;
  if (!running) return full(r);
  r.queued ??= running.then(() => {
    r.queued = null;
    return background(r);
  });
  return r.queued;
}

/** Изменения с курсора; пока идёт одно чтение, следующие сигналы сливаются в одно.
 * Ресурс без `changes` (страница целиком) перечитывается с курсором-etag: без изменений
 * сервер отвечает `{unchanged}` без тела. */
function delta(r) {
  if (r.deltaRun) {
    r.deltaAgain = true;
    return r.deltaRun;
  }
  const gen = ++generation;
  r.startedAt = Date.now();
  const asked = r.params;
  const read = r.spec.changes
    ? r.spec.changes(r.state.cursor, r.params)
    : r.spec.load(r.params, r.state.cursor).then((data) => (data?.unchanged ? data : { ...data, whole: true }));
  r.deltaRun = read.then((data) => {
    if (gen < r.applied || asked !== r.params) return true;
    if (data.full) return full(r);
    r.applied = gen;
    confirmed(r);
    if (!r.spec.changes) {  // прочитано целиком: возраст считается заново
      r.fullAt = Date.now();
      age(r);
    }
    if (data.unchanged) r.state = { ...r.state, cursor: data.cursor ?? r.state.cursor };
    else if (data.whole) applyFull(r, data);
    else applyDelta(r, data);
    return true;
  }, (error) => {
    if (gen >= r.applied && asked === r.params) missed(r, error, false);
    return false;
  }).finally(() => {
    r.deltaRun = null;
    if (r.deltaAgain) {
      r.deltaAgain = false;
      delta(r);
    }
  });
  return reportRead(r, r.deltaRun);
}

function wake(r) {
  if (!r.listeners.size) {
    r.stale = true;
    return Promise.resolve(true);
  }
  // У тяжёлой сводки пауза от начала прошлого чтения: первый сигнал читается сразу, остальные — одним чтением в её конце.
  const wait = r.state.ready && r.spec.pauseMs ? r.startedAt + r.spec.pauseMs - Date.now() : 0;
  if (wait > 0) {
    r.paused ??= setTimeout(() => { r.paused = null; wake(r); }, wait);
    return Promise.resolve(true);
  }
  if (r.loading || !r.state.ready || (r.spec.changes && r.state.cursor === null)) return background(r);
  return delta(r);
}

/** Пока ресурс на экране: полное чтение по возрасту и повтор после сбоя. Без подписчиков таймера нет. */
function age(r) {
  clearTimeout(r.aging);
  r.aging = null;
  const wait = r.state.error ? RETRY_MS : r.spec.everyMs;
  if (r.listeners.size && wait) r.aging = setTimeout(() => (r.state.error ? wake(r) : background(r)), wait);
}

export const store = {
  promptProposals(force = false) {
    if (force) reads.delete("prompt-proposals");
    return read("prompt-proposals", api.promptProposals, [], 60000);
  },
  async decidePrompt(id, decision) {
    try { return await api.decidePrompt(id, decision); }
    finally { reads.delete("prompt-proposals"); }
  },
  /** spec: {topics, keyOf, load(params, cursor), changes?(cursor, params), params?, pauseMs?} */
  define(key, spec) {
    resources.set(key, {
      key, spec, params: spec.params ?? null, listeners: new Set(), seen: {}, version: 0,
      state: { items: new Map(), order: [], meta: null, cursor: null, ready: false, error: null, lost: false, denied: false, at: null },
      loading: null, queued: null, deltaRun: null, deltaAgain: false, stale: false, startedAt: 0, fullAt: 0, aging: null, paused: null, applied: 0, fullGen: 0,
    });
  },

  get: (key) => resource(key).state,

  /** Уведомление о начатом чтении, без таймера и без новой подписки на данные. */
  watchReads: (observe) => { readWatchers.add(observe); },

  /** Параметры, к которым относится текущее состояние ресурса. */
  params: (key) => resource(key).params,

  /** Подписка; первая загружает ресурс, уже загруженный отдаётся сразу. */
  subscribe(key, listener) {
    const r = resource(key);
    r.listeners.add(listener);
    if (!r.state.ready && !r.loading) full(r);
    else if (r.state.ready && r.spec.everyMs && Date.now() - r.fullAt >= r.spec.everyMs) background(r);
    else if (r.stale) wake(r);
    r.stale = false;
    age(r);
    if (r.state.ready) queueMicrotask(() => r.listeners.has(listener) && listener(r.state, { ...emptyDiff(true) }));
    return () => {
      r.listeners.delete(listener);
      if (r.listeners.size) return;
      clearTimeout(r.aging);
      r.aging = null;
    };
  },

  /** Состояние после текущей или первой загрузки — для чтений вне подписки. */
  async current(key) {
    const r = resource(key);
    if (!r.state.ready && !r.loading) full(r);
    if (r.loading) await r.loading;
    if (r.deltaRun) await r.deltaRun;
    return r.state;
  },

  refresh: (key) => full(resource(key)),

  /** То же без участия человека: не начинает второе чтение ресурса, пока идёт первое. */
  reread: (key) => background(resource(key)),

  /** Новые параметры ресурса (фильтр на сервере, страница): перечитать целиком. */
  setParams(key, params) {
    const r = resource(key);
    if (same(r.params, params)) return Promise.resolve(true);
    r.params = params;
    r.state = { ...r.state, cursor: null };
    return full(r);
  },

  /** Сигнал потока. topic "*" (старый кадр без темы, resync) — перечитать все ресурсы. */
  topic(topic, cursor = null, { initial = false } = {}) {
    if (!initial) for (const [key, entry] of [...reads]) if (topic === "*" || entry.topics.includes(topic)) drop(key);
    const jobs = [];
    for (const r of resources.values()) {
      if (topic !== "*" && !r.spec.topics.includes(topic)) continue;
      if (topic === "*") {
        jobs.push(r.listeners.size ? full(r) : Promise.resolve(r.stale = true));
        continue;
      }
      const known = r.seen[topic];
      r.seen[topic] = cursor;
      // Первый hello только запоминает курсоры: данные только что прочитаны.
      // У ресурса с курсором той же темы сверяем сам курсор — чтение могло опередить поток.
      if (initial && known === undefined) {
        if (r.spec.cursorTopic !== topic || r.state.cursor === null || String(r.state.cursor) === String(cursor)) continue;
      } else if (cursor !== null && known === cursor) {
        continue;
      }
      jobs.push(wake(r));
    }
    return Promise.all(jobs).then((results) => !results.includes(false));
  },
};

/* --- Ресурс `tasks`: открытые карточки и счётчики завершённых, дельта по журналу. --- */
export const taskKey = (item) => JSON.stringify([item.room, item.task_id]);

const queueMeta = (data) => ({
  generatedAt: data.generated_at, doneDay: data.done_day, doneProjects: data.done_projects, completedCount: data.completed_count,
});

store.define("tasks", {
  topics: ["tasks"],
  everyMs: 90_000,  // аренда, сверка с GitHub: о них поток не сообщает; старше двух минут сцена стола не верит доске
  cursorTopic: "tasks",
  keyOf: taskKey,
  async load() {
    const data = await api.boardQueue();
    // без списка ответ неполный: пустая доска означала бы «карточек нет»
    if (!Array.isArray(data?.items)) throw new Error("Неполный ответ доски");
    return { items: data.items, cursor: data.cursor, meta: queueMeta(data) };
  },
  async changes(cursor) {
    const data = await api.queueChanges(cursor, true);
    if (data.full) return { full: true };
    const removed = data.removed.map(([room, id]) => JSON.stringify([room, id]));
    return { items: data.items, removed,
      cursor: data.cursor, meta: queueMeta(data) };
  },
});

/** Сводка «что зависло» по разделам меню: одна серверная сводка на все окна. Живые темы будят пересчёт;
 * источники без своей темы (предложения правил, согласования) догоняет `ATTENTION_POLL_MS` в main.js. */
store.define("attention", {
  topics: ["tasks", "inbox", "inbox_feed"],
  pauseMs: 15_000,
  everyMs: 60_000,
  keyOf: () => "",
  async load() {
    const data = await api.attention();
    if (!data || typeof data.sections !== "object" || !Array.isArray(data.unavailable)) throw new Error("Неполная сводка");
    return { meta: data };
  },
});

const questionKey = (item) => JSON.stringify([item.room, item.task_id, item.qid]);
store.define("ownerQuestions", {
  topics: [],
  keyOf: questionKey,
  clearOnDenied: true,
  async load() {
    const data = await api.ownerQuestions();
    if (!Array.isArray(data?.items)) throw new Error("Неполный ответ вопросов");
    return { items: data.items };
  },
});

/** A confirmed answer vanishes even if the following GET fails or an older GET is still in flight. */
export function ownerAnswered(room, id, qid) {
  const r = resource("ownerQuestions");
  const key = JSON.stringify([room, id, qid]);
  const items = new Map(r.state.items);
  if (!items.delete(key)) return;
  r.applied = ++generation;
  r.state = { ...r.state, items, order: [...items.keys()] };
  const diff = emptyDiff(false);
  diff.removed.add(key);
  publish(r, diff, false);
}

/** Колонки доски из ресурса `tasks`: done — только закрытые за сутки (или архив). */
export function groupTasks(items, { archive = false } = {}) {
  const groups = Object.fromEntries(GROUPS.map(([id]) => [id, []]));
  for (const item of items) {
    const column = boardColumn(item.board_stage);
    const group = Object.hasOwn(groups, column) ? column : boardColumn(statusOf(item).group);
    if (group !== "done" || item.closed_24h || (archive && item.state === "done")) groups[group].push(item);
  }
  return groups;
}

export async function snapshot({ archive = false } = {}) {
  const state = await store.current("tasks");
  if (state.error && !state.items.size) throw state.error;
  return { groups: groupTasks(state.items.values(), { archive }),
    doneDay: state.meta?.doneDay, doneProjects: state.meta?.doneProjects };
}

/* --- Короткий кэш чтений вне хранилища (сводка, SLA, карточка задачи). --- */
const FRESH_MS = 5000;
const reads = new Map();

function read(key, load, topics, fresh = FRESH_MS) {
  const current = reads.get(key);
  if (current && !current.stale && Date.now() < current.until) return current.promise;
  // Ответ в пути уже устарел: второй такой же запрос не начинается, все ждут одно чтение после него.
  if (current?.stale) {
    current.next ??= current.promise.catch(() => {}).then(() => {
      if (reads.get(key) === current) reads.delete(key);
      return read(key, load, topics, fresh);
    });
    return current.next;
  }
  const entry = { until: Infinity, topics };
  entry.promise = load().then((data) => {
    entry.until = Date.now() + fresh;
    return data;
  }, (error) => {
    if (reads.get(key) === entry) reads.delete(key);
    throw error;
  });
  reads.set(key, entry);
  return entry.promise;
}

/** Сводки стола перечитываются по каждому событию потока: чтение в пути не бросается, а помечается
 * устаревшим. Карточка задачи (ключ с "[") по-прежнему читается сразу: её ждёт человек. */
function drop(key) {
  const entry = reads.get(key);
  if (entry?.until === Infinity && !key.startsWith("[")) entry.stale = true;
  else reads.delete(key);
}
export const invalidate = () => { for (const key of [...reads.keys()]) drop(key); };
export const invalidateTask = (room, id) => reads.delete(JSON.stringify([room, id]));
// Темы у чтения: их сигнал делает ответ устаревшим.
const PEOPLE = ["tasks", "presence"];
export const activeQueue = () => read("active", () => api.queue("active"), ["tasks"]);
export const overviewData = () => read("overview", api.overview, PEOPLE);
/** Свой ключ: полный экран не должен получить сокращённый ответ стола. */
export const deskOverviewData = () => read("desk-overview", api.deskOverview, PEOPLE);
export const hubData = () => read("hub", api.hubStatus, ["hub"]);
export const daySla = () => read("sla", () => api.sla(1), ["tasks", "inbox"]);
/** Лента стола читает своим запросом из kit.js: здесь только общий кэш и запрет на второе чтение. */
export const activityFeed = (load) => read("activity", load, ["tasks"]);
export const ganttData = (period,offset=0) => read("desktop-gantt:" + period + ":" + offset, () => api.desktopGantt(period,offset), ["tasks"], 20000);

/** Открытая карточка и вопросы на сводке могут запрашивать одну задачу одновременно. */
export const taskData = (room, id) => read(JSON.stringify([room, id]), () => api.task(room, id), ["tasks"]);
