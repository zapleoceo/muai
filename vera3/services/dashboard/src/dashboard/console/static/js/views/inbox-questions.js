/** Вопросы до создания карточки. Черновик остаётся в DOM при обновлениях ленты. */
import { api, button, h, label, toast } from "../kit.js";
import { store } from "../store.js";

function questionRow(q) {
  const id = q.event_id;
  const text = h("textarea", {rows:2, maxLength:8000, required:true});
  const error = h("div", {role:"alert", class:"error"});
  const send = button("Ответить в Пульте", async () => {
    if (send.disabled || !text.reportValidity()) return;
    send.disabled = true;
    error.textContent = "";
    try {
      const result = await api("inbox/" + encodeURIComponent(id) + "/clarification", {answer:text.value});
      toast(result.accepted ? "Ответ сохранён. Разбор продолжится." : "На вопрос уже ответили");
      await store.refresh("inbox");
    } catch (err) { error.textContent = err.message; send.disabled = false; }
  }, "primary");
  return h("details", {"data-event":id}, h("summary", {}, "? №" + id + " · " + q.question),
    h("a", {href:"#inbox:" + id}, "Ссылка на вопрос"), " · ",
    h("a", {href:"#event:" + id}, "Открыть сообщение"), label("Ответ диспетчеру", text), send, error);
}

export function showQuestions(root, questions = []) {
  const previous = attr => new Map([...root.querySelectorAll("[data-" + attr + "]")]
    .map(el => [el.dataset[attr], el]));
  const rows = previous("event"), groups = previous("group");
  const byGroup = new Map();
  for (const q of questions) {
    const key = q.signal_group || "event:" + q.event_id;
    if (!byGroup.has(key)) byGroup.set(key, []);
    byGroup.get(key).push(q);
  }
  const row = q => rows.get(q.event_id) || questionRow(q);
  // Leave unchanged nodes in place, including the active textarea and its draft.
  function reconcile(parent, nodes) {
    const present = new Set(nodes);
    for (const el of [...parent.children]) if (!present.has(el)) el.remove();
    nodes.forEach((el, index) => {
      if (parent.children[index] !== el) parent.insertBefore(el, parent.children[index] || null);
    });
  }
  const focused = root.contains(document.activeElement) && document.activeElement;
  const nodes = [];
  for (const [key, items] of byGroup) {
    if (items.length === 1) {
      nodes.push(row(items[0]));
      continue;
    }
    const group = groups.get(key) || h("details", {"data-group":key}, h("summary"));
    const summary = group.firstElementChild;
    summary.textContent = items.length + " сообщений · " + items[0].question + " · Ответы по отдельности";
    const children = items.map(row);
    if (!groups.has(key) && children.some(el => el.open)) group.open = true;
    reconcile(group, [summary, ...children]);
    nodes.push(group);
  }
  reconcile(root, nodes);
  if (focused && root.contains(focused) && document.activeElement !== focused) focused.focus({preventScroll:true});
  root.hidden = !root.childElementCount;
}

export function preparations(root) {
  let sequence = 0;
  return async () => {
    const mine = ++sequence;
    try {
      const {items = []} = await api("studio/pm-preparations");
      if (mine !== sequence) return;
      root.hidden = !items.length;
      root.replaceChildren(...items.map(item => h("p", {class:"muted"},
        "PM готовит ТЗ · " + item.title + (item.status === "retry" ? " · Повторная попытка" : ""),
        item.executor_model ? " · " + item.executor_model :
          item.models?.length ? " · Подойдут " + item.models.join(" или ") : "",
        item.qa_required === true ? " · Нужен ОТК" : item.qa_required === false ? " · Без ОТК" : "",
        item.decision_reason && item.decision_reason !== item.reason && " · " + item.decision_reason,
        item.reason && " · " + item.reason)));
    } catch (err) {
      if (mine !== sequence) return;
      root.hidden = false;
      root.textContent = "Не удалось проверить подготовку ТЗ. " + err.message;
    }
  };
}
