/** Вызовы Claude с сервера и подписка DOT. Адрес и ключ уходят только на сервер, обратно приходит лишь статус. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { when } from "../format.js";

function stateText(state) {
  if (state.source === "console") return `Включён, сохранён ${when(state.saved_at)}.`;
  if (state.source === "server") return "Включён настройкой сервера. Сохранённое здесь заменит её.";
  return "Не настроен.";
}

function field(label, type) {
  const input = h("input", { type, autocomplete: "off", spellcheck: false, required: true,
    maxLength: 500, "aria-label": label });
  return [input, h("label", { class: "field" }, h("span", { class: "faint" }, label), input)];
}

const ABOUT = {
  "duet-wake": ["Будильник Duet", "Когда DOT ждёт ответа", "Запускает чат Duet, когда DOT ждёт ответа. Ключ после сохранения не показывается."],
  "cloud-pickup": ["Облачный исполнитель Claude", "Карточки PM",
    "Запускает готовую карточку PM в Claude, когда на сервере её взять некому. Подходит любая подписка Claude: работа идёт от аккаунта, в котором создана задача. Ключ после сохранения не показывается."],
};

/** Сообщения Duet → DOT: только срок подписки, управлять здесь нечем. */
export function dotSubscription(changed) {
  const node = h("p", {}, "Проверяем подписку DOT…");
  let status = "checking", sub = "Подписка DOT";
  api.dotSubscription().then(({ expires_at }) => {
    [status, sub] = expires_at ? ["ok", `Подписка до ${when(expires_at)}`] : ["off", "Нет действующей подписки"];
    node.textContent = expires_at ? `Подписка DOT на сообщения действует до ${when(expires_at)}.`
      : "У DOT нет действующей подписки на сообщения.";
  }).catch(() => {
    [status, sub] = ["down", "Срок подписки неизвестен"];
    node.textContent = "Не удалось проверить срок подписки DOT.";
  }).finally(changed);
  return { row: () => ({ key: "duet-dot", title: "Сообщения Duet → DOT", sub, status, node:() => node}) };
}

export function duetWake(changed, cloud = false) {
  const key = cloud ? "cloud-pickup" : "duet-wake";
  const [title, sub, about] = ABOUT[key];
  const load = cloud ? api.cloudPickup : api.duetWake;
  const store = cloud ? api.cloudPickupSave : api.duetWakeSave;
  const probe = cloud ? api.cloudPickupCheck : api.duetWakeCheck;
  const state = h("p", { class: "muted" }, "Загружаем…");
  const [address, addressField] = field("Адрес вызова", "text");
  const [token, tokenField] = field("Ключ", "password");
  const save = h("button", { type: "submit", class: "primary" }, "Сохранить");
  const check = h("button", { type: "button", class: "plain", disabled: true }, "Проверить");
  const result = h("p", { "aria-live": "polite" });
  let connected = false, status = "checking";

  function show(next) {
    connected = next.connected;
    state.textContent = stateText(next);
    check.disabled = !connected;
    status = connected ? "ok" : "off";
    changed();
  }
  async function run(action) {
    save.disabled = check.disabled = true;
    result.className = "";
    result.textContent = "";
    try {
      result.textContent = await action();
    } catch (failure) {
      result.className = "error";
      result.textContent = failure.message;
    } finally {
      save.disabled = false;
      check.disabled = !connected;
    }
  }
  const form = h("form", { class: "connector-form" }, addressField, tokenField, h("div", { class: "toolbar" }, save, check));
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    const secret = token.value;
    token.value = "";
    run(async () => {
      show(await store(address.value, secret));
      address.value = "";
      return "Сохранено. Теперь нажми «Проверить».";
    });
  });
  check.addEventListener("click", () => run(async () => {
    await probe();
    return "Вызов принят. Посмотри, появился ли в Claude новый чат с текстом «проверка».";
  }));
  load().then(show).catch((failure) => {
    state.textContent = failure.message;
    status = "down";
    changed();
  });
  const node = h("div", { class: "stack", "data-section": key }, state, form, result, h("p", { class: "muted" }, about));
  return { row: () => ({ key, title, sub, status, node:() => node}) };
}
