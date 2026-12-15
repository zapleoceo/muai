/** Сводка (окно по умолчанию): вывод заголовком, вопросы к владельцу, четыре цифры и один график.
 * Каждый элемент отвечает на «что мне сделать» или «что идёт не так»; остальное — в разделах. */
import { api } from "../api.js";
import { areaSwitch, inArea, loadArea, saveArea } from "../area.js";
import { columns } from "../charts.js";
import { h } from "../dom.js";
import { daySla, invalidate, overviewData, snapshot, taskData } from "../store.js";
import { agentName, executorLabels, plural, statusPill } from "../ui.js";
import { liveView, reasonForm } from "../view.js";

// answered уже ждёт исполнителя: на главной — только то, что ждёт владельца
const ANSWERABLE = ["open"];
const WRONG_LIMIT = 3;

function hourLabel(iso) {
  const at = new Date(`${iso}Z`);
  return `${String(at.getHours()).padStart(2, "0")}:00`;
}

async function questions(items) {
  const cards = await Promise.all(items.filter((i) => i.asks_owner).map((i) => taskData(i.room, i.task_id)));
  return cards.flatMap((card) => card.questions.filter((q) => ANSWERABLE.includes(q.status)).map((q) => ({ card, q })));
}

function headline(asks, groups, sla) {
  const n = asks.length;
  const title = !n && groups.me.length ? `Ждут решения — ${groups.me.length}` : n ? `Тебя ${plural(n, "ждёт", "ждут", "ждут")} ${n} ${plural(n, "вопрос", "вопроса", "вопросов")}` : "Ничего не ждёт тебя";
  // застрявшие уже видны крупной цифрой ниже: здесь только то, чего на экране больше нет
  const slow = sla.share_pct !== null && sla.share_pct < sla.target_pct;
  const line = slow
    ? `По всем задачам за ${sla.target_s} секунд в работу взяли ${sla.share_pct}% при цели ${sla.target_pct}%.`
    : groups.stuck.length ? "Посмотри застрявшие задачи." : groups.me.length ? "Открой задачи в колонке «Ждёт тебя»." : "Нет застрявших задач.";
  return h("header", { class: "lead" }, h("h1", {}, title), h("p", {}, line));
}

function ask({ card, q }, reload) {
  const form = reasonForm("Ответить", "Ответ", async (text) => {
    await api.answer(card.item.room, card.item.task_id, q.qid, text);
    invalidate();
    await reload();
  }, { caption: `${agentName(q.asked_by)} · ${card.item.title}`, hint: "Твой ответ" });
  return h("li", { class: "ask", "data-key": JSON.stringify([card.item.room, card.item.task_id, q.qid]) }, h("p", { class: "question" }, q.question), form);
}

function figure(value, caption, tone, onclick) {
  return h("button", { type: "button", class: "bigfig", onclick, "data-figure": caption },
    h("b", { class: tone ? `tone-${tone}` : "" }, String(value)), h("span", {}, caption));
}

const total = (flow, key) => flow.reduce((sum, f) => sum + f[key], 0);

/** Заголовок графика — вывод, а не повтор цифры над ним. */
function flowFinding(flow) {
  const gap = total(flow, "created") - total(flow, "done");
  if (!total(flow, "created") && !total(flow, "done")) return "За 24 ч нет новых задач и закрытий";
  if (gap > 0) return `Задач ставят больше, чем закрывают: за 24 ч на ${gap} больше`;
  if (gap < 0) return `За 24 ч закрытий больше, чем новых задач, на ${-gap}`;
  return "Сколько поставили, столько и закрыли";
}

function flow(overview) {
  return h("section", { class: "wide" },
    h("h2", {}, flowFinding(overview.flow)),
    columns({
      caption: "Задачи по часам за 24 ч",
      labels: overview.flow.map((f) => new Date(`${f.hour}Z`).toLocaleString("ru-RU", {
        day: "numeric", month: "short", hour: "2-digit", minute: "2-digit",
      })),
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
  const rows = groups.stuck.slice(0, WRONG_LIMIT).map((item) => h("li", { "data-key": JSON.stringify([item.room, item.task_id]) },
    h("button", { type: "button", class: "row-link", onclick: () => open("task", { room: item.room, taskId: item.task_id }) },
      h("span", { class: "row-title" }, item.title), statusPill(item))));
  const more = groups.stuck.length - WRONG_LIMIT;
  return h("section", { "data-key": "stuck" }, h("h2", {}, "Что идёт не так"), h("ul", { class: "bare" }, ...rows),
    more > 0 ? h("button", { type: "button", class: "ghost", onclick: () => open("tasks", { group: "stuck" }) }, `и ещё ${more}`) : null);
}

function people(overview) {
  const executors = executorLabels(overview.executors);
  const busy = executors.filter((e) => e.state === "busy")
    .map((e) => `${e.label} — ${e.tasks.length} ${plural(e.tasks.length, "задача", "задачи", "задач")}`);
  const away = executors.filter((e) => !e.online && e.last_seen_at).map((e) => e.label);
  const parts = [busy.length ? `Задачи в аренде: ${busy.join(", ")}` : "Нет задач с активной арендой"];
  if (away.length) parts.push(`без событий больше 15 минут: ${away.join(", ")}`);
  return h("p", { class: "muted" }, `${parts.join("; ")}.`);
}

function only(groups, area) {
  return Object.fromEntries(Object.entries(groups).map(([key, items]) => [key, items.filter((i) => inArea(i, area))]));
}

export function homeView(root, ctx) {
  return liveView(root, async () => {
    const [data, overview, sla] = await Promise.all([snapshot(), overviewData(), daySla()]);
    const area = loadArea();
    const groups = only(data.groups, area);
    return { ...data, overview, sla, area, groups, asks: await questions(groups.me) };
  }, ({ groups, overview, sla, asks, area, doneDay }, reload) => {
    const go = (group) => () => ctx.open("tasks", { group });
    const s = groups.stuck.length;
    // тот же счёт, что в шапке колонки «Готово за 24 ч» на доске: сервер, вся вкладка done, до обрезки
    const closed = doneDay?.[area] ?? groups.done.length;
    return [h("div", { class: "home" },
      h("div", { class: "toolbar" }, areaSwitch(area, saveArea)),
      headline(asks, groups, sla),
      asks.length ? h("ul", { class: "bare asks" }, ...asks.map((a) => ask(a, reload))) : null,
      h("div", { class: "figures" },
        figure(groups.new.length, "новые", "", go("new")),
        figure(groups.work.length, "в работе", "", go("work")),
        figure(s, plural(s, "застряла", "застряли", "застряли"), s ? "serious" : "", go("stuck")),
        figure(closed, "закрыто за 24 ч", "", go("done"))),
      wrong(groups, ctx.open),
      area === "all" ? null : h("p", { class: "faint", "data-area-note": "" },
        "График и строка об исполнителях ниже — по всем задачам."),
      flow(overview),
      people(overview))];
  });
}
