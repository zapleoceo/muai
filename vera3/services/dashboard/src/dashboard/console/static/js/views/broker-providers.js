import { api, box, button, empty, errorPanel, form, h, input, label, modal, number,
  select, span, stamp, sub, tabs, toast, usd, tool } from "../kit.js";
import { capabilityName as capName } from "./broker-labels.js";

const base = "studio/broker/";
const providerName = name => ({ vivix: "VivixAI", elevenlabs: "ElevenLabs" })[name] ?? name;
const status = {
  alive: "Работает", cooling: "Пауза", dead: "Ошибка", disabled: "Выключен",
  ok: "Работает", inactive: "Выключен", exhausted: "Квота исчерпана",
  no_models: "У аккаунта нет доступных моделей", denied: "Недостаточно прав",
  capped: "Дневной лимит", no_credits: "Нет средств", cooldown: "Пауза по лимиту",
  neterr: "Нет соединения", unknown: "Ответ не распознан",
};
const tiers = [["free", "Бесплатный"], ["trial", "Пробный"], ["paid", "Платный"]];
const keyStatus = key => key.is_active === false ? status.disabled : (status[key.status] ?? key.status ?? "—");
const keyTier = value => tiers.find(([id]) => id === value)?.[1] ?? value ?? "—";
const normalize = value => String(value ?? "").toLocaleLowerCase();
const money = value => value == null ? "—" : usd(value);
const limitFields = [
  ["daily_cost_cap_usd", "Дневной лимит, USD"],
  ["manual_req_limit", "Запросы"],
  ["manual_tok_limit", "Все токены"],
  ["manual_tok_in_limit", "Входящие токены"],
  ["manual_tok_out_limit", "Исходящие токены"],
];

function keyForm(catalogue, key, refresh, chosenProvider) {
  const provider = select(catalogue.map(row => [row.provider, providerName(row.provider)]), key?.provider ?? chosenProvider);
  const name = input("", { required: true, maxLength: 100, value: key?.label ?? "" });
  const token = input("", { type: "password", required: !key, maxLength: 8192, autocomplete: "new-password" });
  const tier = select(tiers);
  const route = h("p", { class: "muted", hidden: true });
  const reserve = h("input", { type: "checkbox", checked: key?.is_reserve ?? false });
  const active = h("input", { type: "checkbox", checked: key?.is_active ?? true });
  const account = input("", { maxLength: 64, pattern: "[A-Za-z0-9_\\-]+", value: key?.account_id ?? "" });
  const scopes = box("stack");
  const limits = limitFields.map(([field, title], index) => [field, title, h("input", {
    type: "number", min: index ? 1 : 0, step: index ? 1 : "any", value: key?.[field] ?? "",
  })]);
  function scopeOptions() {
    const row = catalogue.find(item => item.provider === provider.value);
    tier.value = key?.tier ?? row?.default_tier ?? "free";
    route.hidden = row?.routing_status !== "credential_only";
    route.textContent = route.hidden ? "" : "Для этого провайдера доступны сохранение и проверка ключа. Генерация ещё недоступна.";
    const checked = key?.scopes ?? (row ? [row.default_scope] : []);
    scopes.replaceChildren(...(row?.scopes ?? []).map(scope =>
      h("label", { class: "row start" },
        h("input", { type: "checkbox", value: scope, checked: checked.includes(scope) }), scope)));
  }
  provider.onchange = scopeOptions;
  scopeOptions();
  return form(key ? "Сохранить" : "Добавить ключ", async close => {
    const body = {
      label: name.value.trim(), tier: tier.value,
      scopes: [...scopes.querySelectorAll("input:checked")].map(control => control.value),
      is_reserve: reserve.checked, account_id: account.value.trim() || null,
    };
    for (const [field, , control] of limits) {
      body[field] = control.value === "" ? null : control.valueAsNumber;
    }
    if (key) body.is_active = active.checked;
    else body.provider = provider.value;
    if (token.value.trim()) body.token = token.value.trim();
    await api(base + (key ? "provider-keys/" + key.id + "/edit" : "provider-keys"), body);
    token.value = "";
    if (close()) toast(key ? "Ключ обновлён" : "Ключ добавлен");
    await refresh();
  }, key ? sub(providerName(key.provider)) : label("Провайдер", provider), route, label("Название", name),
    label(key ? "Новый ключ" : "Ключ API", token, key ? "Оставьте пустым, чтобы сохранить текущий ключ." : ""),
    label("Тариф ключа", tier), label("Аккаунт", account),
    h("label", { class: "row start" }, reserve, "Резервный ключ"),
    key && h("label", { class: "row start" }, active, "Ключ включён"),
    h("details", {}, h("summary", {}, "Разрешения"), scopes),
    h("details", {}, h("summary", {}, "Лимиты"), box("stack", ...limits.map(([, title, control]) => label(title, control)))));
}

