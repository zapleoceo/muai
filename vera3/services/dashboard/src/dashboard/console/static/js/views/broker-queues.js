/** Брокер → Цепочки. Состояние экрана — `state`; модули получают его через объект `screen`. */
import { api, box, button, h, icon, number, tool, usd } from "../kit.js";
import { chainName, chainTitle } from "./broker-labels.js";
import { KIND, QUEUES_PATH, activeSettings, archived, editable, named, percent, stepText } from "./broker-queue-calc.js";
import { stepsForm } from "./broker-queue-form.js";
import { renderList } from "./broker-queue-list.js";

const enc = encodeURIComponent;

export function brokerQueues(root, ctx) {
  const fixed = ctx?.fixedQueue;
  const state = { queues: [], current: null, stats: undefined, busy: false, showArchive: false,
    requested: ctx?.params?.name || null };
  const status = h("div", { class: "bq-status", role: "status", "aria-live": "polite" });
  const list = box("bq-list"), detail = box("bq-detail");
  const screen = { ctx, fixed, state, list, detail, say, run, select, apply };
  root.replaceChildren(box("bq-wrap",
    box("bq-bar", icon("links", 19), h("h2", {}, "Цепочки"),
      tool("Обновить цепочки", "refresh", () => load()),
      !fixed && button("Новая цепочка", () => newQueue(), "bq-new", "plus")),
    status, fixed ? detail : box("bq-body", list, detail)));

  function say(text, error = false) {
    status.textContent = text;
    status.classList.toggle("bq-error", error);
  }
  async function run(label, fn, origin) {
    if (state.busy) return;
    state.busy = true;
    say(label);
    try { await fn(); } catch (err) {
      if (!origin || detail.contains(origin)) say(err.message, true);
      if (origin && detail.contains(origin)) status.scrollIntoView({ block: "nearest" }); // кнопка ниже сообщения
    } finally { state.busy = false; }
  }
  async function load(keep = state.current?.name) {
    await run("Загружаем цепочки…", async () => {
      state.queues = await api(QUEUES_PATH);
      if (fixed) {
        state.queues = state.queues.filter(q => q.name === fixed);
        if (!state.queues.length) {
          state.current = null;
          detail.replaceChildren(box("bq-empty", "Цепочка " + chainTitle(fixed) + " недоступна"));
          return;
        }
        return select(fixed);
      }
      say("");
      const { queues } = state;
      const selected = queues.find(q => q.name === (state.requested || keep)) ||
        queues.find(q => q.name === "agent.office" && q.active_version != null) ||
        queues.find(q => !archived(q));
      state.requested = null;
      if (selected) {
        if (archived(selected)) state.showArchive = true;
        void select(selected.name);
      }
      else renderList(screen);
    });
  }
  async function select(name) {
    say("");
    state.current = state.queues.find(q => q.name === name) || null;
    renderList(screen);
    await loadStats(state.current);
  }
  async function loadStats(chain) {
    state.stats = undefined;
    renderDetail();
    if (!chain) return;
    const result = await api(`${QUEUES_PATH}/${enc(chain.name)}/stats`).catch(() => null);
    if (state.current !== chain) return;
    state.stats = result;
    detail.querySelector(".bq-stats")?.replaceWith(statsBlock());
  }
  function apply(updated, text, origin) {
    state.queues = state.queues.some(q => q.name === updated.name)
      ? state.queues.map(q => q.name === updated.name ? updated : q) : [...state.queues, updated];
    if (!detail.contains(origin)) return renderList(screen);
    state.current = updated;
    renderList(screen);
    void loadStats(updated);
    say(text);
  }

  function renderDetail() {
    if (!state.current) return void detail.replaceChildren(box("bq-empty", "Выберите цепочку или создайте новую."));
    const q = state.current;
    const active = activeSettings(q);
    detail.replaceChildren(...[
      box("bq-head", box("bq-heading", h("h3", {}, chainName(q.name)), named(q.name) && h("small", {}, q.name)),
        h("small", {}, [KIND[q.kind] || q.kind, q.active_version == null ? null : `Версия ${q.active_version}`]
          .filter(Boolean).join(" · "))),
      q.kind === "system" ? box("bq-locked", h("small", {},
        "Системная цепочка для обычного чата всех проектов.")) : null,
      editable(q) ? stepsForm(screen, q) : active && box("bq-steps", active.steps.map(step => stepText(step)).join(" → ")),
      statsBlock(),
    ].filter(Boolean));
  }
  function statsBlock() {
    const { stats } = state;
    if (stats === undefined) return box("bq-stats", h("small", {}, "Расход за сутки загружается…"));
    if (stats === null) return box("bq-stats", h("small", {}, "Данные о расходе временно недоступны."));
    const served = typeof stats.last_served_model === "string" ? stats.last_served_model.trim() : "";
    return box("bq-stats",
      h("small", {}, served ? "Последняя подтверждённая модель за сутки — " + served :
        "За сутки нет подтверждённых данных о модели ответа."),
      h("small", {}, `За сутки: ${number(stats.jobs)} заданий, расход ${usd(stats.spend_usd)}`),
      ...stats.answered.map(a => h("small", {}, `Выбранный шаг ${a.step} — ${a.count} (${percent(a.share)})`)));
  }
  function newQueue() {
    say("");
    state.current = null;
    renderList(screen);
    detail.replaceChildren(stepsForm(screen));
  }
  load();
  return {
    refresh: ({ keepInput } = {}) => { if (!keepInput && !state.busy) return load(); },
    aim: ({ name } = {}) => {
      if (fixed) return;
      const chain = state.queues.find(q => q.name === name);
      if (chain) {
        if (archived(chain)) state.showArchive = true;
        return select(name);
      }
      if (name) {
        state.requested = name;
        if (!state.busy) return load();
      }
    },
  };
}
