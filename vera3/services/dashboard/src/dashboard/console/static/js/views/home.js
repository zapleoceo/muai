/** Очередь и ответы владельца на рабочем столе. */
import { api } from "../api.js";
import { areaSwitch, inArea, loadArea, saveArea } from "../area.js";
import { columns } from "../charts.js";
import { h } from "../dom.js";
import { icon, svg } from "../kit.js";
import { inboxFeedWidget } from "./inbox-feed.js";
import { invalidate, overviewData, pendingCancelData, snapshot, stuckData, taskData } from "../store.js";
import { agentName, actorName, plural } from "../ui.js";
import { liveView, reasonForm } from "../view.js";

// answered уже ждёт исполнителя: на главной — только то, что ждёт владельца
const ANSWERABLE = ["open"];


function hourLabel(iso) {
  const at = new Date(`${iso}Z`);
  return `${String(at.getHours()).padStart(2, "0")}:00`;
}

async function questions(items) {
  const cards = await Promise.all(items.filter((i) => i.asks_owner).map((i) => taskData(i.room, i.task_id)));
  return cards.flatMap((card) => card.questions.filter((q) => ANSWERABLE.includes(q.status)).map((q) => ({ card, q })));
}

function headline(asks, groups) {
  const n = asks.length;
  const title = !n && groups.me.length ? `Ждут решения — ${groups.me.length}` : n ? `Тебя ${plural(n, "ждёт", "ждут", "ждут")} ${n} ${plural(n, "вопрос", "вопроса", "вопросов")}` : "Ничего не ждёт тебя";
  return h("header", { class: "lead" }, h("h2", {}, icon("help", 18), title));
}

function ask({ card, q }, reload) {
  const form = reasonForm("Ответить", "Ответ", async (text) => {
    await api.answer(card.item.room, card.item.task_id, q.qid, text);
    invalidate();
    await reload();
  }, { caption: `${agentName(q.asked_by)} · ${card.item.title}`, hint: "Твой ответ" });
  return h("li", { class: "ask", "data-key": JSON.stringify([card.item.room, card.item.task_id, q.qid]) }, h("p", { class: "question" }, q.question), form);
}

/** «Неприменённые отмены: N» — решения об отмене, записанные в Room, но не исполненные; «Применить» отменяет их от имени владельца. */
function pendingCancel(pending, reload) {
  if (!pending) return null;
  const shown = Object.fromEntries(pending.items.map(i => [i.task_id, i.updated_at]));
  const apply = async (event) => {
    if (!confirm(`Отменить задач: ${pending.items.length}? История сохранится.`)) return;
    const button = event.currentTarget;
    button.disabled = true;
    try {
      await api.applyCancellations(pending.scope_id, shown);
    } catch (error) {
      alert(error.message);
      button.disabled = false;
    } finally {
      invalidate();
      await reload();
    }
  };
  return h("details", { class: "pending-cancel", "data-key": "pending-cancel", "data-pending": String(pending.count) },
    h("summary", {}, `Неприменённые отмены: ${pending.count}`),
    !pending.scope_id ? h("p", { class: "faint" }, "Сверка решений об отмене не загружена: полнота неизвестна.")
      : !pending.count ? h("p", { class: "faint" }, "Все решения об отмене применены.")
        : h("div", {}, h("ul", { class: "bare pending-list" }, ...pending.items.map((i) => h("li", { "data-key": JSON.stringify([i.room, i.task_id]) },
          h("strong", {}, i.title), " ", h("small", { class: "faint" }, `${i.project || "Без проекта"} · в комнате: ${i.status} · ${i.source} · ${i.task_id}`)))),
        h("button", { type: "button", class: "danger", "data-act": "apply-cancellations", onclick: apply }, "Применить")));
}

const NOT_STUCK = ["owner", "card", "paused", "blocked", "handoff", "progress"];

/** Всё, что не вошло в «Застряли», названо своим именем: «ждут срока 2 · ждут другую карточку 1». */
function waitingNote({ groups }) {
  const named = groups.filter((g) => NOT_STUCK.includes(g.key) && g.count);
  return named.length ? named.map((g) => `${g.label} ${g.count}`).join(" · ") : null;
}

