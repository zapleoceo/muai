/** Брокер → «Мои модели»: список по провайдерам, включение, проверка и подключение новых. */
import { api, box, button, empty, errorPanel, h, modal, number, svg, pending, span, stamp, sub, toast, tool } from "../kit.js";
import { validActivity } from "./broker-activity.js";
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
  // Rows are rebuilt on every poll: what must survive a rebuild lives here.
  const watchers = new Set(), sending = new Set(), errors = new Map();
  const list = box("stack");
  const addModel = button("Добавить модель", () => openModelForm(), "primary", "plus");
  const addProvider = button("Добавить провайдера", () => openProviderForm(), "plain", "cloud");
  addModel.disabled = addProvider.disabled = true;
  root.replaceChildren(box("br bmm pad stack", h("h1", {}, "Мои модели"),
    box("row wrap", addModel, addProvider, tool("Обновить", "refresh", () => load())), list));

  let activityRevision = 0, activity = null;
  function plot(cell) {
    const row = activity?.rows.get(cell.dataset.model);
    if (!row) return cell.replaceChildren(sub(activity ? "Нет записей" : "Нет данных"));
    const { calls, errors } = row, peak = Math.max(1, ...calls);
    const total = values => number(values.reduce((a, b) => a + b, 0));
    const label = "Всего " + total(calls) + " · ошибок " + total(errors);
    const graph = svg("svg", { viewBox: "0 0 " + calls.length * 6 + " 32",
      preserveAspectRatio: "none", role: "img", "aria-label": label });
    calls.forEach((count, i) => {
      const bar = (size, fill) => svg("rect", { x: i * 6, y: 32 - size, width: 5, height: size, fill });
      graph.append(svg("g", {}, svg("title", {}, activity.times[i] +
        " · всего " + number(count) + " · ошибок " + number(errors[i])),
        bar(32, "transparent"), bar(32 * count / peak, "var(--accent)"), bar(32 * errors[i] / peak, "var(--red)")));
    });
    cell.replaceChildren(graph, sub(label));
  }

  async function loadActivity() {
    const request = ++activityRevision;
    let next = null;
    try {
      const result = await api("studio/broker/overview?period=24h");
      const times = result.series.map(item => new Date(item.ts).toISOString().slice(0, 16).replace("T", " ") + " UTC");
      const rows = new Map();
      for (const row of result.activity.models) {
        if (times.length && validActivity(row, times.length)) rows.set(row.name, row);
      }
      next = { times, rows };
    } catch { /* Model management remains available without usage statistics. */ }
    if (request !== activityRevision) return;
    activity = next;
    list.querySelectorAll(".bmm-activity").forEach(plot);
  }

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
      loadActivity();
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

  function modelRow(model, address) {
    const checking = sending.has(model.id) || waiting(model.probe?.status) ||
      [...watchers].some(watcher => watcher.match(model));
    const power = h("input", { type: "checkbox", checked: model.enabled,
      "aria-label": "Включена: " + model.id });
    power.onchange = () => toggle(model, power);
    const check = button("Проверить", () => probe(model), "plain", "check");
    check.disabled = checking;
    const chart = h("td", { class: "bmm-activity", "data-model": model.id });
    plot(chart);
    return h("tr", { class: "bmm-model", "aria-label": model.id },
      h("th", { scope: "row" }, h("b", {}, model.id), sub(providerName(model.provider)), address && sub(address)),
      chart,
      h("td", {}, priceText(model.price),
        box("row wrap", ...abilityList(model.abilities).map(title => span(title, "tag")))),
      h("td", {}, h("label", { class: "row" }, power, span(model.enabled ? "Включена" : "Выключена")),
        model.provider === "opencode-sub" && !model.can_probe && !model.probe?.reason
          ? sub("Из списка подписки") : checkLine(checking ? { status: "running" } : model.probe),
        offerNote(model) && sub(offerNote(model))),
      h("td", {}, box("row wrap", model.can_probe && check,
        button("Цена и возможности", () => modal("Цена и возможности", editModelForm(model, () => {
          toast("Сохранено", "success");
          load();
        })), "plain", "edit")),
        h("p", { class: "error", role: "alert" }, errors.get(model.id) ?? "")));
  }

  function render() {
    if (!data) return;
    const addresses = new Map(data.providers.map(p => [p.name, p.base_url]));
    const models = [...data.models].sort((a, b) => a.provider.localeCompare(b.provider));
    const unused = data.providers.filter(p => p.kind === "openai_compatible" &&
      !models.some(model => model.provider === p.name));
    const columns = ["Модель и провайдер", "Вызовы за 24 ч", "Цена и возможности", "Состояние", "Действия"];
    list.replaceChildren(models.length ? box("bmm-scroll",
      h("table", { "aria-label": "Мои модели" },
        h("thead", {}, h("tr", {}, ...columns.map(name => h("th", { scope: "col" }, name)))),
        h("tbody", {}, ...models.map(model => modelRow(model, addresses.get(model.provider))))))
      : empty("Моделей пока нет."),
      ...unused.map(p => sub(providerName(p.name) + " · " + p.base_url + " · Моделей пока нет.")));
  }

  load();
  return { refresh: ({ keepInput } = {}) => { if (!keepInput) return load(); } };
}
