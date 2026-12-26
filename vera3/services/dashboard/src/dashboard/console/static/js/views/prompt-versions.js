/** Промпт Пульта и шаблон в коде: метка расхождения, сравнение, выбор и отмена. */
import { arrive } from "../apps.js";
import { api, back, box, button, h, label, loadFailed, modal, pending, select, sub, tag, toast } from "../kit.js";

const NOTE = {
  changed:"Действует сохранённый текст. Агент работает по нему, пока вы не выберете.",
  unknown:"Неизвестно, от какой версии правили этот текст.",
};
const DONE = {take:"Действует версия из кода", keep:"Оставлен ваш текст", undo:"Прежний текст возвращён"};

async function choose(data, action, saved) {
  await api("agents/prompts/choice", {kind:data.kind, id:data.id, action, expected_version:data.version,
    ...(action === "undo" ? {} : {template_sha:data.template_sha})});
  toast(DONE[action], "success");
  await saved();
}

async function compare(kind, id, title, shared, saved) {
  let data, view;
  try {
    [data, view] = await Promise.all([api("agents/prompts/compare?" + new URLSearchParams({kind, id})),
      arrive(import("./prompt-comparison.js"), "prompt-proposals")]);
  } catch (err) {
    if (err.status) toast(err.message, "error"); else void loadFailed();
    return;
  }
  const error = h("p", {class:"error", role:"alert"});
  const act = (text, action, cls) => {
    const el = button(text, () => pending(el, async () => {
      error.textContent = "";
      try { await choose(data, action, saved); back(); } catch (err) { error.textContent = err.message; }
    }, "Сохранение…"), cls);
    return el;
  };
  // База известна — главное, что поменяли в коде; иначе сравнить можно только с сохранённым текстом.
  const pairs = {mine:[data.prompt, data.template], code:[data.base, data.template]};
  const known = data.base != null && data.base !== data.template;
  const pick = select([["code", "Что изменилось в коде"], ["mine", "Ваш текст и новая версия"]], known ? "code" : "mine");
  const diff = box("prompt-diff");
  const show = () => diff.replaceChildren(view.promptComparison(...pairs[pick.value]));
  pick.onchange = show;
  show();
  modal(title, box("stack pp-page", sub(NOTE[data.template_state] || "Сохранённый текст основан на текущей версии из кода."),
    shared && sub("Общая инструкция действует для всех инструментов должности."),
    known ? label("Сравнение", pick) : sub("Слева ваш текст, справа версия из кода."), diff, error,
    box("toolbar", act("Взять новую", "take", "primary"), act("Оставить свою", "keep", "plain")),
    sub("Прежний текст останется в истории, выбор можно отменить.")));
}

/** row — запись реестра с template_state и can_undo; saved перечитывает реестр после выбора. */
export function versionNotice(kind, row, {name, disabled = false, shared = false, saved}) {
  const drift = NOTE[row.template_state];
  if (!drift && !row.can_undo) return null;
  const changed = row.template_state === "changed";
  const title = (kind === "role" ? "Общая инструкция" : "Инструмент") + " · " + name;
  const open = button("Показать разницу", () => pending(open, () => compare(kind, row.id, title, shared, saved), "Загрузка…"), "plain");
  const undo = button("Вернуть прежний текст", () => pending(undo, async () => {
    try { await choose({kind, id:row.id, version:row.version}, "undo", saved); } catch (err) { toast(err.message, "error"); }
  }, "Сохранение…"), "plain");
  open.disabled = undo.disabled = disabled;
  return h("div", {class:"stack prompt-version", "data-local":JSON.stringify([kind, row.id, row.version, row.template_state, disabled]),
    "data-key":"version:" + kind + ":" + row.id},
    drift && box("toolbar", tag(changed ? "В коде новая версия" : "Версия неизвестна", changed ? "warning" : "neutral"), sub(title)),
    drift && sub(drift),
    box("toolbar", drift && open, row.can_undo && undo, !drift && sub(title)));
}

/** Правила из констант кода, только для чтения. Без tool — по всем инструментам. */
export async function codeRules(tool = "", names = {}) {
  let items;
  try { items = (await api("agents/prompts/code-rules")).items; } catch (err) { toast(err.message, "error"); return; }
  const shown = items.filter(rule => !tool || rule.tool === tool);
  modal("Правила в коде", box("stack", sub("Действуют вместе с промптом. Меняются только выпуском кода."),
    ...shown.map(rule => h("details", {class:"prompt-code-rule"},
      h("summary", {}, tool ? rule.name : (names[rule.tool] || rule.tool) + " · " + rule.name),
      sub(rule.source.replace(":", " · ")),
      h("div", {class:"note", style:"white-space:pre-wrap;overflow-wrap:anywhere"},
        rule.text ?? "Текст хранится в другой службе и здесь не читается.")))));
}
