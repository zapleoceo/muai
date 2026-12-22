/** Раздел «Сейчас»: кто над чем работает, кто кого ждёт и что застряло (docs/agents-now.md). */
import { api } from "../api.js";
import { h } from "../dom.js";
import { modal } from "../kit.js";
import { patchChildren } from "../patch.js";
import { overviewData, stuckData } from "../store.js";
import { liveView } from "../view.js";
import { buildNow, lasting, utcMs } from "./agents-now-model.js";

const POLL_MS = 15000;
const READ_MS = 12000;
const SHOWN = 12;
const READ = {
  agents: api.agents, overview: overviewData, board: api.boardQueue, stuck: stuckData,
  activity: () => api.agentActivity(AbortSignal.timeout(READ_MS)),
};
const SOURCE = { agents: "список агентов", overview: "сводка исполнителей", board: "доска задач",
  stuck: "список застрявших", activity: "журнал передач" };
const TITLE = { stuck: "Застряло", wait: "Ждут", work: "Работают", none: "Без исполнителя" };
const STATUS = { sleeping: "приостановлен", quota: "пауза по квоте", disabled: "отключён",
  reconnect: "нужна повторная регистрация" };

const limited = (promise) => {
  let timer;
  const late = new Promise((_, reject) => { timer = setTimeout(() => reject(new Error("Нет ответа за 12 с")), READ_MS); });
  return Promise.race([promise, late]).finally(() => clearTimeout(timer));
};

function clock(ms, now, seconds = false) {
  const at = new Date(ms);
  const time = at.toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit", ...(seconds && { second: "2-digit" }) });
  return at.toDateString() === new Date(now).toDateString() ? time
    : at.toLocaleDateString("ru-RU", { day: "2-digit", month: "2-digit" }) + " " + time;
}

const joined = (...parts) => parts.filter(Boolean).join(" · ");
const ago = (ms, now) => lasting(now - ms) + " назад";

