/** Чтение «Входящих»: что делать с очередным состоянием ресурса `inbox` (ошибка, устаревшие данные, тревоги,
 * вопросы к владельцу), прокрутка не сдвигается, переход к вопросу по ссылке. docs/console-inbox-view.md */
import { h } from "../dom.js";
import { toast } from "../kit.js";
import { staleText } from "../stale.js";
import { store } from "../store.js";
import { patchChildren } from "../patch.js";
import { showQuestions } from "./inbox-questions.js";
import { button } from "./inbox-state.js";

export function reading(s, n, filter, paint) {
  function focusQuestion() {
    if (!s.target) return;
    const entry = [...n.questions.querySelectorAll("[data-event]")].find(node => node.dataset.event === s.target);
    if (!entry) return;
    s.target = null;
    n.pending.open = true;
    const group = entry.parentElement.closest("details[data-group]");
    if (group) group.open = true;
    entry.open = true;
    entry.querySelector("textarea").focus();
  }

  async function aim(params) {
    s.target = params?.question;
    if (!s.target) return;
    if (n.scope.active()) { n.scope.reset(); s.cursors.length = 1; await filter.load(); }
    else await store.refresh("inbox");
    focusQuestion();
    if (s.target === params.question) {
      toast("Вопрос уже закрыт или недоступен");
      s.target = null;
    }
  }

  function show(state) {
    const content = paint.scroller();
    if (content && !s.listening) {
      s.listening = true;
      content.addEventListener("scroll", () => { if (s.fresh.size && !paint.scrolled()) paint.release(); }, {passive:true});
    }
    if (!state.ready) {
      if (state.error) {
        n.list.replaceChildren();
        n.notice.replaceChildren(state.error.message, button("Повторить", () => store.refresh("inbox")));
      }
      return;
    }
    if (state.error) n.notice.replaceChildren(staleText(state.at) + " " + state.error.message, button("Повторить", () => store.refresh("inbox")));
    else if (n.notice.firstChild) n.notice.replaceChildren();
    s.data = {...state.meta, items: state.order.map(id => state.items.get(id))};
    const {data} = s;
    patchChildren(n.alarms, (data.alarms || []).map(alarm => h("p", {"data-key":alarm.event_id},
      (alarm.may_have_come ? "Тревога безопасности, возможно, не дошла в Telegram: " : "Тревога безопасности не дошла в Telegram: ") + alarm.title + ". ", h("a", {href:"#event:" + alarm.event_id}, "Открыть"))));
    n.questionInfo.textContent = showQuestions(n.questions, data.clarifications);
    const count = data.clarifications?.length || 0;
    if (!count) n.pending.open = false;
    n.pending.hidden = !count;
    n.questionTotal.textContent = String(count);
    focusQuestion();
    const before = content?.scrollTop;
    paint.draw();
    // Правка строки не должна сдвигать окно, если строка поменяла высоту.
    if (content && before !== undefined && content.scrollTop !== before) content.scrollTop = before;
  }

  return {show, aim};
}
