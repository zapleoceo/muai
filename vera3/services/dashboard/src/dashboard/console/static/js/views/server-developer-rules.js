/** Промт серверных разработчиков: общие правила, правила проектов и готовый текст задания. */
import { api, box, button, h, modal, pending, sub, toast } from "../kit.js";
import { versionNotice } from "./prompt-versions.js";

const LONG = "white-space:pre-wrap;overflow-wrap:anywhere";

/** Черновики соседних полей при перечитывании этого правила остаются. */
function ruleField(rule, changed) {
  const field = h("textarea", {rows:6, required:true, value:rule.prompt, "aria-label":rule.name});
  const standard = button("Вернуть стандартный текст", () => pending(standard, async () => {
    try {
      const now = await api("agents/prompts/compare?" + new URLSearchParams({kind:"tool", id:rule.id}));
      await api("agents/prompts/choice", {kind:"tool", id:rule.id, action:"take",
        expected_version:rule.version, template_sha:now.template_sha});
      toast("Действует стандартный текст", "success");
      await reread();
    } catch (err) { toast(err.message, "error"); }
  }, "Сохранение…"), "plain");
  const tail = box("stack");
  function paint() {
    tail.replaceChildren(...[versionNotice("tool", rule, {name:rule.name, saved:reread}),
      rule.version > 0 && box("toolbar", standard)].filter(Boolean));
  }
  async function reread() {
    Object.assign(rule, (await api("agents/developers")).rules.find(next => next.id === rule.id));
    field.value = rule.prompt;
    paint();
    changed();
  }
  field.oninput = changed;
  paint();
  return {field, dirty:() => field.value !== rule.prompt, root:box("stack", field, tail),
    async save() {
      const next = await api("agents/prompts", {project:"vera", id:rule.id, prompt:field.value, expected_version:rule.version});
      Object.assign(rule, {version:next.version, prompt:field.value});
    }};
}

export function developerPrompt(data, changed) {
  const [common, ...projects] = data.rules.map(rule => ({rule, ...ruleField(rule, changed)}));
  const all = [common, ...projects].filter(Boolean);
  const who = data.items[0]?.principal;
  const project = data.projects.includes("muai") ? "muai" : data.projects[0];
  const sample = button("Показать задание целиком", () => pending(sample, async () => {
    try {
      const {text} = await api("agents/developers/sample?" + new URLSearchParams({principal:who, project}));
      modal("Что получает разработчик", box("stack", sub("Карточка здесь примерная, остальной текст настоящий."),
        h("div", {class:"note", style:LONG}, text)));
    } catch (err) { toast(err.message, "error"); }
  }, "Загрузка…"), "plain");
  const root = h("section", {class:"stack", "aria-label":"Промт"}, h("h3", {}, "Промт"), common?.root,
    ...projects.map(one => h("details", {class:"sd-rule", "data-rule":one.rule.id},
      h("summary", {}, one.rule.name.replace("проекта ", "")), one.root)),
    who && project && box("toolbar", sample));
  return {root, valid:() => all.every(one => one.field.value.trim()), parts:all};
}
