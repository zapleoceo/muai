/** Broker provider keys: the secret is typed once, sent once and never shown again. */
import { api, box, button, h, icon, number, stamp, usd } from "../../studio/ui.js";

const base = "studio/broker/keys";
const tiers = [["paid", "Платный"], ["free", "Бесплатный"], ["trial", "Пробный"]];
const verdicts = {alive:"Ключ работает", cooldown:"Лимит запросов, ключ на паузе", dead:"Ключ отклонён",
  neterr:"Провайдер не ответил", skip:"Для провайдера нет проверки", unknown:"Ответ неясен"};
const money = v => v == null ? "без лимита" : usd(v);
const quotaFields = [["manual_req_limit", "Запросов"], ["manual_tok_limit", "Токенов всего"],
  ["manual_tok_in_limit", "Токенов на входе"], ["manual_tok_out_limit", "Токенов на выходе"]];

function health(k) {
  if (!k.is_active) return ["Выключен", ""];
  if (!k.is_alive) return ["Не работает", "pk-bad"];
  if (k.cooldown_until && new Date(k.cooldown_until + "Z") > new Date()) return ["Пауза", "pk-warn"];
  return ["Работает", "pk-ok"];
}

export function providerKeys(root) {
  let catalogue = [], keys = [], busy = false;
  const status = h("div", {class:"bl-status", role:"status", "aria-live":"polite"});
  const list = box("pk-list");
  const add = button("Добавить ключ", () => edit(null), "bl-save", "plus");
  const reload = button("Обновить", () => load(), "bl-reload", "refresh");
  const view = box("bl-content pk", box("bl-actions pk-head", add, reload), status, list);
  root.replaceChildren(view);

  function home() {
    list.before(status);
    root.replaceChildren(view);
  }
  function say(text, error=false) {
    status.textContent = text;
    status.classList.toggle("bl-error", error);
  }
  async function run(text, task) {
    if (busy) return;
    busy = true; add.disabled = reload.disabled = true; say(text);
    try { await task(); } catch (err) { say(err.message, true); }
    finally { busy = false; add.disabled = reload.disabled = false; }
  }
  function load(note="") {
    return run("Загружаем ключи…", async () => {
      [catalogue, keys] = await Promise.all([api(base + "/catalogue"), api(base)]);
      render();
      say(note || (keys.length ? "" : "Ключей пока нет"));
    });
  }
  function render() {
    const groups = new Map();
    keys.forEach(k => groups.set(k.provider, [...(groups.get(k.provider) || []), k]));
    list.replaceChildren(...[...groups].map(([provider, rows]) => box("pk-group",
      h("h3", {}, provider, h("small", {}, " · " + rows.length)),
      ...rows.map(card))));
  }
  function card(k) {
    const [state, cls] = health(k);
    const result = h("small", {class:"pk-result", role:"status"});
    return box("pk-card",
      box("bl-row", h("b", {}, k.label), h("span", {class:"pk-state " + cls}, state)),
      h("small", {}, [tiers.find(t => t[0] === k.tier)?.[1] || k.tier, k.scopes.join(", "),
        k.is_reserve ? "резерв" : null].filter(Boolean).join(" · ")),
      h("small", {}, "Сегодня " + usd(k.daily_cost_used_usd) + " из " + money(k.daily_cost_cap_usd) +
        " · месяц " + usd(k.monthly_cost_used_usd) + " из " + money(k.monthly_cost_cap_usd) +
        " · запросов сегодня " + number(k.daily_used)),
      h("small", {}, "Последний вызов " + stamp(k.last_used_at) + " · всего " + usd(k.total_cost_usd)),
      quotaFields.some(([n]) => k[n] != null) && h("small", {}, "Квоты на день: " + quotaFields
        .filter(([n]) => k[n] != null).map(([n, t]) => t.toLowerCase() + " " + number(k[n])).join(", ")),
      k.last_error && h("small", {class:"bl-error"}, k.last_error),
      result,
      box("bl-actions",
        button("Проверить", () => test(k, result), "", "check"),
        button(k.is_active ? "Выключить" : "Включить", () => change(k, {is_active: !k.is_active},
          k.is_active ? "Ключ выключен" : "Ключ включён"), "", "settings"),
        button("Изменить", () => edit(k), "", "edit"),
        button("Удалить", () => remove(k), "pk-danger", "close")));
  }
  function test(k, out) {
    return run("Проверяем " + k.label + "…", async () => {
      const r = await api(base + "/" + k.id + "/test", {});
      const bal = (r.balances || []).map(b => b.scope + ": " + number(b.available)).join(", ");
      out.textContent = [verdicts[r.verdict] || r.verdict, r.http_status ? "HTTP " + r.http_status : "",
        r.hint, bal && "баланс " + bal].filter(Boolean).join(" · ");
      out.className = "pk-result " + (r.verdict === "alive" ? "pk-ok" : "bl-error");
      say("");
    });
  }
  function change(k, fields, done) {
    return run("Сохраняем…", async () => {
      const saved = await api(base + "/" + k.id, {version:k.version, ...fields});
      keys = keys.map(x => x.id === saved.id ? saved : x);
      render(); say(done);
    });
  }
  function remove(k) {
    if (!window.confirm("Удалить ключ «" + k.label + "» (" + k.provider + ")? Восстановить его можно только повторным вводом.")) return;
    return run("Удаляем…", async () => {
      await api(base + "/" + k.id + "/delete", {version:k.version});
      keys = keys.filter(x => x.id !== k.id);
      render(); say("Ключ удалён");
    });
  }
  function edit(k) {
    const providers = catalogue.filter(p => !k || p.provider === k.provider);
    if (!providers.length) return say("Нет провайдеров для ключа. Обновите список.", true);
    const field = (title, el, help) => h("label", {}, title, el, help && h("small", {}, help));
    const provider = h("select", {disabled: !!k, onchange: () => scopesFor()},
      ...providers.map(p => h("option", {value:p.provider},
        p.provider + (p.paid ? " · платный" : "") + (p.routed ? "" : " · без маршрутизации"))));
    const label = h("input", {required:true, maxLength:100, value:k?.label || "", autocomplete:"off"});
    const token = h("input", {type:"password", autocomplete:"new-password", spellcheck:false,
      required:!k, minLength:8, maxLength:4096, placeholder: k ? "Оставьте пустым, чтобы не менять" : ""});
    const tier = h("select", {}, ...tiers.map(([v, t]) => h("option", {value:v}, t)));
    tier.value = k?.tier || "paid";
    const scopes = box("pk-scopes");
    const cap = (name) => h("input", {type:"number", min:"0", step:"any", inputMode:"decimal",
      placeholder:"Без лимита", value:k?.[name] ?? ""});
    const daily = cap("daily_cost_cap_usd"), monthly = cap("monthly_cost_cap_usd");
    // Manual daily quotas: when set they replace the limits the broker learned from the provider.
    const quotas = quotaFields.map(([name, title]) => [name, title, h("input", {type:"number", min:"1", step:"1",
      inputMode:"numeric", placeholder:"Как у провайдера", value:k?.[name] ?? ""})]);
    const account = h("input", {maxLength:64, value:k?.account_id || "", autocomplete:"off"});
    const reserve = h("input", {type:"checkbox", checked: !!k?.is_reserve});
    const note = h("small");
    function scopesFor() {
      const p = providers.find(x => x.provider === provider.value);
      const chosen = k ? k.scopes : p.scopes.slice(0, 1);
      scopes.replaceChildren(...p.scopes.map(s => h("label", {class:"pk-check"},
        h("input", {type:"checkbox", value:s, checked: chosen.includes(s)}), s)));
      account.closest("label").hidden = !p.needs_account_id && !k?.account_id;
      note.textContent = p.routed ? "Модели: " + (Object.values(p.models).join(", ") || "—")
        : "Ключ сохранится, но Брокер пока не направляет на этого провайдера запросы.";
    }
    const sheet = h("form", {class:"bl-sheet", onsubmit: e => { e.preventDefault(); submit(); }},
      h("h3", {}, k ? "Ключ " + k.label : "Новый ключ"),
      field("Провайдер", provider), note,
      field("Метка", label, "Например, имя аккаунта. Метка не должна повторяться у провайдера."),
      field(k ? "Новый секрет" : "Секрет ключа", token, "После сохранения секрет нигде не показывается."),
      field("Уровень", tier, "Платные полосы (речь, видео, изображения) берут только платные ключи."),
      h("label", {}, "Назначение", scopes),
      box("bl-fields", field("Лимит в день, $", daily), field("Лимит в месяц, $", monthly),
        field("Account ID", account)),
      h("label", {class:"pk-check"}, reserve, "Резервный ключ: берётся последним"),
      h("h3", {}, "Квоты на день"),
      h("small", {}, "Пустое поле — квота, которую сообщил провайдер. Заданное число её заменяет."),
      box("bl-fields pk-quotas", ...quotas.map(([, title, el]) => field(title, el))),
      box("bl-actions", h("button", {type:"submit", class:"bl-save"}, icon("check"), "Сохранить"),
        button("Отмена", () => { token.value = ""; home(); say(""); }, "")));
    root.replaceChildren(box("bl-content pk", sheet, status));
    scopesFor();
    say("");
    label.focus();

    function submit() {
      const num = el => el.value === "" ? null : el.valueAsNumber;
      const body = {label: label.value.trim(), tier: tier.value, is_reserve: reserve.checked,
        scopes: [...scopes.querySelectorAll("input:checked")].map(i => i.value),
        daily_cost_cap_usd: num(daily), monthly_cost_cap_usd: num(monthly),
        account_id: account.value.trim() || null,
        ...Object.fromEntries(quotas.map(([name, , el]) => [name, num(el)]))};
      if (!body.scopes.length) return say("Выберите хотя бы одно назначение.", true);
      if (token.value) body.token = token.value.trim();
      let path = base, payload = {provider: provider.value, ...body};
      if (k) {
        payload = {version: k.version};
        for (const [name, value] of Object.entries(body)) {
          if (JSON.stringify(value) !== JSON.stringify(k[name])) payload[name] = value;
        }
        if (Object.keys(payload).length === 1) return say("Изменений нет");
        if (["daily_cost_cap_usd", "monthly_cost_cap_usd"].some(n => n in payload && payload[n] === null)) {
          if (!window.confirm("Снять лимит стоимости с ключа?")) return;
          payload.confirm_clear = true;
        }
        path = base + "/" + k.id;
      }
      run("Сохраняем…", async () => {
        await api(path, payload);
        token.value = "";
        home();
        busy = false;
        await load(k ? "Ключ сохранён" : "Ключ добавлен. Нажмите «Проверить», чтобы убедиться, что он работает.");
      });
    }
  }
  load();
  return {refresh: ({keepInput} = {}) => {
    if (!keepInput && !busy && view.isConnected) return load();
  }};
}
