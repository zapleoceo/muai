/** Студия → Агенты → Разработчик: модели и число карточек серверных разработчиков. Черновик живёт до сохранения. */
import { api, box, button, h, label, pending, select, sub, toast } from "../kit.js";

const PATH = "agents/developers";
const isAstra = model => /(^|[^a-z])astra([^a-z]|$)/i.test(model);

/** Все имена, которые есть смысл показать: каталог Брокера и то, что уже выбрано. */
function names(item, offered) {
  return [...new Set([...(offered || []), ...(item.models || []), item.model])].sort();
}

function editor(item, offered, max, saved) {
  const all = names(item, offered);
  const ticked = new Set(item.models || all);
  let touched = false;
  const title = h("h3", {}, item.name);
  const status = h("small", {role:"status"});
  const main = h("span");
  const hint = h("small", {});
  const count = h("input", {type:"number", min:1, max, step:1, required:true, value:item.max_parallel});
  let model = item.model;
  function paint() {
    const allowed = all.filter(name => ticked.has(name));
    if (!allowed.includes(model)) model = allowed[0] ?? "";
    const field = select(allowed.map(name => [name, name]), model);
    field.setAttribute("aria-label", "Основная модель");
    field.onchange = () => { model = field.value; changed(); };
    main.replaceChildren(field);
    hint.textContent = item.provider === "codex-sub" && !allowed.some(isAstra)
      ? "Сложные карточки Codex берёт только на Astra. Пока она не отмечена, он вернёт их в очередь." : "";
  }
  const send = button("Сохранить", () => {
    if (!count.reportValidity()) return;
    pending(send, async () => {
      status.textContent = "";
      try {
        const reply = await api(PATH, {principal:item.principal, model, max_parallel:Number(count.value),
          models:touched || item.models ? all.filter(name => ticked.has(name)) : null, expected_version:item.version});
        toast("Сохранено. Действует со следующего прогона.", "success");
        saved(reply.item);
      } catch (err) { status.textContent = err.message; }
    }, "Сохранение…");
  }, "primary");
  function changed() { send.disabled = !ticked.size; root.dataset.dirty = ""; status.textContent = ""; }
  const models = h("fieldset", {class:"sd-models"}, h("legend", {}, "Доступные модели"),
    ...all.map(name => h("label", {}, h("input", {type:"checkbox", checked:ticked.has(name), onchange(event) {
      if (event.target.checked) ticked.add(name); else ticked.delete(name);
      touched = true;
      paint();
      changed();
    }}), h("span", {}, name, offered && !offered.includes(name) && sub(" · Брокер сейчас не отдаёт")))));
  count.oninput = changed;
  send.disabled = true;
  paint();
  const root = h("section", {class:"stack sd-developer", "data-principal":item.principal}, title, models,
    label("Основная модель", main, "Берётся, если карточка не просит другую."), hint,
    label("Сколько карточек сразу", count), box("toolbar", send), status);
  return root;
}

export function serverDevelopers() {
  const list = box("stack");
  const root = h("section", {class:"stack sd-panel", "aria-label":"Серверные разработчики"},
    h("h3", {}, "Серверные разработчики"),
    sub("Модель для карточки выбирается только из отмеченных. Изменения действуют со следующего прогона."), list);
  let loading = null;
  const dirty = () => !!list.querySelector("[data-dirty]");
  function show(data) {
    const draw = item => editor(item, data.offered?.[item.provider], data.parallel_max, next => {
      list.querySelector(`[data-principal="${CSS.escape(next.principal)}"]`)?.replaceWith(draw(next));
    });
    list.replaceChildren(...(data.offered === null
      ? [sub("Брокер не ответил: показаны только уже выбранные модели.")] : []),
    ...(data.items.length ? data.items.map(draw) : [sub("На сервере нет разработчиков.")]));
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
