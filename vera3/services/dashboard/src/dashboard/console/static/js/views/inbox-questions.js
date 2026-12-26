/** Вопросы до создания карточки. Черновик остаётся в DOM при обновлениях ленты. */
import { api, button, h, icon, label, toast } from "../kit.js";
import { store } from "../store.js";

export const channels = {gmail:"Почта", telegram:"Telegram", whatsapp:"WhatsApp", zalo:"Zalo", office:"Офис"};
const line = value => h("span", {class:"iq-title"}, value);

function plural(n, forms) {
  const last = n % 10;
  const many = n % 100 >= 11 && n % 100 <= 14;
  return n + " " + forms[!many && last === 1 ? 0 : !many && last >= 2 && last <= 4 ? 1 : 2];
}

function headline(q, group = false) {
  const topic = q.question.startsWith("К какому проекту отнести сообщение?") ?
    "Выбрать проект" : q.question.split(/[?]/, 1)[0] + (q.question.includes("?") ? "?" : "");
  const context = [channels[q.source] || q.source, q.project, !group && "№" + q.event_id]
    .filter(Boolean).join(" · ");
  return h("span", {class:"iq-subject"}, line(q.title || topic),
    h("span", {class:"iq-context"}, [context, q.title && topic].filter(Boolean).join(" · ")));
}

function questionRow(q) {
  const id = q.event_id;
  const text = h("textarea", {rows:2, maxLength:8000, required:true});
  const revisit = h("input", {type:"checkbox"});
  const error = h("div", {role:"alert", class:"error"});
  const send = button("Ответить в Пульте", async () => {
    if (send.disabled || !text.reportValidity()) return;
    send.disabled = revisit.disabled = text.readOnly = true;
    error.textContent = "";
    try {
      const payload = {answer:text.value};
      if (q.can_revisit && revisit.checked) payload.revisit = true;
      const result = await api("inbox/" + encodeURIComponent(id) + "/clarification", payload);
      if (result.accepted && result.revisit_requested) {
        toast((result.told || "Ответ сохранён.") + (result.revisiting ? " Повторный разбор похожих вопросов · " + result.revisiting :
          " Похожих открытых вопросов нет."));
      } else if (result.told) toast(result.told);
      else if (payload.revisit && result.accepted) toast("Ответ сохранён без пересмотра других вопросов.");
      else toast(result.accepted ? "Ответ сохранён. Разбор продолжится." : "На вопрос уже ответили");
      await store.refresh("inbox");
    } catch (err) { error.textContent = err.message; send.disabled = revisit.disabled = text.readOnly = false; }
  }, "primary");
  const node = h("details", {"data-event":id},
    h("summary", {}, headline(q), h("span", {class:"iq-action"}, q.revisiting ? "На проверке" : "Ответить")),
    h("div", {class:"iq-body"},
      h("p", {}, q.question),
      h("div", {class:"iq-links"}, h("a", {href:"#event:" + id}, "Открыть сообщение", icon("external", 13)),
        h("a", {href:"#inbox:" + id}, "Ссылка на вопрос")),
      label("Ответ диспетчеру", text),
      q.can_revisit && h("label", {class:"iq-revisit"}, revisit, h("span", {},
        "Пересмотреть похожие вопросы", h("small", {}, "Диспетчер проверит их заново с учётом ответа."))),
      send, error));
  node.addEventListener("toggle", () => {
    if (node.open && node.contains(document.activeElement)) {
      node.querySelector(".iq-body").scrollIntoView({block:"center"});
    }
  });
  node.question = q;
  return node;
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
  const row = q => {
    const old = rows.get(String(q.event_id));
    if (!old) return questionRow(q);
    if (["title","question","project","source","can_revisit","revisiting"].every(k => q[k] === old.question[k])) return old;
    const next = questionRow(q);
    next.open = old.open;
    next.querySelector("textarea").value = old.querySelector("textarea").value;
    return next;
  };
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
  let clustered = 0;
  for (const [key, items] of byGroup) {
    if (items.length === 1) {
      nodes.push(row(items[0]));
      continue;
    }
    const group = groups.get(key) || h("details", {"data-group":key}, h("summary"));
    const summary = group.firstElementChild;
    clustered++;
    summary.replaceChildren(h("span", {class:"iq-count"}, String(items.length)),
      headline(items[0], true), h("span", {class:"iq-action"}, "Показать"));
    const children = items.map(row);
    if (!groups.has(key) && children.some(el => el.open)) group.open = true;
    reconcile(group, [summary, ...children]);
    nodes.push(group);
  }
  reconcile(root, nodes);
  if (focused && root.contains(focused) && document.activeElement !== focused) focused.focus({preventScroll:true});
  root.hidden = !root.childElementCount;
  const singles = byGroup.size - clustered;
  if (!clustered) return plural(singles, ["отдельный вопрос", "отдельных вопроса", "отдельных вопросов"]);
  return [plural(clustered, ["группа","группы","групп"]),
    singles && plural(singles, ["отдельный","отдельных","отдельных"])].filter(Boolean).join(" · ");
}

export function proposalLink() {
  const count = h("strong");
  const link = h("a", {href:"#prompt-proposals", class:"iq-proposals", title:"Предложения правил"},
    icon("vera", 16), h("span", {}, "Предложения правил"), count);
  let sequence = 0;
  async function refresh() {
    const mine = ++sequence;
    try {
      const data = await store.promptProposals?.();
      if (mine === sequence) count.textContent = String(data?.items.filter(p => p.status === "pending").length || "");
    } catch {
      if (mine === sequence) count.textContent = "";
    }
  }
  void refresh();
  return {link, refresh};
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
        (item.status === "failed" ? "ТЗ не готово, Дуэт и DOT уже знают · " : "PM готовит ТЗ · ") + item.title + (item.status === "retry" ? " · Повторная попытка" : ""),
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

export function rereadQuestions() {
  const note=h("small",{role:"status"},"Диспетчер учтёт сохранённые ответы во всех открытых вопросах.");
  const run=button("Перечитать и распределить",async()=>{
    if(run.disabled) return;
    run.disabled=true;
    note.textContent="Ищу похожие обращения…";
    try {
      const {queued,pending,skipped}=await api("inbox/clarifications/revisit",{});
      const result=queued ? "На повторный разбор отправлено "+queued : "Новых совпадений нет";
      note.textContent=[result,pending && "уже в очереди "+pending,skipped && "без изменений "+skipped]
        .filter(Boolean).join(" · ");
      toast(note.textContent);
      await store.refresh("inbox");
    } catch(err) { note.textContent=err.message; }
    finally { run.disabled=false; }
  },"plain","refresh");
  return h("div",{class:"iq-reread"},run,note);
}
