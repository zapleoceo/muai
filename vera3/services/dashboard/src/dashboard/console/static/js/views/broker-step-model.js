import { api, box, errorPanel, h, hide, input, label, modal, select, sub } from "../kit.js";

let catalogue, checkedAt = 0;

function getModels() {
  if (!catalogue || Date.now() - checkedAt > 60_000) {
    checkedAt = Date.now();
    catalogue = api("studio/models").catch(error => {
      catalogue = null;
      throw error;
    });
  }
  return catalogue;
}

export async function pickStepModel(capability, step, chosen, panel = modal("Выбрать модель")) {
  panel.replaceChildren(sub("Загружаем каталог Брокера…"));
  try {
    const models = (await getModels()).filter(model => model.owned_by && model.capabilities?.includes(capability));
    if (!panel.isConnected) return;
    const providers = [...new Set(models.map(model => model.owned_by))].sort();
    const provider = select([["", "Все провайдеры"], ...providers.map(name => [name, name])],
      providers.includes(step.provider) ? step.provider : "");
    const search = input("Название или ID", { type: "search" });
    const result = box("stack");

    function render() {
      const term = search.value.trim().toLowerCase();
      const matches = models.filter(model => (!provider.value || provider.value === model.owned_by) &&
        [model.id, model.name, model.owned_by].join(" ").toLowerCase().includes(term));
      result.replaceChildren(...(matches.length ? matches.map(model => {
        const current = step.model === model.id && step.provider === model.owned_by;
        return h("button", { type: "button", class: "record", "aria-pressed": current, onclick: () => {
          hide();
          chosen(model);
        } }, box("copy", h("b", {}, model.name || model.id),
          model.name && model.name !== model.id && sub(model.id),
          model.billing_type === "subscription" && sub(model.available === false ? "Подписка · сейчас недоступна" : "Подписка")));
      }) : [sub("В каталоге нет моделей по этому фильтру.")]));
    }

    panel.replaceChildren(box("stack", sub(capability), label("Поиск модели", search), label("Провайдер", provider), result));
    search.oninput = render;
    provider.onchange = render;
    render();
    search.focus();
  } catch (error) {
    if (panel.isConnected) panel.replaceChildren(errorPanel(error, () => pickStepModel(capability, step, chosen, panel)));
  }
}
