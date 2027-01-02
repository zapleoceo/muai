/** Дополнительные сессии для личных карточек и срок уведомления владельца. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { button, input, label, sub, toast } from "../kit.js";

const DAY_MINUTES = 1440;
const names = text => text.split(",").map(name => name.trim()).filter(Boolean);

export function personalKeepers() {
  const root = h("section", {class:"stack ag-keepers", "data-key":"personal-keepers"});
  function editor(attrs, control, send, done, ...more) {
    const error = h("p", {class:"error", role:"alert"});
    const save = h("button", {type:"submit", class:"plain"}, "Сохранить");
    return h("form", {class:"row wrap", ...attrs, onsubmit:async event => {
      event.preventDefault();
      save.disabled = true;
      error.textContent = "";
      try {
        done(event.target, await send());
      } catch (failure) {
        error.textContent = failure.message;
        save.disabled = false;
      }
    }}, control, ...more, save, error);
  }

  const keepersBox = h("div", {class:"stack", "data-personal":""}, sub("Загружаем…"));
  root.append(h("h2", {}, "Личные карточки"), sub("Сначала их предлагают Claude Duet и DOT, затем другим свободным исполнителям. Здесь можно добавить другие сессии DOT."), keepersBox);

  function keepers(data) {
    const known = data.known.filter(name => !data.sessions.includes(name)).slice(0, 5);
    const field = input("Например, dot-main", {value:data.sessions.join(", "), autocomplete:"off"});
    const wait = h("input", {type:"number", value:data.minutes, min:1, max:DAY_MINUTES, step:1, required:true});
    keepersBox.replaceChildren(
      editor({"data-keepers":""}, label("Ещё сессии, через запятую", field,
        known.length ? "Недавно были: " + known.join(", ") : "Нужна точная метка сессии"),
      () => api.setPersonalKeepers(names(field.value)), (_, saved) => {
        keepers(saved);
        toast("Список сохранён");
      }),
      editor({"data-personal-wait":""}, label("Сообщить мне через, минут", wait,
        "Если карточку никто не взял, бот напишет одной строкой, с 8:00 до 22:00"),
      () => api.setPersonalWait(Number(wait.value)), (_, saved) => {
        keepers(saved);
        toast("Срок сохранён");
      }));
  }

  async function loadKeepers() {
    try {
      keepers(await api.personalKeepers());
    } catch (failure) {
      keepersBox.replaceChildren(h("p", {class:"error"}, failure.message), button("Повторить", loadKeepers, "plain", "refresh"));
    }
  }
  void loadKeepers();
  return root;
}
