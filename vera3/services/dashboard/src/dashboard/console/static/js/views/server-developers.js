/** Студия → Агенты → Разработчик: настройки серверных разработчиков. Черновик живёт до сохранения. */
import { api, box, button, h, label, pending, select, sub, toast } from "../kit.js";
import { developerRules } from "./server-developer-rules.js";

const PATH = "agents/developers";
const EFFORTS = {low:"Низкая", medium:"Средняя", high:"Высокая", xhigh:"Очень высокая", max:"Максимальная"};
const isAstra = model => /(^|[^a-z])astra([^a-z]|$)/i.test(model);
const union = (...lists) => [...new Set(lists.flatMap(list => list || []))].sort();

/** Набор отметок. value() — null, пока владелец ничего не трогал и действуют все варианты. */
function ticks(title, all, chosen, changed, note = () => null) {
  const on = new Set(chosen || all);
  let touched = false;
  const root = h("fieldset", {class:"sd-ticks"}, h("legend", {}, title), ...all.map(name => h("label", {},
    h("input", {type:"checkbox", checked:on.has(name), onchange(event) {
      if (event.target.checked) on.add(name); else on.delete(name);
      touched = true;
      changed();
    }}), h("span", {}, name, note(name)))));
  const list = () => all.filter(name => on.has(name));
  return {root, list, value:() => touched || chosen ? list() : null};
}

function amount(value, [min, max], changed) {
  return h("input", {type:"number", min, max, step:"any", required:true, value, oninput:changed});
}

function editor(item, data, saved) {
  const offered = data.offered?.[item.provider];
  const status = h("small", {role:"status"});
  const main = h("span");
  const hint = h("small", {});
  let model = item.model;
  const models = ticks("Доступные модели", union(offered, item.models, [item.model]), item.models, changed,
    name => offered && !offered.includes(name) && sub(" · Брокер сейчас не отдаёт"));
  const projects = ticks("Берёт карточки из проектов", union(data.projects, item.projects), item.projects, changed);
  const count = amount(item.max_parallel, [1, data.parallel_max], changed);
  count.step = 1;
  const minutes = ([low, high]) => [Math.ceil(low / 60), high / 60];
  const wall = amount(item.wall_timeout_s / 60, minutes(data.wall_range), changed);
  const idle = amount(item.idle_timeout_s / 60, minutes(data.idle_range), changed);
  const effort = select([["", "Как решит модель"], ...data.efforts.map(id => [id, EFFORTS[id] || id])], item.effort || "");
  effort.onchange = () => changed();
  function paint() {
    const allowed = models.list();
    if (!allowed.includes(model)) model = allowed[0] ?? "";
    const field = select(allowed.map(name => [name, name]), model);
    field.setAttribute("aria-label", "Основная модель");
    field.onchange = () => { model = field.value; changed(); };
    main.replaceChildren(field);
    hint.textContent = item.provider === "codex-sub" && !allowed.some(isAstra)
      ? "Сложные карточки Codex берёт только на Astra. Пока она не отмечена, он вернёт их в очередь." : "";
  }
  const send = button("Сохранить", () => {
    if (![count, wall, idle].every(field => field.reportValidity())) return;
    pending(send, async () => {
      status.textContent = "";
      try {
        const reply = await api(PATH, {principal:item.principal, model, models:models.value(),
          projects:projects.value(), max_parallel:Number(count.value), expected_version:item.version,
          wall_timeout_s:Math.round(wall.value * 60), idle_timeout_s:Math.round(idle.value * 60),
          effort:effort.value || null});
        toast("Сохранено. Действует со следующего прогона.", "success");
        saved(reply.item);
      } catch (err) { status.textContent = err.message; }
    }, "Сохранение…");
  }, "primary");
  function changed() {
    paint();
    root.dataset.dirty = "";
    status.textContent = "";
    send.disabled = !models.list().length || !projects.list().length;
  }
  const root = h("section", {class:"stack sd-developer", "data-principal":item.principal},
    h("h3", {}, item.name), sub("Подписка · " + item.account), models.root,
    label("Основная модель", main, "Берётся, если карточка не просит другую."), hint,
    label("Глубина размышления", effort, "Чем глубже, тем дольше прогон и больше расход подписки."),
    label("Сколько карточек сразу", count), projects.root,
    label("Сколько минут может идти прогон", wall), label("Через сколько минут тишины остановить", idle),
    box("toolbar", send), status);
  send.disabled = true;
  paint();
  return root;
}

export function serverDevelopers() {
  const list = box("stack");
  const rules = developerRules();
  const root = h("section", {class:"stack sd-panel", "aria-label":"Серверные разработчики"},
    h("h3", {}, "Серверные разработчики"),
    sub("Модель для карточки выбирается только из отмеченных. Изменения действуют со следующего прогона."),
    list, rules.root);
  let loading = null;
  const dirty = () => !!list.querySelector("[data-dirty]") || rules.dirty();
  function show(data) {
    const draw = item => editor(item, data, next => {
      list.querySelector(`[data-principal="${CSS.escape(next.principal)}"]`)?.replaceWith(draw(next));
    });
    list.replaceChildren(...(data.offered === null
      ? [sub("Брокер не ответил: показаны только уже выбранные модели.")] : []),
    ...(data.items.length ? data.items.map(draw) : [sub("На сервере нет разработчиков.")]));
    rules.show(data);
  }
  /** Перечитать настройки. Несохранённый ввод остаётся. */
  function refresh() {
    if (loading || dirty()) return loading;
    if (!list.childElementCount) list.replaceChildren(sub("Загрузка…"));
    loading = api(PATH).then(data => { if (!dirty()) show(data); }).catch(err => {
      if (!dirty()) list.replaceChildren(sub(err.message), button("Повторить", refresh, "plain", "refresh"));
    }).finally(() => { loading = null; });
    return loading;
  }
  return {root, refresh};
}
