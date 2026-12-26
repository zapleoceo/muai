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

const TASK = /^(chat:|vision$|structured$|translate$|prefilter$)/;

/** capability "agent": у новой цепочки агента типа запроса нет, подходит любая модель, которая отвечает текстом. */
function supportsCapability(model, capability) {
  // Не для нового выбора: аккаунт подписки сейчас не предлагает модель. Сохранённый шаг остаётся.
  if (model.offered === false) return false;
  if (capability === "agent") return Boolean(model.owned_by && model.capabilities?.some(name => TASK.test(name)));
  if (!model.owned_by || !model.capabilities?.includes(capability)) return false;
  if (capability !== "video") return true;
  if (!model.output_modalities?.includes("video") || !model.id?.startsWith(model.owned_by + "/")) return false;
  if (model.video_queue_eligible !== undefined) return model.video_queue_eligible === true;
  // Older Brokers only accepted fully priced Gemini video pins.
  return model.available !== false && model.owned_by === "gemini" &&
    Number.isFinite(model.price?.input_usd_per_mtok) && Number.isFinite(model.price?.output_usd_per_mtok);
}

const optionKey = (provider, id) => id ? JSON.stringify([provider, id]) : "";

/** extra — модели только этой цепочки: Брокер отдаёт их вместе с ней, в общем каталоге их нет. */
export function stepModelSelect(capability, step, index, chosen, extra = []) {
  const prompt = h("option", { value: "", disabled: true }, "Загружаем модели…");
  const saved = h("option", { hidden: true });
  const control = h("select", { class: "bq-model-picker", "aria-label": "Модель шага " + (index + 1) }, prompt, saved);
  const byKey = new Map();
  const note = capability === "video" && h("small", {class:"bq-video-state", hidden:true, role:"status"});
  let loading = false, loaded = false;

  function update() {
    const key = optionKey(step.provider, step.model);
    const fallback = !byKey.has(key) && Boolean(step.provider) && (capability !== "video" || Boolean(key));
    saved.hidden = !fallback;
    saved.value = "__saved__";
    saved.textContent = step.model || [step.provider, "модель по умолчанию"].join(" · ");
    control.value = fallback ? saved.value : key;
    if (note) {
      const model = byKey.get(key);
      note.textContent = !key ? "" : !model
        ? (loaded ? "Сохранённой модели нет в каталоге для видео." : "Проверяем доступность модели…")
        : model.video_queue_active === false ? "Запуск пока не активирован. Шаг можно сохранить."
        : model.available === false ? "Модель сейчас недоступна." : "";
      note.hidden = !note.textContent;
    }
  }

  async function load() {
    if (loading || loaded) return;
    loading = true;
    try {
      const models = [...await getModels(), ...extra].filter(model => supportsCapability(model, capability));
      if (!control.isConnected) return;
      const groups = new Map();
      models.sort((a, b) => a.owned_by.localeCompare(b.owned_by) || (a.name || a.id).localeCompare(b.name || b.id));
      for (const model of models) {
        const key = optionKey(model.owned_by, model.id);
        if (byKey.has(key)) continue;
        byKey.set(key, model);
        if (!groups.has(model.owned_by)) groups.set(model.owned_by, h("optgroup", { label: model.owned_by }));
        const availability = note && model.video_queue_active === false ? " · настройка" :
          model.available === false ? " · сейчас недоступна" : "";
        const label = note ? (model.name || model.id).replace(model.owned_by + "/", "") : model.name || model.id;
        groups.get(model.owned_by).append(h("option", { value: key, title:model.id }, label + availability));
      }
      control.append(...groups.values());
      loaded = true;
      prompt.textContent = models.length ? "Выбрать модель" : "Подходящих моделей нет";
      update();
    } catch {
      prompt.textContent = "Каталог недоступен · откройте список снова";
      if (note && step.model) note.textContent = "Не удалось проверить доступность модели.";
    } finally {
      loading = false;
    }
  }
  control.onchange = () => {
    const model = byKey.get(control.value);
    if (model) {
      chosen(model);
      if (note) update();
    }
  };
  control.onfocus = load;
  update();
  void load();
  return { control, update, note };
}
