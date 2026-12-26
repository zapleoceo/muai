/** Брокер → «Мои модели»: список по провайдерам, включение, проверка и подключение новых. */
import { api, box, button, empty, errorPanel, h, modal, pending, span, stamp, sub, toast, tool } from "../kit.js";
import { clearStale, showStale } from "../stale.js";
import { abilityList, addModelForm, addProviderForm, base, checkText, editModelForm,
  priceText, providerName } from "./broker-models-forms.js";

const waiting = status => status === "queued" || status === "running";
const finished = status => status === "ok" || status === "failed";
const POLL_MS = 4000, POLL_LIMIT = 45;

function checkLine(probe = {}) {
  return h("p", { class: "bmm-check", role: "status", "data-state": probe.status ?? "never" },
    checkText(probe), probe.at && finished(probe.status) ? " · " + stamp(probe.at) : "");
}

/** `offered`: предлагает ли модель сейчас аккаунт подписки; null или нет поля — неизвестно. */
function offerNote(model) {
  if (model.offered === false) {
    return "Аккаунт сейчас не предлагает эту модель. Для новых назначений недоступна, " +
      "действующие цепочки не меняются.";
  }
  return model.source === "account" &&
    "Аккаунт предлагает эту модель. Чтобы ей пользоваться, её нужно проверить.";
}