export function agentsNowView(root, { open }) {
  const kept = {};
  const errors = new Map();
  let server = null;
  let reading = false;
  let filter = null;
  let model = null;

  async function load() {
    reading = true;
    await Promise.all(Object.entries(READ).map(async ([name, read]) => {
      try {
        kept[name] = { data: await limited(read()), local: performance.now() };
        errors.delete(name);
      } catch (error) {
        errors.set(name, error);
      }
    }));
    reading = false;
    const fresh = ["board", "agents", "overview"].find((name) => !errors.has(name));
    const at = fresh && utcMs(kept[fresh].data.generated_at);
    if (at) server = { at, local: kept[fresh].local };
    // Ответ нужен liveView как признак нового чтения: сами данные остаются в kept.
    return performance.now();
  }

  // Код ответа есть — сервер на связи, не ответил только источник.
  const offline = () => Object.keys(READ).every((name) => errors.has(name) && errors.get(name).status === undefined);
  const redraw = () => patchChildren(root, draw());
  const retry = () => view.refresh({ keepInput: true });

  function draw() {
    const cut = offline();
    // Без связи длительности стоят на последнем известном времени.
    const now = !server ? Date.now() : cut ? server.at : server.at + performance.now() - server.local;
    const data = Object.fromEntries(Object.keys(READ).map((name) => [name, kept[name]?.data ?? null]));
    model = buildNow(data, { now, failed: cut && server ? [] : [...errors.keys()] });
    const lanes = ["stuck", "wait", "work"].filter((lane) => !filter || filter === lane);
    return [h("div", { class: "page an-screen" },
      h("header", { class: "an-head" }, h("h1", {}, "Сейчас"), freshness(cut)),
      model.dispatcher?.down && h("p", { class: "an-alert", role: "status", "data-key": "dispatcher-down" },
        "Диспетчер не отвечает" + (model.dispatcher.since ? " с " + clock(model.dispatcher.since, now) : "")),
      counters(),
      ...lanes.map(section),
      filter === "none" ? section("none") : null,
      filter ? null : rest())];
  }

  function freshness(cut) {
    const text = !server ? (cut ? "нет связи" : "время данных неизвестно")
      : cut ? "данные на " + clock(server.at, server.at) + ", нет связи" : "обновлено " + clock(server.at, server.at, true);
    return h("span", { class: "an-fresh", "data-state": cut ? "offline" : "online" }, text);
  }

  function counters() {
    const cell = (lane) => h("button", { type: "button", class: "an-count", "data-key": lane, "data-lane": lane,
      "aria-pressed": String(filter === lane), onclick: () => { filter = filter === lane ? null : lane; redraw(); } },
    h("strong", {}, String(model.counts[lane])), " ", TITLE[lane]);
    return h("div", { class: "an-counters", role: "group", "aria-label": "Показать только", "data-key": "counters" },
      ...["work", "wait", "stuck", "none"].map(cell),
      model.dispatcher && h("span", { class: "an-count an-dispatcher" }, "Диспетчер: " + model.dispatcher.text));
  }

  /** Источник не ответил: прежние строки остаются, рядом — что именно устарело. */
  function missing(part) {
    const names = model.missing[part];
    if (!names.length) return null;
    const old = names.map((name) => kept[name]).filter(Boolean);
    const shown = old.length === names.length ? "показаны прежние данные" : "";
    return h("p", { class: "an-missing", "data-key": "missing" },
      h("span", {}, joined("Нет данных: " + names.map((name) => SOURCE[name]).join(", "), shown)),
      h("button", { type: "button", class: "text", onclick: retry }, "Повторить"));
  }

  function section(lane) {
    const rows = model.rows[lane];
    const note = lane === "none" ? null : missing(lane);
    const idle = lane === "work" && !rows.length && !note;
    if (!rows.length && !note && !idle && filter !== lane) return null;
    return h("section", { class: "an-section", "data-key": "lane:" + lane, "data-lane": lane },
      h("h2", {}, TITLE[lane] + " · " + rows.length), note, idle ? nobody() : list(lane, rows),
      !rows.length && !note && !idle && h("p", { class: "muted" }, "Таких карточек нет"));
  }

  function nobody() {
    return h("div", { class: "an-empty", "data-key": "nobody" },
      h("p", {}, "Никто не работает. Свободных на связи: " + model.free.length),
      model.counts.none > 0 && h("button", { type: "button", class: "plain",
        onclick: () => { filter = "none"; redraw(); } }, "Карточки без исполнителя"));
  }

  function list(lane, rows) {
    if (!rows.length) return null;
    const items = rows.map((row) => line(lane, row));
    return h("div", { class: "an-lists", "data-key": "rows" },
      h("ul", { class: "an-rows" }, ...items.slice(0, SHOWN)),
      items.length > SHOWN && h("details", { class: "an-fold", "data-key": "more" },
        h("summary", {}, "Ещё " + (items.length - SHOWN)), h("ul", { class: "an-rows" }, ...items.slice(SHOWN))));
  }

  // Паспорт ищется при нажатии: узел строки живёт дольше данных, с которыми он создан.
  const who = (name, ref) => (ref
    ? h("button", { type: "button", class: "an-who", title: "Паспорт сессии", onclick: () => passport(ref) }, name)
    : h("span", { class: "an-who" }, name || "Нет исполнителя"));

  function card(row, cls) {
    return h("button", { type: "button", class: cls, title: row.title, "data-key": "card:" + row.key,
      onclick: () => open("task", { room: row.room, taskId: row.taskId }) }, "«" + row.title + "»");
  }

  function line(lane, row) {
    const now = model.now;
    // Ключ хранит и исполнителя, и карточку: обработчики остаются на узле при обновлении.
    return h("li", { class: "an-row", "data-key": JSON.stringify([lane, row.ref, row.key]), "data-lane": lane,
      "data-stale": row.reportedAt ? "1" : null },
    h("span", { class: "an-mark", "aria-hidden": "true" }, { stuck: "!", wait: "→", work: "●", none: "○" }[lane]),
    h("div", { class: "an-person" }, who(row.name, row.ref),
      lane === "wait" && h("span", { class: "an-target" }, "ждёт → " + row.target)),
    row.taskId ? card(row, "an-open") : h("span", { class: "an-title" }, row.title),
    h("span", { class: "an-why" }, why(lane, row, now)),
    h("div", { class: "an-extra" }, ...extra(lane, row, now)),
    row.more.length > 0 && h("div", { class: "an-more" }, h("span", { class: "muted" }, "+" + row.more.length),
      ...row.more.map((other) => card(other, "an-other"))));
  }

  function why(lane, row, now) {
    if (lane === "work") {
      const status = row.reportedAt ? "отчёт устарел · " + ago(row.reportedAt, now) : row.reason;
      return joined(status, row.since && "с " + clock(row.since, now) + " · " + lasting(now - row.since),
        row.reportedAt && "по последнему отчёту");
    }
    if (row.until) return joined(row.reason, "до " + clock(row.until, now), "ещё " + lasting(row.until - now));
    if (row.since) return joined(row.reason, lasting(now - row.since));
    return joined(row.reason, row.step && "шаг " + ago(row.step, now));
  }

  function extra(lane, row, now) {
    if (lane === "stuck") {
      const late = row.control && row.control < now ? " просрочен" : "";
      return [h("span", {}, row.control ? "контроль " + clock(row.control, now) + late : "контроль не назначен")];
    }
    if (lane !== "work") return [];
    const used = row.limit && Math.round(row.limit.percent_used);
    return [
      h("span", { class: row.stepLate ? "an-late" : "" }, row.step
        ? "шаг " + ago(row.step, now) + (row.stepLate ? " ⚠" : "") : "шагов ещё не было"),
      row.model && h("span", { class: "an-model" }, row.model),
      row.limit && h("span", { class: "an-limit", title: "Израсходовано в окне " + row.limit.window },
        "лимит " + used + "%", h("progress", { max: 100, value: Math.min(100, Math.max(0, used)), "aria-label": "Израсходовано лимита" })),
    ];
  }

  function fold(key, title, note, body) {
    return h("details", { class: "an-fold", "data-key": key }, h("summary", {}, title), note, body);
  }

  function crowd(key, title, persons) {
    if (!persons.length) return null;
    return fold(key, title + " · " + persons.length, null, h("ul", { class: "an-crowd" },
      ...persons.map((p) => h("li", { "data-key": p.ref }, who(p.name, p.ref),
        h("span", { class: "muted" }, joined(STATUS[p.status], p.model))))));
  }

  function rest() {
    const { rows, free, away, transfers, now } = model;
    const lost = missing("transfers");
    return h("div", { class: "an-rest", "data-key": "rest" },
      rows.none.length > 0 && fold("none", TITLE.none + " · " + rows.none.length, null, list("none", rows.none)),
      crowd("free", "Свободны", free), crowd("away", "Вне сети", away),
      (transfers.length > 0 || lost) && fold("transfers", "Последние передачи за 6 ч · " + transfers.length, lost,
        h("ul", { class: "an-crowd" }, ...transfers.map((t) => h("li", { "data-key": t.key },
          h("span", {}, clock(t.at, now) + " " + t.from + " → " + t.to), card(t, "an-other"))))));
  }

  function passport(ref) {
    const s = model.sessions.get(ref);
    if (!s) return;
    const now = model.now;
    const facts = [
      ["Связь", s.alive ? "На связи" : "Вне сети"], ["Модель", s.model || "Не сообщена"],
      ["Компьютер", s.machine || "Не сообщён"], ["Среда", s.runtime || "Не сообщена"],
      ["Последний отчёт", s.reported_at ? ago(utcMs(s.reported_at), now) : "Отчётов не было"],
      ["Аккаунт", s.account || "Не подтверждён"],
      ...s.windows.map((w) => ["Лимит, " + w.window, w.percent_used == null ? "Нет данных" : Math.round(w.percent_used) + "%"]),
    ];
    modal(s.label, h("dl", { class: "facts" },
      ...facts.flatMap(([name, value]) => [h("dt", {}, name), h("dd", {}, value)])),
    h("button", { type: "button", class: "text", onclick: () => open("agents-live") }, "Открыть карту связей"));
  }

  const view = liveView(root, load, draw);
  const timer = setInterval(() => {
    if (!root.isConnected) clearInterval(timer);
    else if (!reading && !document.hidden && !root.closest("[hidden]")) retry();
  }, POLL_MS);
  return view;
}
