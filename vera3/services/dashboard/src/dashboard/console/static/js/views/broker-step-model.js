import { api, h } from "../kit.js";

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

function supportsCapability(model, capability) {
  if (!model.owned_by || !model.capabilities?.includes(capability)) return false;
  if (capability !== "video") return true;
  return model.available !== false && model.owned_by === "gemini" && model.id.startsWith("gemini/") &&
    model.output_modalities?.includes("video") &&
    Number.isFinite(model.price?.input_usd_per_mtok) && Number.isFinite(model.price?.output_usd_per_mtok);
}

const optionKey = (provider, id) => id ? JSON.stringify([provider, id]) : "";

export function stepModelSelect(capability, step, index, chosen) {
  const prompt = h("option", { value: "", disabled: true }, "Загружаем модели…");
  const saved = h("option", { hidden: true });
  const control = h("select", { class: "bq-model-picker", "aria-label": "Модель шага " + (index + 1) }, prompt, saved);
  const byKey = new Map();
  let loading = false, loaded = false;

  function update() {
    const key = optionKey(step.provider, step.model);
    const fallback = !byKey.has(key) && Boolean(step.provider) && (capability !== "video" || Boolean(key));
    saved.hidden = !fallback;
    saved.value = "__saved__";
    saved.textContent = step.model || [step.provider, "модель по умолчанию"].join(" · ");
    control.value = fallback ? saved.value : key;
  }

  async function load() {
    if (loading || loaded) return;
    loading = true;
    try {
      const models = (await getModels()).filter(model => supportsCapability(model, capability));
      if (!control.isConnected) return;
      const groups = new Map();
      models.sort((a, b) => a.owned_by.localeCompare(b.owned_by) || (a.name || a.id).localeCompare(b.name || b.id));
      for (const model of models) {
        const key = optionKey(model.owned_by, model.id);
        if (byKey.has(key)) continue;
        byKey.set(key, model);
        if (!groups.has(model.owned_by)) groups.set(model.owned_by, h("optgroup", { label: model.owned_by }));
        const availability = model.available === false ? " · сейчас недоступна" : "";
        groups.get(model.owned_by).append(h("option", { value: key }, (model.name || model.id) + availability));
      }
      control.append(...groups.values());
      loaded = true;
      prompt.textContent = models.length ? "Выбрать модель" : "Для этого типа запроса моделей нет";
      update();
    } catch {
      prompt.textContent = "Каталог недоступен · откройте список снова";
    } finally {
      loading = false;
    }
  }
  control.onchange = () => {
    const model = byKey.get(control.value);
    if (model) chosen(model);
  };
  control.onfocus = load;
  update();
  void load();
  return { control, update };
}
