/** Брокер → «Мои модели»: подписи и формы. Ключи здесь не вводятся и не показываются. */
import { api, box, form, h, input, label, select, sub } from "../kit.js";
import { subscription as isSubscription } from "./broker-queue-calc.js";

export const base = "studio/broker/models";
const providerNames = { "claude-sub": "Claude по подписке", "codex-sub": "Codex по подписке",
  "opencode-sub": "OpenCode по подписке" };
export const providerName = name => providerNames[name] ?? name;

const usd = value => new Intl.NumberFormat("ru", { maximumFractionDigits: 6 }).format(value) + " $";

export function priceText(price = {}) {
  if (price.kind === "subscription") return "Входит в подписку";
  if (price.kind === "free") return "Бесплатно";
  if (price.usd_per_minute != null) return usd(price.usd_per_minute) + " за минуту";
  if (price.usd_per_kchar != null) return usd(price.usd_per_kchar) + " за 1 000 знаков";
  if (price.input_usd_per_mtok != null && price.output_usd_per_mtok != null) {
    return "Вход " + usd(price.input_usd_per_mtok) + " · выход " +
      usd(price.output_usd_per_mtok) + " за 1 млн токенов";
  }
  if (price.kind === "local") return "Локальный запуск";
  return "цена неизвестна";
}

const abilityNames = [["text", "Тексты"], ["vision", "Картинки"], ["tools", "Инструменты"],
  ["embeddings", "Векторы для поиска"]];

export function abilityList(abilities = {}) {
  const found = abilityNames.filter(([id]) => abilities[id]).map(([, title]) => title);
  if (abilities.context_tokens) {
    found.push("Память до " + new Intl.NumberFormat("ru").format(abilities.context_tokens) + " токенов");
  }
  return found;
}

const reasons = [
  [/^no working key for/, "Нет рабочего ключа этого провайдера."],
  [/^no key of .* has the scope/, "У ключей провайдера нет нужного разрешения."],
  [/is cooling down/, "Все ключи на паузе из-за лимита. Повторите позже."],
  [/^the price is unknown/, "Цена неизвестна, поэтому платный ключ не используется. Укажите цену."],
  [/^the saved key cannot be read/, "Сохранённый ключ не читается. Добавьте его заново."],
  [/^the subscription does not offer it now/, "Подписка сейчас не предлагает эту модель."],
  [/^the provider was changed/, "Адрес или ключ провайдера изменён. Проверьте модель ещё раз."],
];

export function checkText(probe = {}) {
  if (probe.status === "ok") return "Проверка пройдена";
  if (probe.status === "queued" || probe.status === "running") return "Идёт проверка…";
  if (probe.status !== "failed" && !probe.reason) return "Ещё не проверялась";
  const known = reasons.find(([pattern]) => pattern.test(probe.reason ?? ""));
  return "Проверка не пройдена. " +
    (known ? known[1] : probe.reason ? "Ответ: " + probe.reason : "Причина не названа.");
}

const check = (title, checked) => {
  const control = h("input", { type: "checkbox", checked });
  return [control, h("label", { class: "row" }, control, title)];
};
const amount = () => input("", { type: "number", min: 0, max: 100000, step: "any" });

