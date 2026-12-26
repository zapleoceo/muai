/** Действия над строками «Входящих»: открыть задачу, отметить ожидаемое, ответить, поставить в очередь.
 * Запросы и тексты ошибок прежние. docs/console-inbox-view.md */
import { api } from "../api.js";
import { toast } from "../kit.js";
import { store } from "../store.js";

export function rowActions(root, s, ctx) {
  const open = task => ctx.open("task", {room:task.room, taskId:task.task_id});
  async function markExpected(id) {
    await api.inboxExpected(id);
    await store.refresh("inbox");
  }
  async function dismissReply(id, revision) {
    await api.inboxDismissReply(id, revision);
    await store.refresh("inbox");
  }
  async function answer(id, text) {
    const {accepted, told} = await api.inboxAnswer(id, text);
    if (!accepted) throw new Error("Ваш ответ уже записан");
    if (told) toast(told);
    document.activeElement?.blur();
    await store.refresh("inbox");
  }
  async function enqueue(id) {
    if (s.creating.has(id)) return;
    s.creating.add(id);
    try {
      const task = await api.inboxTask(id);
      // Строка получила задачу: перечитать страницу. Не перекрываем другой открытый диалог.
      const reread = store.refresh("inbox");
      if (root.getClientRects().length) open(task);
      await reread;
    } finally { s.creating.delete(id); }
  }
  return {open, answer, enqueue, markExpected, dismissReply};
}
