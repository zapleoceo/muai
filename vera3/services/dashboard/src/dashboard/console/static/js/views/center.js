/** Условия запуска и журнал отдельного профиля. */
import { api, box, button, form, h, input, label, stamp, sub, toast } from "../kit.js";

export function budget(ctx, a) {
  const p = a.policy;
  const limit = input("Без лимита", {type:"number", min:1, max:100, value:p.limit ?? ""});
  return form("Сохранить бюджет", async close => {
    const {id, at, ...policy} = p;
    await api("studio/policy/" + a.agent_def_id, {...policy, limit:limit.value ? Number(limit.value) : null});
    if (close()) { await ctx.reload(); toast("Бюджет сохранён"); }
  }, h("h3", {}, "Запросы к Брокеру"),
  box("tile stack", sub(a.model), h("h2", {}, String(a.used) + (p.limit ? " из " + p.limit : " за сегодня")),
    p.limit && h("progress", {value:a.used, max:p.limit})),
  label("Дневной бюджет запросов", limit, "Оставьте поле пустым для работы без лимита. Новый день начинается в полночь по UTC+7."),
  sub("Учитывается каждый вызов модели, включая повторный запрос после выполнения инструмента."),
  button("Расходы проекта", () => ctx.open("usage"), "text", "broker"));
}

export async function control(ctx, a) {
  const data = await api("department");
  const events = data.events.filter(e => e.agent === a.agent_def_id);
  return box("stack", h("h3", {}, "Последние решения"),
    ...events.slice(0, 8).map(e => box("tile stack", sub(stamp(e.at) + " · " + e.kind),
      h("b", {}, e.trace.at(-1)?.message || e.state), e.answer && box("note", e.answer))),
    !events.length && sub("В текущем журнале нет решений этого агента."),
    button("Все события", () => { ctx.dispatchFilter = ""; ctx.dispatchSource = ""; ctx.open("dispatch"); }, "plain","jobs"));
}
