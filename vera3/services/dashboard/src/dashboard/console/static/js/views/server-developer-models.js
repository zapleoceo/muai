/** Все модели Брокера по группам. Отметить можно модели своей подписки, у остальных написано, почему нельзя. */
import { h, sub } from "../kit.js";
import { providerName } from "./broker-models-forms.js";

const owns = (group, item) => group.subscription && group.provider === item.provider
  && (group.account_id === null || group.account_id === item.account);

function title(group) {
  if (!group.subscription) return providerName(group.provider) + " · по API";
  return [providerName(group.provider), group.account, group.account_id].filter(Boolean).join(" · ");
}

const elsewhere = (group, model) => group.subscription ? "работает по другой подписке"
  : model.free ? "только по API" : "только по API, за деньги";

/** value() — null, пока владелец ничего не трогал и действуют все модели подписки. */
export function modelTicks(item, catalog, changed) {
  const groups = catalog || [];
  const own = groups.filter(group => owns(group, item));
  const known = new Map(own.flatMap(group => group.models.map(model => [model.name, model.why])));
  const on = new Set(item.models || [...known].filter(([, why]) => !why).map(([name]) => name));
  on.add(item.model);
  const names = [...new Set([...known.keys(), ...on])].sort();
  let touched = false;
  const tick = name => {
    const why = known.has(name) ? known.get(name) : catalog && "Брокер такую модель не знает";
    return h("label", {}, h("input", {type:"checkbox", checked:on.has(name), disabled:!!why && !on.has(name),
      onchange(event) {
        if (event.target.checked) on.add(name); else on.delete(name);
        touched = true;
        changed();
      }}), h("span", {}, name, why && sub(" · " + why)));
  };
  const other = group => h("details", {class:"sd-group"},
    h("summary", {}, `${title(group)} · ${group.models.length}`),
    h("ul", {}, ...group.models.map(model => h("li", {}, model.name, sub(" · " + elsewhere(group, model))))));
  const root = h("div", {class:"stack"},
    h("fieldset", {class:"sd-ticks"}, h("legend", {}, "Доступные модели"),
      own.length > 0 && sub(own.map(title).join(", ")), ...names.map(tick)),
    ...groups.filter(group => !owns(group, item)).map(other));
  const list = () => names.filter(name => on.has(name));
  return {root, list, value:() => touched || item.models ? list() : null};
}