/** Поля цены и возможностей; `read()` отдаёт то, что уходит Брокеру. */
function facts(model) {
  const abilities = model?.abilities ?? { text: true };
  const cost = [amount(), amount(), amount()];
  const marks = abilityNames.map(([id, title]) => [id, ...check(title, !!abilities[id])]);
  const context = input("", { type: "number", min: 256, max: 100000000, step: 1,
    value: abilities.context_tokens ?? "" });
  const priceBox = box("stack",
    h("b", {}, "Цена за 1 млн токенов, $ (необязательно)"),
    sub(model ? "Оставьте пустыми, чтобы не менять цену. 0 и 0 значит бесплатно." :
      "Можно оставить пустыми. 0 и 0 значит бесплатно."),
    label("Вход", cost[0]), label("Выход", cost[1]), label("Чтение из кэша", cost[2]));
  const node = box("stack", priceBox,
    h("b", {}, "Что умеет модель"), ...marks.map(([, , row]) => row),
    label("Размер памяти (контекст), токенов", context, "Можно оставить пустым."));
  function forProvider(name) {
    priceBox.hidden = isSubscription(name);
    for (const [id, control, row] of marks) {
      row.hidden = isSubscription(name) && (id === "tools" || id === "embeddings");
      if (row.hidden) control.checked = false;
    }
  }
  function read(name) {
    let priced = null;
    const [inp, out, cache] = cost.map(control => control.value);
    if (!isSubscription(name) && (inp || out || cache)) {
      if (!inp || !out) throw Error("Укажите обе цены: за вход и за выход.");
      priced = { input_usd_per_mtok: Number(inp), output_usd_per_mtok: Number(out) };
      if (cache) priced.cache_read_usd_per_mtok = Number(cache);
    }
    const chosen = Object.fromEntries(marks.map(([id, control]) => [id, control.checked]));
    chosen.context_tokens = context.value ? Number(context.value) : null;
    return { price: priced, abilities: chosen };
  }
  return { node, forProvider, read };
}

export function addModelForm(providers, done) {
  const provider = select(providers.map(p => [p.name, providerName(p.name)]));
  const name = input("", { required: true, minLength: 3, maxLength: 160, autocomplete: "off" });
  const fields = facts();
  provider.onchange = () => fields.forProvider(provider.value);
  fields.forProvider(provider.value);
  return form("Добавить и проверить", async close => {
    const body = { provider: provider.value, model: name.value.trim(), ...fields.read(provider.value) };
    const reply = await api(base, body);
    done(body, reply, close());
  }, label("Провайдер", provider),
  label("Название модели", name, "Точно так, как его пишет провайдер."),
  fields.node, sub("Проверка — один короткий настоящий запрос к модели."));
}

export function editModelForm(model, done) {
  const fields = facts(model);
  fields.forProvider(model.provider);
  const initial = JSON.stringify(fields.read(model.provider).abilities);
  return form("Сохранить", async close => {
    const { price, abilities } = fields.read(model.provider);
    const body = { id: model.id };
    if (price) body.price = price;
    if (JSON.stringify(abilities) !== initial) body.abilities = abilities;
    if (Object.keys(body).length === 1) throw Error("Вы ничего не изменили.");
    await api(base + "/edit", body);
    close();
    done();
  }, sub(model.id), fields.node);
}

export function addProviderForm(keys, done) {
  const name = input("", { required: true, pattern: "[a-z][a-z0-9\\-]{1,39}", autocomplete: "off" });
  const url = input("https://", { type: "url", required: true, maxLength: 300 });
  const key = select([["", "Выберите ключ"], ...keys]);
  key.required = true;
  const [trusted, row] = check("Я доверяю этому адресу", false);
  trusted.required = true;
  return form("Сохранить провайдера", async close => {
    if (!url.value.trim().startsWith("https://")) throw Error("Адрес должен начинаться с https://");
    await api(base + "/providers/" + encodeURIComponent(name.value.trim()),
      { base_url: url.value.trim(), key_id: Number(key.value) });
    close();
    done();
  }, label("Название", name, "Латинские строчные буквы, цифры и дефис."),
  label("Адрес (https)", url, "Адрес в формате OpenAI, обычно заканчивается на /v1."),
  label("Сохранённый ключ", key, "Новый ключ добавляется в разделе «Провайдеры»."),
  box("note bmm-warning", "Внимание: выбранный ключ будет отправляться на этот адрес при каждом " +
    "запросе. Владелец адреса сможет им пользоваться. Указывайте только адрес, которому доверяете. " +
    "Если изменить адрес или ключ, модели провайдера выключатся до новой проверки."),
  row);
}
