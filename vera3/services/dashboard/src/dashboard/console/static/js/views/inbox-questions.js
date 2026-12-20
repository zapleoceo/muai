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
    h("a", {href:"#event:" + id}, "Открыть сообщение"), label("Ответ диспетчеру", text), send, error);
}

export function showQuestions(root, questions = []) {
  const existing = new Map([...root.children].map(el => [el.dataset.event, el]));
  const active = new Set(questions.map(q => q.event_id));
  for (const [id, el] of existing) if (!active.has(id)) el.remove();
  for (const q of questions) if (!existing.has(q.event_id)) root.append(questionRow(q));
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
        item.reason && " · " + item.reason)));
    } catch (err) {
      if (mine !== sequence) return;
      root.hidden = false;
      root.textContent = "Не удалось проверить подготовку ТЗ. " + err.message;
    }
  };
}
