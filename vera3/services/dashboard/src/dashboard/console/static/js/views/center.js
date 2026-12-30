/** Условия запуска и журнал отдельного профиля. */
import { api, box, button, dialogSheet, form, h, input, label, stamp, sub, toast } from "../kit.js";

export function policySheet(ctx, {title, submit, save, apply, success}, ...fields) {
  const owner = ctx.windows.get(ctx.focus()), section = owner?.section, route = location.hash;
  const inspector = owner?.panel.querySelector(".body");
  const current = () => ctx.windows.get(ctx.focus()) === owner && owner?.section === section
    && location.hash === route && owner?.panel.querySelector(".body") === inspector;
  const editor = dialogSheet(title, form(submit, async close => {
    const policy = await save();
    if (!close() || !current()) return;
    apply?.(policy);
    const reload = ctx.reload(), version = owner?.version;
    await reload;
    if (current() && owner?.version === version) toast(success);
  }, ...fields));
  const dialog = editor.closest("dialog"), closeOnRoute = () => dialog.close();
  window.addEventListener("hashchange", closeOnRoute, {once:true});
  dialog.addEventListener("close", () => window.removeEventListener("hashchange", closeOnRoute), {once:true});
  return dialog;
}

export function budget(ctx, a, apply) {
  const p = a.policy;
  const limit = input("Без лимита", {type:"number", min:1, max:100, value:p.limit ?? "", autofocus:true});
  const dialog = policySheet(ctx, {
    title:"Бюджет · " + a.name, submit:"Сохранить бюджет", apply, success:"Бюджет сохранён",
    save() {
      const {id, at, ...policy} = p;
      return api("studio/policy/" + a.agent_def_id, {...policy, limit:limit.value ? Number(limit.value) : null});
    }
  }, h("h3", {}, "Запросы к Брокеру"),
  box("tile stack", sub(a.model), h("h2", {}, String(a.used) + (p.limit ? " из " + p.limit : " за сегодня")),
    p.limit && h("progress", {value:a.used, max:p.limit})),
  label("Дневной бюджет запросов", limit, "Оставьте поле пустым для работы без лимита. Новый день начинается в полночь по UTC+7."),
  sub("Учитывается каждый вызов модели, включая повторный запрос после выполнения инструмента."),
  button("Расходы проекта", () => { dialog.close(); ctx.open("usage"); }, "text", "broker"));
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
