import { api, box, button, empty, errorPanel, form, h, input, label, modal, number,
  select, span, stamp, sub, toast, usd } from "../kit.js";

const base = "studio/broker/";
const providerName = name => ({ vivix: "VivixAI", elevenlabs: "ElevenLabs" })[name] ?? name;
const status = {
  alive: "Работает", cooling: "Пауза", dead: "Ошибка", disabled: "Выключен",
  ok: "Работает", inactive: "Выключен", exhausted: "Квота исчерпана",
  no_models: "У аккаунта нет доступных моделей", denied: "Недостаточно прав",
  cooldown: "Лимит запросов", neterr: "Нет соединения", unknown: "Ответ не распознан",
};
const tiers = [["free", "Бесплатный"], ["trial", "Пробный"], ["paid", "Платный"]];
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
    sub([providerName(key.provider), status[key.status] ?? key.status, key.account_id].filter(Boolean).join(" · ")),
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

export function brokerProviders(root, ctx) {
  let revision = 0;
  let catalogue = null, archived = new Set();
  let requested = ctx?.params?.addKey ? ctx.params.provider : null;
  const list = box("stack");
  const add = button("Добавить ключ", null, "plain", "plus");
  add.disabled = true;
  root.replaceChildren(box("br pad stack", box("row between wrap", h("h1", {}, "Провайдеры"),
    box("row wrap", add, button("Обновить", () => load(), "plain", "refresh"))), list));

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

  async function load() {
    const current = ++revision;
    add.disabled = true;
    list.replaceChildren(sub("Загрузка…"));
    try {
      const { catalogue: models, providers } = await api(base + "providers");
      if (current !== revision) return;
      const installed = new Map(providers.map(row => [row.provider, row]));
      catalogue = models.map(row => ({ ...row, default_tier: row.default_tier ??
        (installed.get(row.provider)?.paid ? "paid" : "free") }));
      archived = new Set(providers.filter(row => row.keys.length && row.keys.every(key => key.is_active === false))
        .map(row => row.provider));
      add.onclick = () => openKeyForm();
      add.disabled = !catalogue.some(row => !archived.has(row.provider));
      const listed = [...providers, ...catalogue.filter(row => !installed.has(row.provider))
        .map(row => ({ provider: row.provider, keys: [], alive: 0, total: 0 }))];
      const visible = listed.filter(row => !archived.has(row.provider));
      const card = provider => {
        const keys = provider.keys;
        const inactive = archived.has(provider.provider);
        return h("details", { class: "tile", open: (!inactive && visible.length === 1) || provider.provider === requested },
          h("summary", {}, h("b", {}, providerName(provider.provider)),
            span(inactive ? " · выключен" : keys.length ?
              " · " + number(provider.alive) + " из " + number(provider.total) + " ключей работают" : " · без ключей"),
            !inactive && provider.errs_1h > 0 && span(" · ошибок за час " + number(provider.errs_1h))),
          box("stack", ...(keys.length ? keys.map(key => h("button", {
            type: "button", class: "record", onclick: () => keyDetails(catalogue, key, load),
          }, h("b", {}, key.label), span(status[key.status] ?? key.status, "tag"),
          key.is_reserve && sub("Резерв"))) : [sub("Ключей нет.")]),
          catalogue.some(item => item.provider === provider.provider) && button("Добавить ключ",
            () => openKeyForm(provider.provider), "plain", "plus")));
      };
      const archive = archived.size ? [h("details", { class: "broker-provider-archive" },
        h("summary", {}, "Архив провайдеров · " + archived.size),
        box("stack", ...listed.filter(row => archived.has(row.provider)).map(card)))] : [];
      list.replaceChildren(...(visible.length ? visible.map(card) : [empty("Действующих провайдеров пока нет.")]), ...archive);
      openRequested();
    } catch (err) {
      if (current === revision) list.replaceChildren(errorPanel(err, load));
    }
  }
  load();
  return {
    refresh: ({ keepInput } = {}) => { if (!keepInput) return load(); },
    aim: ({ provider, addKey } = {}) => {
      if (addKey && provider) {
        requested = provider;
        openRequested();
      }
    },
  };
}
