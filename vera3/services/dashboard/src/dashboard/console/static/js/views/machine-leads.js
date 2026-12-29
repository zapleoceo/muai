/** Дежурные компьютеров: метка сессии, к которой идут остальные сессии этого компьютера, и порог молчания. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { when } from "../format.js";
import { button, input, label, sub, toast } from "../kit.js";

const DAY_MINUTES = 1440;
const state = item => !item.heard_at ? "Ещё не входил, выдачу ведёт серверный PM"
  : item.silent ? "Молчит с " + when(item.heard_at) + ", выдачу ведёт серверный PM" : "На связи";

// Блок открыт сразу на двух экранах, а id подсказок на странице один.
let shown = 0;

export function machineLeads() {
  const own = ++shown;
  const list = h("div", {class:"stack"}, sub("Загружаем…"));
  const root = h("section", {class:"stack ag-leads", "data-key":"machine-leads"},
    h("h2", {}, "Дежурные компьютеров"),
    sub("Новая сессия узнаёт дежурного при входе в Офис. Если он молчит дольше порога, работу раздаёт серверный PM."), list);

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

  function row(item) {
    const options = "lead-" + own + "-" + item.computer;
    const field = input("Метка сессии", {value:item.session, required:true, maxlength:128, autocomplete:"off"});
    field.setAttribute("list", options);  // свойство list только для чтения
    return editor({"data-computer":item.computer}, label(item.title, field, state(item)),
      () => api.setMachineLead(item.computer, field.value.trim()), (form, {items}) => {
        form.replaceWith(row(items.find(({computer}) => computer === item.computer)));
        toast("Дежурный сохранён");
      }, h("datalist", {id:options}, ...item.sessions.map(value => h("option", {value}))));
  }

  function silence(minutes) {
    const field = h("input", {type:"number", value:minutes, min:1, max:DAY_MINUTES, step:1, required:true});
    return editor({"data-silence":""}, label("Молчание, минут", field, "Один порог на все компьютеры"),
      () => api.setLeadSilence(Number(field.value)), (_, data) => {
        draw(data);  // от порога зависит, кто сейчас считается молчащим
        toast("Порог сохранён");
      });
  }

  const draw = data => list.replaceChildren(...data.items.map(row), silence(data.silent_minutes));

  async function load() {
    try {
      draw(await api.machineLeads());
    } catch (failure) {
      list.replaceChildren(h("p", {class:"error"}, failure.message), button("Повторить", load, "plain", "refresh"));
    }
  }
  void load();
  return root;
}
// проба замера, не сливать