function keyDetails(catalogue, key, refresh) {
  const path = base + "provider-keys/" + key.id;
  const result = h("p", { role: "status" });
  const entitled = box("stack");
  const probe = button("Проверить ключ", async () => {
    probe.disabled = true;
    result.textContent = "Проверяем…";
    try {
      const data = await api(path + "/test", {});
      result.textContent = (status[data.verdict] ?? data.verdict) +
        (data.http_status ? " · HTTP " + data.http_status : "");
      entitled.replaceChildren(...(data.entitled_models ?? []).map(model => h("code", {}, model)));
      await refresh();
    } catch (err) {
      result.textContent = err.message;
    } finally {
      probe.disabled = false;
    }
  }, "plain", "check");
  modal(key.label, box("stack",
    sub([providerName(key.provider), keyStatus(key), key.account_id].filter(Boolean).join(" · ")),
    sub("Последнее использование · " + stamp(key.last_used_at)),
    box("row wrap", h("span", {}, "Сегодня " + number(key.daily_used) + " запросов"),
      h("span", {}, "Потрачено " + usd(key.daily_cost_used_usd))),
    ...(key.axes ?? []).map(axis => h("label", { class: "field" },
      axis.name + " · " + number(axis.used) + " / " + number(axis.cap),
      h("progress", { value: Math.min(100, axis.pct), max: 100 }))),
    ...(key.cooling_models ?? []).map(item => sub(item.model + " · пауза до " + stamp(item.until))),
    box("row wrap",
      button("Изменить", () => modal(key.label, keyForm(catalogue, key, refresh)), "plain", "edit"),
      probe, button("Удалить ключ", () => modal("Удалить ключ", form("Удалить ключ", async close => {
        await api(path + "/delete", {});
        if (close()) toast("Ключ удалён");
        await refresh();
      }, sub(key.label + " · " + providerName(key.provider)))), "plain danger")), result, entitled));
}

function poolTable(title, columns, rows) {
  for (const row of rows) {
    if (row.cells.length !== columns.length) continue;
    columns.forEach((name, i) => { row.cells[i].dataset.label = name; });
  }
  return h("div", { class: "bp-scroll", tabIndex: 0, role: "region", "aria-label": title },
    h("table", { class: "bp-table", "aria-label": title },
      h("thead", {}, h("tr", {}, ...columns.map((name, i) =>
        h("th", { scope: "col", class: i === 0 ? "bp-first" : "" }, name)))),
      h("tbody", {}, ...rows)));
}

function poolRow(...cells) {
  return h("tr", {}, h("th", { scope: "row", class: "bp-first" }, cells[0]),
    ...cells.slice(1).map(cell => h("td", {}, cell)));
}

function keyUsage(key) {
  return box("bp-lines",
    h("span", {}, number(key.daily_used), " запросов"),
    h("span", {}, money(key.daily_cost_used_usd), key.daily_cost_cap_usd == null ?
      "" : " / " + money(key.daily_cost_cap_usd)),
    ...(key.axes ?? []).map(axis => h("small", {},
      axis.name, " · ", number(axis.used), " / ", number(axis.cap),
      h("progress", { value: Math.min(100, axis.pct), max: 100, "aria-label": axis.name }))));
}

function keyRow(key, openKey) {
  return poolRow(button(key.label, () => openKey(key), "bp-link", "next"),
    box("bp-lines", keyTier(key.tier), key.is_reserve && sub("Резерв"),
      key.account_id && sub(key.account_id)),
    box("bp-lines", span(keyStatus(key), "tag"),
      key.cooldown_until && sub("До " + stamp(key.cooldown_until)),
      ...(key.cooling_models ?? []).map(item => sub(item.model + " · до " + stamp(item.until))),
      ...(key.scopes ?? []).map(scope => sub(scope.replace(/^llm:/, "")))),
    box("bp-lines", stamp(key.last_used_at),
      sub(number(key.calls) + " / " + number(key.errs))),
    keyUsage(key));
}

