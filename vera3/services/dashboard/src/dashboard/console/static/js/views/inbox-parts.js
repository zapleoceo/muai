import { inboxDecisions } from "./inbox-decisions.js";
/** Разметка экрана «Входящие»: узлы создаются один раз и кладутся в корень. Поведение (сброс, смена источника,
 * показ новых строк) приходит через `act`, который заполняет inbox.js. docs/console-inbox-view.md */
import { h } from "../dom.js";
import { icon } from "../kit.js";
import { projectFilter } from "./project-filter.js";
import { reactions } from "./inbox-item.js";
import { rereadQuestions } from "./inbox-questions.js";
import { inboxRulesEditor } from "./inbox-rules.js";
import { UNDECIDED, button, div } from "./inbox-state.js";

export function buildScreen(root, ctx, s, act) {
  const n = {};
  n.modes = div("modes");
  n.sourceSelect = h("select", {"aria-label":"Источник входящих", onchange:() => act.selectSource(n.sourceSelect.value)});
  n.accountFilter = h("select", {"aria-label":"Аккаунт WhatsApp", hidden:true, onchange:() => act.reset()});
  n.scope = projectFilter(() => act.reset());
  n.oldest = h("select", {"aria-label":"Сортировка по дате", onchange:() => act.reset()},
    h("option", {value:""}, "Сначала новые"), h("option", {value:"1"}, "Сначала старые"));
  n.search = h("input", {type:"search", maxLength:300, placeholder:"Текст или номер", "aria-label":"Поиск по входящим",
    oninput:() => act.reset(280)});
  n.reactionSelect = h("select", {"aria-label":"Реакция диспетчера", onchange:() => { s.reaction = n.reactionSelect.value; act.reset(); },
    },h("option", {value:""}, "Все реакции"), ...Object.entries(reactions).map(([id, label]) => h("option", {value:id}, label)));
  n.mine = button("Ждёт меня", () => { s.mineOnly = !s.mineOnly; act.reset(); }, {class:"plain inbox-mine", hidden:true, "aria-pressed":"false"});
  const toBoard = button("Открыть доску задач", () => ctx.open("tasks"), {class:"plain inbox-board"});
  n.slaValue = h("strong", {}, "—");
  n.slaNote = h("p", {class:"inbox-sla-note", role:"status"}, "SLA решения: считаем…");
  n.sla = h("details", {class:"inbox-sla"},
    h("summary", {title:"Срок разбора за сутки"}, "SLA ", n.slaValue), n.slaNote);
  const rules = inboxRulesEditor();
  n.filters = div("filters"); n.list = div("list"); n.pager = div("pager");
  n.newer = button("", () => act.release(), {class:"primary inbox-newer", hidden:true});
  n.notice = h("div", {class:"error", role:"alert"});
  n.alarms = h("div", {class:"error inbox-alarms", role:"alert"});
  n.resetAll = button(icon("close", 15), () => {
    s.decision = UNDECIDED;
    s.source = s.reaction = n.sourceSelect.value = n.reactionSelect.value = n.search.value = "";
    s.mineOnly = false;
    n.oldest.value = "";
    n.scope.reset();
    n.filters.scrollLeft = 0;
    act.reset();
  }, {class:"plain inbox-reset", "aria-label":"Сбросить", title:"Сбросить фильтры", hidden:true});
  n.options = div("options", div("view-options", n.sourceSelect, n.accountFilter, n.reactionSelect, n.scope.area, n.scope.project, n.oldest), rules);
  n.options.id = "inbox-options";
  n.options.hidden = true;
  n.optionsToggle = button("Фильтры", () => {
    n.options.hidden = !n.options.hidden;
    n.optionsToggle.setAttribute("aria-expanded", String(!n.options.hidden));
  }, {"aria-expanded":"false", "aria-controls":n.options.id, title:"Источник, проект, сортировка и правила"});
  n.proposals = inboxDecisions(ctx);
  const header = div("header", h("h1", {}, "Входящие"), n.sla,
    h("button", {type:"button", class:"primary", title:"Новая задача", onclick:() => ctx.open("new-task")}, icon("plus", 16), h("span", {}, "Новая задача")));
  const columns = div("columns", ...["Номер", "Сообщение", "Статус и исполнитель", "Что дальше", "Дата"]
    .map(label => h("span", {}, label)));
  columns.setAttribute("aria-hidden", "true");
  n.questions = div("questions"); n.preparing = div("preparing"); n.backlog = div("backlog");
  n.questionTotal = h("strong", {class:"iq-count"});
  n.questionInfo = h("span", {class:"iq-context"});
  const review = h("span", {class:"iq-review"}, "Разобрать");
  const questionCount = h("summary", {}, n.questionTotal,
    h("span", {class:"iq-overview"}, "Вопросы к вам", n.questionInfo), review);
  n.pending = h("details", {class:"inbox-pending", hidden:true}, questionCount, rereadQuestions(), n.questions);
  n.pending.ontoggle = () => { review.textContent = n.pending.open ? "Свернуть" : "Разобрать"; };
  n.questions.hidden = n.preparing.hidden = true;
  root.replaceChildren(div("screen", header, n.proposals.root, n.notice, n.alarms, n.pending, n.preparing, n.backlog,
    div("toolbar", div("mode-row", n.modes, n.mine, toBoard)),
    div("search", div("find", icon("search", 17), n.search), n.optionsToggle, n.resetAll),
    n.options, n.filters, columns, div("newer-slot", n.newer), n.list, n.pager));
  n.list.append(h("p", {class:"muted"}, "Загрузка…"));
  return n;
}
