/** Модели одного разработчика: галочка, имя и сколько прогонов этой модели идёт сразу. */
import { h, sub } from "../kit.js";

const hasAstra = names => names.some(name => /(^|[^a-z])astra([^a-z]|$)/i.test(name));

/** Первая отмеченная — основная. value() бросает ошибку, если отмечать нечего. */
export function modelList(item, changed) {
  const rows = item.choices.map(choice => {
    const main = sub("");
    const tick = h("input", {type:"checkbox", checked:choice.on, onchange:edit});
    const count = h("input", {type:"number", min:1, max:item.limit_max, step:1, required:true, value:choice.limit,
      "aria-label":"Сколько запусков сразу: " + choice.name, oninput:touch});
    return {name:choice.name, was:choice.on, tick, count, main,
      root:h("div", {class:"sd-model"},
        h("label", {}, tick, h("span", {}, choice.name, choice.why && sub(" · " + choice.why), main)), count)};
  });
  const hint = h("small", {role:"status"});
  const root = h("fieldset", {class:"sd-models", "data-principal":item.principal},
    h("legend", {}, item.name), ...rows.map(row => row.root), hint);
  const chosen = () => rows.filter(row => row.tick.checked);
  function paint() {
    const on = chosen();
    for (const row of rows) {
      row.count.disabled = !row.tick.checked;
      row.main.textContent = row === on[0] ? " · основная" : "";
    }
    hint.textContent = !on.length ? "Отметьте хотя бы одну модель."
      : item.provider === "codex-sub" && !hasAstra(on.map(row => row.name))
        ? "Без Astra сложные карточки Codex останутся в очереди." : "";
  }
  function touch() { root.dataset.dirty = ""; changed(); }
  function edit() { paint(); touch(); }
  paint();
  return {root, principal:item.principal, dirty:() => "dirty" in root.dataset,
    saved({version}) { item.version = version; delete root.dataset.dirty; },
    valid:() => chosen().length > 0 && chosen().every(row => row.count.reportValidity()),
    /** models: null — владелец галочек не трогал, и новые модели подписки включаются сами. */
    value() {
      const on = chosen(), same = rows.every(row => row.was === row.tick.checked);
      return {principal:item.principal, model:on[0].name, expected_version:item.version,
        models:item.models === null && same ? null : on.map(row => row.name),
        model_limits:Object.fromEntries(on.map(row => [row.name, Number(row.count.value)]))};
    }};
}
