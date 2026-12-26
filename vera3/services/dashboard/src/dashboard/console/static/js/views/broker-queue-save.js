/** Брокер → Цепочки: проверка цепочки перед отправкой и сохранение одним запросом. */
import { api } from "../kit.js";
import { MAX_DEADLINE_MS, QUEUES_PATH, neededMs, saveBody, stepsProblem } from "./broker-queue-calc.js";

export async function saveQueue(form, event) {
  event.preventDefault();
  const { screen, queue, existing, draft, deadline, saveButton } = form;
  const { state, say } = screen;
  if (state.busy) return;
  const target = existing ? queue.name : form.nameInput.value.trim();
  if (!target) return say("Укажите имя цепочки", true);
  if (!existing && state.queues.some(chain => chain.name === target)) return say("Цепочка с таким именем уже есть.", true);
  const { steps } = draft;
  const video = draft === form.videoDraft;
  let deadlineMs = Math.round(Number(draft.deadlineBefore ?? deadline.value) * 1000);
  const needed = neededMs(steps);
  const problem = stepsProblem({ steps, video, needed, deadlineMs });
  if (problem) return say(problem, true);
  let savedText = "Цепочка сохранена и включена", raised = "";
  if (!form.agent && needed > deadlineMs) {
    if (needed > MAX_DEADLINE_MS)
      return say("Уменьшите таймауты в параметрах. Общий предел — 3600 с.", true);
    draft.deadlineBefore ??= deadline.value;
    deadlineMs = Math.ceil(needed / 1000) * 1000;
    deadline.value = deadlineMs / 1000;
    raised = `Дедлайн увеличен до ${deadline.value} с по сумме таймаутов`;
    savedText += `. ${raised}.`;
  }
  const body = saveBody({
    queue, agent: form.agent, video, steps, capability: form.cap.value, deadlineMs,
    output: form.output.value, dataPolicy: form.personal.value, concurrency: form.conc.value,
    budget: form.budget.value, budgetNumber: form.budget.valueAsNumber, kind: form.kindSelect?.value,
  });
  const fingerprint = JSON.stringify([target, body]);
  if (form.lastSave?.fingerprint !== fingerprint) form.lastSave = { fingerprint, op: crypto.randomUUID().replaceAll("-", "") };
  saveButton.disabled = true;
  try {
    await screen.run("Проверяем и сохраняем цепочку…", async () => {
      let saved;
      try {
        saved = await api(`${QUEUES_PATH}/${encodeURIComponent(target)}/save`, { ...body, op: form.lastSave.op });
      } catch (err) {
        // поле уже поднято: без пояснения новое значение выглядело бы сохранённым
        if (!raised) throw err;
        const reason = String(err?.message ?? err).replace(/[.\s]+$/, "");
        throw Object.assign(new Error(`${reason}. ${raised}, но цепочка не сохранена.`, { cause: err }),
          { status: err?.status });
      }
      screen.apply(saved, savedText, saveButton);
      screen.ctx?.onQueueSaved?.(saved);
    }, saveButton);
  } finally {
    saveButton.disabled = false;
  }
}