function modelPrice(model) {
  if (model.free) return "Бесплатно";
  if (model.per_minute != null) return money(model.per_minute) + " / мин";
  if (model.per_kchar != null) return money(model.per_kchar) + " / 1 тыс. знаков";
  if (model.price_in == null && model.price_out == null) return "—";
  return box("bp-lines", span(money(model.price_in) + " / " + money(model.price_out)),
    sub("За 1 млн токенов вх. / исх."));
}

function modelRow(model) {
  return poolRow(h("code", {}, model.id),
    box("bp-lines", (model.caps ?? []).map(capName).join(", "),
      model.pin_only ? sub("Явный выбор") : model.rotation ? sub("Ротация") :
        !model.routed && sub("Вне маршрута"),
      model.cooling_keys > 0 && sub("Ключей на паузе: " + number(model.cooling_keys))),
    modelPrice(model), model.p50 == null ? "—" : number(model.p50) + " мс",
    box("bp-lines", span(model.success == null ? "—" : number(model.success) + " %"),
      sub(number(model.calls) + " вызовов")));
}

const goWindowNames = { "5h": "5 часов", week: "Неделя", month: "Месяц" };
const goWindowStates = {
  unavailable: "Нет актуального статуса", stale: "Устарело", available: "Доступно", limited: "Лимит исчерпан",
};
const recordedNumber = value => value == null ? "Нет данных" : number(value);
const recordedMoney = value => value == null ? "Нет данных" : money(value);

function openCodePanel(data, selectedPeriod) {
  const periods = data.periods ?? [];
  const usage = box("stack");
  const period = select(periods.map(item => [String(item.hours), item.hours === 24 ? "24 часа" : "7 дней"]));
  if (periods.some(item => String(item.hours) === selectedPeriod)) period.value = selectedPeriod;
  function showUsage() {
    const chosen = periods.find(item => String(item.hours) === period.value);
    const rows = (chosen?.models ?? []).map(item => poolRow(
      item.model ? h("code", {}, item.model) : "Модель не подтверждена",
      number(item.runs), recordedNumber(item.calls), recordedNumber(item.input_tokens),
      recordedNumber(item.output_tokens), recordedNumber(item.cache_read_tokens),
      recordedNumber(item.cache_write_tokens),
      number(item.runs_with_usage) + " из " + number(item.runs)));
    usage.replaceChildren(rows.length ? poolTable("OpenCode Go · журнал Брокера",
      ["Фактическая модель", "Запуски", "Вызовы модели", "Входные", "Выходные",
        "Из кэша", "В кэш", "Запуски с журналом"], rows) : empty("За этот период в журнале нет завершённых запусков."));
  }
  period.onchange = showUsage;
  showUsage();
  return h("section", { class: "bp-detail stack", "aria-label": "Подписка OpenCode Go" },
    box("row between wrap", h("h2", {}, "OpenCode Go"), sub("Источник квоты · OpenCode Go")),
    data.refresh_failed && h("p", { role: "status", class: "muted" },
      "Не удалось обновить квоту. Показаны последние данные."),
    sub(data.last_success_at ? "Последнее успешное чтение · " + stamp(data.last_success_at) : "Данные квоты недоступны"),
    box("row wrap", ...(data.windows ?? []).map(window => box("bp-lines",
      h("strong", {}, goWindowNames[window.window] ?? window.window),
      sub(goWindowStates[window.state] ?? goWindowStates.unavailable),
      window.percent_used != null && h("progress", { value: window.percent_used, max: 100,
        "aria-label": "Использовано за период «" + (goWindowNames[window.window] ?? window.window) + "»" }),
      window.percent_used != null && sub("Использовано " + number(window.percent_used) + " % · осталось " +
        number(window.percent_remaining) + " %"),
      window.resets_at && sub("Сброс · " + stamp(window.resets_at))))),
    box("row wrap", h("span", {}, "Подписка · " + recordedMoney(data.subscription_cost_usd)),
      h("span", {}, "Доплата · " + recordedMoney(data.overage_cost_usd)),
      h("span", {}, "Расчётная стоимость токенов · " + recordedMoney(data.estimated_token_cost_usd))),
    label("Период журнала", period), usage,
    sub("Журнал Брокера показывает только сохранённые запуски. Если часть показаний отсутствует, общий итог не выводится."));
}

