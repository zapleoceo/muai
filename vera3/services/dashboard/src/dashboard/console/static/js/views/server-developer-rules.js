/** Правила, которые серверный разработчик получает с карточкой: правка с версиями и готовый текст задания. */
import { api, box, button, h, label, modal, pending, select, sub, toast } from "../kit.js";
import { versionNotice } from "./prompt-versions.js";

const LONG = "white-space:pre-wrap;overflow-wrap:anywhere";

function editor(rule, reload) {
  const status = h("small", {role:"status"});
  const field = h("textarea", {rows:6, required:true, maxLength:20000, value:rule.prompt});
  const run = (el, work) => pending(el, async () => {
    status.textContent = "";
    try { await work(); } catch (err) { status.textContent = err.message; }
  }, "Сохранение…");
  const save = button("Сохранить правила", () => field.reportValidity() && run(save, async () => {
    await api("agents/prompts", {project:"vera", id:rule.id, prompt:field.value, expected_version:rule.version});
    toast("Сохранено. Действует со следующего прогона.", "success");
    await reload(rule.id);
  }), "primary");
  const standard = button("Вернуть стандартный текст", () => run(standard, async () => {
    const now = await api("agents/prompts/compare?" + new URLSearchParams({kind:"tool", id:rule.id}));
    await api("agents/prompts/choice", {kind:"tool", id:rule.id, action:"take",
      expected_version:rule.version, template_sha:now.template_sha});
    toast("Действует стандартный текст", "success");
    await reload(rule.id);
  }), "plain");
  save.disabled = true;
  field.oninput = () => {
    save.disabled = !field.value.trim() || field.value === rule.prompt;
    if (field.value === rule.prompt) delete root.dataset.dirty; else root.dataset.dirty = "";
    status.textContent = "";
  };
  const root = h("section", {class:"stack", "data-rule":rule.id},
    label(rule.name, field), sub(rule.version ? "Версия " + rule.version : "Стандартный текст"),
    versionNotice("tool", rule, {name:rule.name, saved:() => reload(rule.id)}),
    box("toolbar", save, rule.version > 0 && standard), status);
  return root;
}

export function developerRules() {
  const root = box("stack");
  const dirty = () => !!root.querySelector("[data-dirty]");
  function show(data) {
    const reload = async id => {
      const next = (await api("agents/developers")).rules.find(rule => rule.id === id);
      root.querySelector(`[data-rule="${CSS.escape(id)}"]`)?.replaceWith(editor(next, reload));
    };
    const who = select(data.items.map(item => [item.principal, item.name]));
    const where = select(data.projects.map(key => [key, key]), data.projects.includes("muai") ? "muai" : undefined);
    who.setAttribute("aria-label", "Разработчик");
    where.setAttribute("aria-label", "Проект");
    const sample = button("Показать задание целиком", () => pending(sample, async () => {
      try {
        const {text} = await api("agents/developers/sample?" +
          new URLSearchParams({principal:who.value, project:where.value}));
        modal("Что получает разработчик", box("stack", sub("Карточка здесь примерная, остальной текст настоящий."),
          h("div", {class:"note", style:LONG}, text)));
      } catch (err) { toast(err.message, "error"); }
    }, "Загрузка…"), "plain");
    root.replaceChildren(h("h3", {}, "Правила для разработчиков"),
      sub("Их получают оба разработчика вместе с карточкой."), ...data.rules.map(rule => editor(rule, reload)),
      h("details", {}, h("summary", {}, "Правила рабочего каталога"), sub("Меняются только выпуском кода."),
        h("div", {class:"note", style:LONG}, data.workspace_rules)),
      h("details", {}, h("summary", {}, "Инструменты"), sub("Набор задаёт Брокер. Здесь его поменять нельзя."),
        h("p", {}, "Codex: командная оболочка и файлы внутри каталога проекта. "
          + "Claude: чтение, поиск и правка файлов проекта.")),
      ...(data.items.length && data.projects.length ? [box("toolbar", who, where, sample)] : []));
  }
  return {root, show, dirty};
}
