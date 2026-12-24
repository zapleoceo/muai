/** Очередь и ответы владельца на рабочем столе. */
import { api } from "../api.js";
import { waitingTitle } from "../batch-stage.js";
import { areaSwitch, inArea, loadArea, saveArea } from "../area.js";
import { h } from "../dom.js";
import { hoursLabel } from "../format.js";
import { icon, svg } from "../kit.js";
import { inboxFeedWidget } from "./inbox-feed.js";
import { invalidate, pendingCancelData, snapshot, stuckData, taskData } from "../store.js";
import { agentName, actorName, plural } from "../ui.js";
import { liveView, reasonForm } from "../view.js";

// answered уже ждёт исполнителя: на главной — только то, что ждёт владельца
const ANSWERABLE = ["open"];


async function questions(items) {
  const cards = await Promise.all(items.filter((i) => i.asks_owner).map((i) => taskData(i.room, i.task_id)));
  return cards.flatMap((card) => card.questions.filter((q) => ANSWERABLE.includes(q.status)).map((q) => ({ card, q })));
}

function headline(asks) {
  const n = asks.length;
  const title = `Тебя ${plural(n, "ждёт", "ждут", "ждут")} ${n} ${plural(n, "вопрос", "вопроса", "вопросов")}`;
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

/** Вопросы одного автора идут подряд под его именем. Список плоский: на нём держатся черновики. */
function askRows(asks, reload) {
  const authors = [...new Set(asks.map(({ q }) => q.asked_by))];
  return authors.flatMap((author) => [
    h("li", { class: "ask-author", "data-key": `author:${author}` }, h("h3", {}, agentName(author))),
    ...asks.filter(({ q }) => q.asked_by === author).map((a) => ask(a, reload)),
  ]);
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

const NOT_STUCK = ["owner", "card", "paused", "blocked", "handoff", "progress", "reserved"];

/** Всё, что не вошло в «Застряли», названо своим именем: «ждут срока 2 · ждут другую карточку 1». */
function waitingNote({ groups }) {
  const named = groups.filter((g) => NOT_STUCK.includes(g.key) && g.count);
  return named.length ? named.map((g) => `${g.label} ${g.count}`).join(" · ") : null;
}

function board(groups, closed, open, area, stuck) {
  const lanes = [
    ["new", "Новые"], ["work", "В работе"], ["me", "Ждут меня"],
    ["waiting", waitingTitle(groups.waiting)], ["stuck", "Застряли"], ["done", "За 24 ч"],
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
        const owner = item.holder ? actorName(item.holder) : item.responsible && agentName(item.responsible);
        return h("button", { class: "ticket", type: "button", title: item.title,
          "data-key": JSON.stringify([item.room, item.task_id]), onclick: () =>
            open("task", { room: item.room, taskId: item.task_id }) },
          h("small", {}, [item.project, owner, item.remaining_hours != null && "осталось ≈ " + hoursLabel(item.remaining_hours)]
            .filter(Boolean).join(" · ") || "Без исполнителя"),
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

function only(groups, area) {
  return Object.fromEntries(Object.entries(groups).map(([key, items]) => [key, items.filter((i) => inArea(i, area))]));
}

export function homeView(root, ctx) {
  return liveView(root, async () => {
    const [data, stuck, pending] = await Promise.all([
      snapshot(), stuckData().catch(() => null),
      pendingCancelData().catch(() => null)]);
    const area = loadArea();
    const groups = only(data.groups, area);
    // «Застряли» считает сервер по честному правилу (1 ч, без ждущих), числа и список — по области.
    // Без ответа сервера прежнее правило не подставляем: колонка пишет «Нет данных».
    groups.stuck = stuck ? stuck.areas[area].items : [];
    return { ...data, area, groups, stuck, pending, asks: await questions(groups.me) };
  }, ({ groups, asks, area, doneDay, stuck, pending }, reload) => {
    const closed = doneDay?.[area] ?? groups.done.length;
    return [h("div", { class: "home" },
      board(groups, closed, ctx.open, area, stuck),
      inboxFeedWidget(),
      asks.length > 0 && h("section", { class: "desk-actions", "data-key": "questions" },
        headline(asks),
        h("ul", { class: "bare asks" }, ...askRows(asks, reload))),
      pendingCancel(pending, reload))];
  });
}