export function brokerProviders(root, ctx) {
  let revision = 0;
  let subscriptionSnapshot, currentSubscription;
  let catalogue = null, archived = new Set();
  let requested = ctx?.params?.addKey ? ctx.params.provider : null;
  let listed = [], selected = null, selectedTab = null, archiveOpen = false;
  const search = input("Провайдер, ключ или модель", { type: "search", oninput: () => render() });
  const capability = select([["", "Все"]]);
  capability.onchange = () => render();
  const live = h("input", { type: "checkbox", onchange: () => render() });
  const filters = box("bp-filters", label("Поиск", search), label("Возможность", capability),
    h("label", { class: "row start" }, live, "Только с живыми ключами"));
  const list = box("stack");
  const subscription = box("stack");
  const add = button("Добавить ключ", null, "plain", "plus");
  add.disabled = true;
  root.replaceChildren(box("br bp-pool pad stack", box("row between wrap", h("h1", {}, "Провайдеры"),
    box("row wrap", add, tool("Обновить", "refresh", () => load()))), subscription, filters, list));

  function openKeyForm(provider) {
    const choices = catalogue.filter(row => !archived.has(row.provider) || row.provider === provider);
    modal(provider ? "Добавить ключ · " + providerName(provider) : "Добавить ключ",
      keyForm(choices, null, load, provider));
  }

  function openRequested() {
    if (!requested || !catalogue || !root.closest(".win.front:not([hidden])") || root.closest("[hidden]")) return;
    const provider = requested;
    requested = null;
    if (catalogue.some(row => row.provider === provider)) openKeyForm(provider);
    else toast("Брокер пока не принимает ключи " + providerName(provider));
  }

  function providerDetails(row) {
    const viewingKeys = (selectedTab ?? (row.keys.length ? "keys" : "models")) === "keys";
    const cap = capability.value;
    const models = row.models.filter(model => !cap || model.caps?.includes(cap));
    const detail = viewingKeys ?
      (row.keys.length ? poolTable("Ключи " + providerName(row.provider),
        ["Ключ", "Тариф", "Статус и доступ", "Использование · вызовы / ошибки за 24 ч", "Квоты · сегодня, UTC"],
        row.keys.map(key => keyRow(key, item => keyDetails(catalogue, item, load)))) : empty("Ключей пока нет.")) :
      (models.length ? poolTable("Модели " + providerName(row.provider),
        ["Модель", "Возможности", "Цена", "p50 · 7 дней", "Успех · 7 дней"],
        models.map(modelRow)) : empty("Моделей по этому фильтру нет."));
    return box("bp-detail stack",
      box("row between wrap", tabs([["keys", "Ключи"], ["models", "Модели"]],
        viewingKeys ? "keys" : "models", value => {
          selectedTab = value;
          renderAndFocus(".bp-detail button[aria-pressed=true]");
        }),
        catalogue.some(item => item.provider === row.provider) && button("Добавить ключ",
          () => openKeyForm(row.provider), "plain", "plus")), detail);
  }

  function renderAndFocus(selector, provider) {
    render();
    const control = provider ? [...list.querySelectorAll("[data-pool-provider]")]
      .find(item => item.dataset.poolProvider === provider) : list.querySelector(selector);
    control?.focus({ preventScroll: true });
  }

  function providerTable(title, rows) {
    return poolTable(title, ["Провайдер", "Ключи", "Вызовы / ошибки · 1 ч", "Модели"], rows.flatMap(row => {
      const active = selected === row.provider;
      const toggle = button(providerName(row.provider), () => {
        selected = active ? null : row.provider;
        selectedTab = null;
        renderAndFocus(null, row.provider);
      }, "bp-link", active ? "down" : "next");
      toggle.setAttribute("aria-expanded", String(active));
      toggle.dataset.poolProvider = row.provider;
      const health = [["Пауза", row.cooling], ["Ошибки", row.dead], ["Выключено", row.disabled]]
        .filter(([, count]) => count > 0).map(([caption, count]) => caption + ": " + number(count));
      const summary = poolRow(box("bp-lines", toggle,
        row.routing_status === "credential_only" ? sub("Только ключи") :
          row.paid == null && !row.default_tier ? null : sub(keyTier(row.paid ? "paid" : row.default_tier ?? "free"))),
        box("bp-lines", row.total ? number(row.alive) + " из " + number(row.total) + " работают" : "Без ключей",
          health.length ? sub(health.join(" · ")) : null),
        number(row.calls_1h) + " / " + number(row.errs_1h), number(row.models.length));
      return active ? [summary, h("tr", { class: "bp-expanded" },
        h("td", { colSpan: 4 }, providerDetails(row)))] : [summary];
    }));
  }

  function render() {
    if (!catalogue) return;
    const query = normalize(search.value.trim());
    const cap = capability.value;
    const matching = listed.filter(row => (!live.checked || row.alive > 0) &&
      (!cap || row.capabilities.includes(cap)) &&
      (!query || [row.provider, providerName(row.provider), ...row.keys.map(key => key.label),
        ...row.models.map(model => model.id)].some(value => normalize(value).includes(query))));
    const visible = matching.filter(row => !archived.has(row.provider));
    const history = matching.filter(row => archived.has(row.provider));
    const archive = history.length > 0 && h("details", { class: "broker-provider-archive", open: archiveOpen || !!query,
      ontoggle: event => {
        if (!query && event.currentTarget.isConnected) archiveOpen = event.currentTarget.open;
      } },
      h("summary", {}, "Архив провайдеров · " + history.length),
      providerTable("Архив провайдеров", history));
    list.replaceChildren(visible.length ? providerTable("Провайдеры", visible) :
      empty("По этим фильтрам нет действующих провайдеров."), ...(archive ? [archive] : []));
  }

  function showSubscription(data) {
    const snapshot = JSON.stringify(data);
    if (snapshot === subscriptionSnapshot) return;
    subscriptionSnapshot = snapshot;
    currentSubscription = data;
    const period = subscription.querySelector("select")?.value;
    subscription.replaceChildren(...(data ? [openCodePanel(data, period)] : []));
  }

  function markSubscriptionStale() {
    if (!currentSubscription || currentSubscription.refresh_failed) return;
    showSubscription({ ...currentSubscription, refresh_failed: true,
      windows: (currentSubscription.windows ?? []).map(window => window.percent_used == null
        ? window : { ...window, state: "stale" }) });
  }

  async function load() {
    const current = ++revision;
    add.disabled = true;
    list.replaceChildren(sub("Загрузка…"));
    try {
      const { catalogue: models, providers, opencode_go } = await api(base + "providers");
      if (current !== revision) return;
      showSubscription(opencode_go);
      const installed = new Map(providers.map(row => [row.provider, row]));
      catalogue = models.map(row => ({ ...row, default_tier: row.default_tier ??
        (installed.get(row.provider)?.paid ? "paid" : "free") }));
      archived = new Set(providers.filter(row => row.keys.length && row.keys.every(key => key.is_active === false))
        .map(row => row.provider));
      add.onclick = () => openKeyForm();
      add.disabled = !catalogue.some(row => !archived.has(row.provider));
      const known = new Map(catalogue.map(row => [row.provider, row]));
      listed = [...new Set([...installed.keys(), ...known.keys()])].map(provider => {
        const info = installed.get(provider);
        const config = known.get(provider);
        const models = info?.models ?? Object.entries(config?.models ?? {}).map(([cap, id]) => ({ id, caps: [cap] }));
        const caps = [...new Set([...(config?.capabilities ?? []), ...models.flatMap(model => model.caps ?? []),
          ...(info?.keys ?? []).flatMap(key => (key.scopes ?? []).map(scope => scope.replace(/^llm:/, "")))])];
        return { provider, keys: [], alive: 0, total: 0, ...info, models, capabilities: caps,
          default_tier: config?.default_tier, routing_status: config?.routing_status };
      });
      const last = capability.value;
      const options = [...new Set(listed.flatMap(row => row.capabilities))]
        .sort((a, b) => capName(a).localeCompare(capName(b), "ru"));
      capability.replaceChildren(h("option", { value: "" }, "Все"),
        ...options.map(id => h("option", { value: id }, capName(id))));
      capability.value = options.includes(last) ? last : "";
      render();
      openRequested();
    } catch (err) {
      if (current !== revision) return;
      markSubscriptionStale();
      list.replaceChildren(errorPanel(err, load));
    }
  }

  async function refreshSubscription() {
    const current = revision;
    try {
      const { opencode_go } = await api(base + "providers");
      if (root.isConnected && current === revision) showSubscription(opencode_go);
    } catch {
      if (root.isConnected && current === revision) markSubscriptionStale();
    }
  }

  function dispose() {
    clearInterval(timer);
    ++revision;
  }

  const timer = setInterval(() => {
    if (!root.isConnected) dispose();
    else if (!document.hidden && root.closest(".win.front:not([hidden])") && root.getClientRects().length) {
      void refreshSubscription();
    }
  }, 300_000);
  load();
  return {
    dispose,
    refresh: ({ keepInput } = {}) => { if (!keepInput) return load(); },
    aim: ({ provider, addKey } = {}) => {
      if (addKey && provider) {
        requested = provider;
        openRequested();
      }
    },
  };
}
