/** Облачные исполнители: по записи на подписку. Адрес и ключ уходят только на сервер. */
import { api } from "../api.js";
import { fill, h } from "../dom.js";
import { when } from "../format.js";
import { field } from "./duetWake.js";

const ABOUT = "Запускают готовую карточку PM в облаке, когда на сервере её взять некому: по одному запуску, "
  + "подписки по очереди. Работа идёт от аккаунта, в котором создана задача. Ключ после сохранения не показывается.";

export function cloudLaunchers(changed) {
  const state = h("p", { class: "muted" }, "Загружаем…"), list = h("ul", { class: "stack" });
  const [name, nameField] = field("Имя", "text");
  const kind = h("select", { "aria-label": "Вид" });
  const [address, addressField] = field("Адрес вызова", "text");
  const [token, tokenField] = field("Ключ", "password");
  const save = h("button", { type: "submit", class: "primary" }, "Сохранить");
  const result = h("p", { "aria-live": "polite" });
  let status = "checking", sub = "Карточки PM";
  name.maxLength = 40;

  async function run(control, action) {
    control.disabled = true;
    result.className = result.textContent = "";
    try {
      result.textContent = await action();
    } catch (failure) {
      result.className = "error";
      result.textContent = failure.message;
    } finally {
      control.disabled = false;
    }
  }
  function row(item, kinds) {
    const check = h("button", { type: "button", class: "plain", "aria-label": "Проверить: " + item.name }, "Проверить");
    const remove = h("button", { type: "button", class: "plain", "aria-label": "Убрать: " + item.name }, "Убрать");
    check.addEventListener("click", () => run(check, async () => {
      await api.cloudPickupCheck(item.name);
      return "Вызов принят. Посмотри, появилась ли в этом аккаунте новая сессия с текстом «проверка».";
    }));
    remove.addEventListener("click", () => run(remove, async () => {
      show(await api.cloudPickupRemove(item.name));
      return "Запись убрана.";
    }));
    return h("li", {}, h("b", {}, item.name), " ",
      h("span", { class: "faint" }, `${kinds[item.kind] || item.kind}, сохранён ${when(item.saved_at)}`),
      h("div", { class: "toolbar" }, check, remove));
  }
  function show({ launchers, kinds }) {
    const chosen = kind.value;
    fill(kind, ...Object.entries(kinds).map(([value, title]) => h("option", { value }, title)));
    if (kinds[chosen]) kind.value = chosen;
    fill(list, ...launchers.map(item => row(item, kinds)));
    state.hidden = Boolean(launchers.length);
    state.textContent = "Не настроены.";
    status = launchers.length ? "ok" : "off";
    sub = launchers.length ? launchers.map(item => item.name).join(", ") : "Карточки PM";
    changed();
  }
  const form = h("form", { class: "connector-form" }, h("h3", {}, "Добавить или заменить"), nameField,
    h("label", { class: "field" }, h("span", { class: "faint" }, "Вид"), kind),
    addressField, tokenField, h("div", { class: "toolbar" }, save));
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    const record = { name: name.value, kind: kind.value, address: address.value, token: token.value };
    token.value = "";
    run(save, async () => {
      show(await api.cloudPickupSave(record));
      form.reset();
      return "Сохранено. Теперь нажми «Проверить».";
    });
  });
  api.cloudPickup().then(show).catch((failure) => {
    state.textContent = failure.message;
    status = "down";
    changed();
  });
  const node = h("div", { class: "stack", "data-section": "cloud-pickup" }, state, list, form, result,
    h("p", { class: "muted" }, ABOUT));
  return { row: () => ({ key: "cloud-pickup", title: "Облачные исполнители", sub, status, node: () => node }) };
}