export function brokerModels(root) {
  let data = null, readAt = null, revision = 0, timer = null, ticks = 0;
  // Cards are rebuilt on every poll: what must survive a rebuild lives here.
  const watchers = new Set(), sending = new Set(), errors = new Map();
  const list = box("stack");
  const addModel = button("Добавить модель", () => openModelForm(), "primary", "plus");
  const addProvider = button("Добавить провайдера", () => openProviderForm(), "plain", "cloud");
  addModel.disabled = addProvider.disabled = true;
  root.replaceChildren(box("br bmm pad stack", h("h1", {}, "Мои модели"),
    box("row wrap", addModel, addProvider, tool("Обновить", "refresh", () => load())), list));

  function schedule() {
    clearTimeout(timer);
    const busy = watchers.size || data?.models.some(model => waiting(model.probe?.status));
    if (!busy || !root.isConnected) return;
    if (ticks >= POLL_LIMIT) {
      toast("Проверка идёт дольше обычного. Нажмите «Обновить» позже.");
      watchers.clear();
      render();
      return;
    }
    timer = setTimeout(() => { ticks += 1; load(true); }, POLL_MS);
  }

  function show(next) {
    data = next;
    for (const watcher of watchers) {
      const model = data.models.find(watcher.match);
      // The time of the last check tells a new verdict from the previous one.
      if (model && finished(model.probe.status) && model.probe.at !== watcher.before) {
        watchers.delete(watcher);
        watcher.done?.(model);
      }
    }
    addModel.disabled = !data.providers.length;
    addProvider.disabled = false;
    render();
  }

  async function load(quiet = false) {
    const current = ++revision;
    if (!quiet) {
      ticks = 0;
      if (!data) list.replaceChildren(sub("Загрузка…"));
    }
    try {
      const next = await api(base);
      if (!Array.isArray(next.models) || !Array.isArray(next.providers)) {
        throw Error("Брокер прислал непонятный ответ. Попробуйте позже.");
      }
      if (current !== revision) return;
      readAt = Date.now();
      clearStale(list);
      show(next);
    } catch (err) {
      if (current !== revision) return;
      if (quiet) showStale(list, readAt, () => load(true));
      else list.replaceChildren(errorPanel(err, () => load()));
    }
    schedule();
  }

  /** Ждёт итог проверки: `done` получает модель, когда он появится в списке. */
  function follow(reply, match, before, done) {
    if (reply.pending || waiting(reply.probe?.status)) watchers.add({ match, before, done });
    load();
  }

  function openModelForm() {
    modal("Добавить модель", addModelForm(data.providers, (body, reply, visible) => {
      const slot = box("stack");
      const paint = model => slot.replaceChildren(h("b", {}, model.id), checkLine(model.probe),
        sub(model.enabled ? "Модель включена." : "Модель выключена."));
      if (reply.pending) {
        slot.replaceChildren(h("p", { role: "status" },
          "Проверка идёт дольше обычного. Результат появится здесь и в списке."));
      } else paint(reply);
      if (visible) modal("Результат проверки", slot);
      follow(reply, model => model.provider === body.provider &&
        (model.id === body.model || model.id.endsWith("/" + body.model)), null, paint);
    }));
  }

  async function openProviderForm() {
    await pending(addProvider, async () => {
      try {
        const { providers } = await api("studio/broker/providers");
        const keys = providers.flatMap(row => row.keys.filter(key => key.is_active !== false)
          .map(key => [String(key.id), key.label + " · " + providerName(row.provider)]));
        if (!keys.length) return toast("Сначала добавьте ключ в разделе «Провайдеры».", "error");
        modal("Добавить провайдера", addProviderForm(keys, () => {
          toast("Провайдер сохранён. Теперь добавьте его модель.", "success");
          load();
        }));
      } catch (err) {
        toast(err.message, "error");
      }
    }, "Загрузка…");
  }

  async function act(model, work) {
    errors.delete(model.id);
    try {
      await work();
    } catch (err) {
      errors.set(model.id, err.message);
      render();
    }
  }

  const toggle = (model, power) => act(model, async () => {
    power.disabled = true;
    await api(base + "/edit", { id: model.id, enabled: power.checked });
    await load();
  });

  const probe = model => act(model, async () => {
    sending.add(model.id);
    render();
    try {
      const reply = await api(base + "/probe", { id: model.id });
      if (reply.pending) toast("Проверка идёт дольше обычного. Результат появится в списке.");
      follow(reply, item => item.id === model.id, model.probe?.at);
    } finally {
      sending.delete(model.id);
    }
  });

  function card(model) {
    const checking = sending.has(model.id) || waiting(model.probe?.status) ||
      [...watchers].some(watcher => watcher.match(model));
    const power = h("input", { type: "checkbox", checked: model.enabled,
      "aria-label": "Включена: " + model.id });
    power.onchange = () => toggle(model, power);
    const check = button("Проверить", () => probe(model), "plain", "check");
    check.disabled = checking;
    return h("article", { class: "bmm-model", "aria-label": model.id },
      h("b", {}, model.id),
      h("label", { class: "row" }, power, span(model.enabled ? "Включена" : "Выключена")),
      span(priceText(model.price)),
      box("row wrap", ...abilityList(model.abilities).map(title => span(title, "tag"))),
      // Its own subscription lists it, so there is nothing to check.
      model.provider === "opencode-sub" && !model.can_probe && !model.probe?.reason
        ? sub("Из списка подписки") : checkLine(checking ? { status: "running" } : model.probe),
      offerNote(model) && sub(offerNote(model)),
      box("row wrap", model.can_probe && check,
        button("Цена и возможности", () => modal("Цена и возможности", editModelForm(model, () => {
          toast("Сохранено", "success");
          load();
        })), "plain", "edit")),
      h("p", { class: "error", role: "alert" }, errors.get(model.id) ?? ""));
  }

  function render() {
    if (!data) return;
    const names = [...new Set([...data.models.map(model => model.provider),
      ...data.providers.filter(p => p.kind === "openai_compatible").map(p => p.name)])].sort();
    list.replaceChildren(...names.map(name => {
      const models = data.models.filter(model => model.provider === name);
      const address = data.providers.find(p => p.name === name)?.base_url;
      return h("section", { class: "stack", "aria-label": providerName(name) },
        h("h2", {}, providerName(name)), address && sub(address),
        models.length ? box("bmm-grid", ...models.map(card)) : empty("Моделей пока нет."));
    }));
    if (!names.length) list.replaceChildren(empty("Моделей пока нет."));
  }

  load();
  return { refresh: ({ keepInput } = {}) => { if (!keepInput) return load(); } };
}
