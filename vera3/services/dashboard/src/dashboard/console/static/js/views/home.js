/** Главный экран: вывод заголовком, вопросы к владельцу, три цифры и один график.
 * Каждый элемент отвечает на «что мне сделать» или «что идёт не так»; остальное — в разделах. */
import { api } from "../api.js";
import { columns } from "../charts.js";
import { h } from "../dom.js";
import { invalidate, snapshot } from "../store.js";
import { agentName, plural, statusPill } from "../ui.js";
import { liveView, reasonForm } from "../view.js";

const ANSWERABLE = ["open", "answered"];
const WRONG_LIMIT = 3;

/** Вариант Б добавляет «что идёт не так» и строку про исполнителей; выбор — `?v=b`. */
const rich = new URLSearchParams(location.search).get("v") === "b";

function hourLabel(iso) {
  const at = new Date(`${iso}Z`);
  return `${String(at.getHours()).padStart(2, "0")}:00`;
}

async function questions(items) {
  const cards = await Promise.all(items.filter((i) => i.asks_owner).map((i) => api.task(i.room, i.task_id)));
  return cards.flatMap((card) => card.questions.filter((q) => ANSWERABLE.includes(q.status)).map((q) => ({ card, q })));
}

function headline(asks, groups, sla) {
  const n = asks.length;
  const title = n ? `Тебя ${plural(n, "ждёт", "ждут", "ждут")} ${n} ${plural(n, "вопрос", "вопроса", "вопросов")}` : "Ничего не ждёт тебя";
  const problems = [];
  const s = groups.stuck.length;
  if (s) problems.push(`${plural(s, "застряла", "застряли", "застряли")} ${s} ${plural(s, "задача", "задачи", "задач")}`);
  if (sla.share_pct !== null && sla.share_pct < sla.target_pct) {
    problems.push(`за 15 секунд взяли ${Math.round(sla.share_pct)}% задач при цели ${sla.target_pct}%`);
  }
  const line = problems.length ? `${problems.join(" · ")}.` : "Всё идёт по плану.";
  return h("header", { class: "lead" }, h("h1", {}, title), h("p", {}, line[0].toUpperCase() + line.slice(1)));
}

function ask({ card, q }, reload) {
  const form = reasonForm("Ответить", "Ответ", async (text) => {
    await api.answer(card.item.room, card.item.task_id, q.qid, text);
    invalidate();
    await reload();
  }, { caption: `${agentName(q.asked_by)} · ${card.item.title}`, hint: "Твой ответ" });
  return h("li", { class: "ask" }, h("p", { class: "question" }, q.question), form);
}

function figure(value, caption, tone, onclick) {
  return h("button", { type: "button", class: "big", onclick, "data-figure": caption },
    h("b", { class: tone ? `tone-${tone}` : "" }, String(value)), h("span", {}, caption));
}

function flow(overview) {
  const made = overview.flow.reduce((sum, f) => sum + f.created, 0);
  const closed = overview.flow.reduce((sum, f) => sum + f.done, 0);
  return h("section", { class: "wide" },
    h("h2", {}, `За сутки поставили ${made}, закрыли ${closed}`),
    columns({
      caption: "Задачи по часам за сутки",
      labels: overview.flow.map((f) => hourLabel(f.hour)),
      tick: (i) => (i % 6 === 0 ? hourLabel(overview.flow[i].hour) : null),
      height: 200,
      series: [
        { label: "поставлено", color: "var(--s1)", values: overview.flow.map((f) => f.created) },
        { label: "закрыто", color: "var(--s3)", values: overview.flow.map((f) => f.done) },
      ],
    }));
}

function wrong(groups, open) {
  if (!groups.stuck.length) return null;
  const rows = groups.stuck.slice(0, WRONG_LIMIT).map((item) => h("li", {},
    h("button", { type: "button", class: "row-link", onclick: () => open("task", { room: item.room, taskId: item.task_id }) },
      h("span", { class: "row-title" }, item.title), statusPill(item))));
  const more = groups.stuck.length - WRONG_LIMIT;
  return h("section", {}, h("h2", {}, "Что идёт не так"), h("ul", { class: "plain" }, ...rows),
    more > 0 ? h("button", { type: "button", class: "ghost", onclick: () => open("tasks", { group: "stuck" }) }, `и ещё ${more}`) : null);
}

function people(overview) {
  const busy = overview.executors.filter((e) => e.state === "busy")
    .map((e) => `${agentName(e.agent)} — ${e.tasks.length} ${plural(e.tasks.length, "задача", "задачи", "задач")}`);
  const away = overview.executors.filter((e) => e.state === "offline").map((e) => agentName(e.agent));
  const parts = [busy.length ? `Работают: ${busy.join(", ")}` : "Сейчас никто не работает"];
  if (away.length) parts.push(`не на связи: ${away.join(", ")}`);
  return h("p", { class: "muted" }, `${parts.join("; ")}.`);
}

export function homeView(root, ctx) {
  return liveView(root, async () => {
    const data = await snapshot();
    return { ...data, asks: await questions(data.groups.me) };
  }, ({ groups, overview, sla, asks }, reload) => {
    const go = (group) => () => ctx.open("tasks", { group });
    const s = groups.stuck.length;
    return [h("div", { class: "home" },
      headline(asks, groups, sla),
      asks.length ? h("ul", { class: "plain asks" }, ...asks.map((a) => ask(a, reload))) : null,
      h("div", { class: "figures3" },
        figure(s, plural(s, "застряла", "застряли", "застряли"), s ? "serious" : "", go("stuck")),
        figure(groups.work.length, "в работе", "", go("work")),
        figure(groups.done.length, "закрыто за сутки", "", go("done"))),
      rich ? wrong(groups, ctx.open) : null,
      flow(overview),
      rich ? people(overview) : null)];
  });
}