function board(groups, closed, open, area, stuck) {
  const lanes = [
    ["new", "Новые"], ["work", "В работе"], ["me", "Ждут меня"],
    ["waiting", "Ждут срока"], ["stuck", "Застряли"], ["done", "За 24 ч"],
  ];
  const count = group => group === "done" ? closed : group === "stuck" ? stuck?.areas[area].count : groups[group].length;
  const peak = Math.max(1, ...lanes.map(([group]) => count(group) || 0));
  function lane([group, title]) {
    const cards = groups[group];
    const unknown = group === "stuck" && !stuck;
    const total = count(group);
    const waiting = group === "stuck" && stuck ? waitingNote(stuck.areas[area]) : null;
    const caption = group === "done" ? "закрыто за 24 ч" : title.toLowerCase();
    const go = () => { saveArea(loadArea()); open("tasks", { group }); };
    return h("section", { class: "lane", "data-key": group, "data-lane": group },
      h("button", { class: "lane-head", type: "button", onclick: go, "data-figure": caption },
        h("span", {}, title), h("b", {}, unknown ? "—" : String(total))),
      !unknown && svg("svg", { class:"desk-volume", "aria-hidden":"true", height:4 },
        svg("rect", { width:(100 * total / peak) + "%", height:4, rx:2 })),
      waiting && h("small", { class: "lane-note", title: "Другие задачи по состояниям" }, waiting),
      ...cards.slice(0, 2).map(item => {
        const owner = item.holder ? actorName(item.holder) : item.responsible;
        return h("button", { class: "ticket", type: "button", title: item.title,
          "data-key": JSON.stringify([item.room, item.task_id]), onclick: () =>
            open("task", { room: item.room, taskId: item.task_id }) },
          h("small", {}, [item.project, owner].filter(Boolean).join(" · ") || "Без исполнителя"),
          h("span", {}, item.title || item.task_id));
      }),
      total > 2 && h("button", { class: "lane-more", type: "button", onclick: go }, "Ещё " + (total - 2)),
      unknown && h("span", { class: "lane-empty" }, "Нет данных"));
  }
  return h("section", { class: "desk-kanban" },
    h("div", { class: "desk-toolbar" },
      h("button", { class: "all-tasks", onclick: () => open("tasks") }, "Все задачи ↗"),
      areaSwitch(area, saveArea)),
    h("div", { class: "lane-grid", "aria-label": "Доска задач" }, ...lanes.map(lane)));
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

function only(groups, area) {
  return Object.fromEntries(Object.entries(groups).map(([key, items]) => [key, items.filter((i) => inArea(i, area))]));
}

export function homeView(root, ctx) {
  return liveView(root, async () => {
    const [data, overview, stuck, pending] = await Promise.all([
      snapshot(), overviewData().catch(() => null), stuckData().catch(() => null),
      pendingCancelData().catch(() => null)]);
    const area = loadArea();
    const groups = only(data.groups, area);
    // «Застряли» считает сервер по честному правилу (1 ч, без ждущих), числа и список — по области.
    // Без ответа сервера прежнее правило не подставляем: колонка пишет «Нет данных».
    groups.stuck = stuck ? stuck.areas[area].items : [];
    return { ...data, overview, area, groups, stuck, pending, asks: await questions(groups.me) };
  }, ({ groups, overview, asks, area, doneDay, stuck, pending }, reload) => {
    const closed = doneDay?.[area] ?? groups.done.length;
    return [h("div", { class: "home" },
      board(groups, closed, ctx.open, area, stuck),
      pendingCancel(pending, reload),
      inboxFeedWidget(),
      h("section", { class: "desk-actions" },
        headline(asks, groups),
        asks.length ? h("ul", { class: "bare asks" }, ...asks.map((a) => ask(a, reload))) : null,
        h("details", { "data-key": "history", open: !asks.length },
          h("summary", {}, "Задачи за 24 часа"),
          area === "all" ? null : h("p", { class: "faint", "data-area-note": "" }, "График по всем задачам."),
          overview ? flow(overview) : h("p", {}, "Нет данных о потоке задач"))))];
  });
}
