/** Дежурные компьютеров: метка сессии, к которой идут остальные сессии этого компьютера. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { when } from "../format.js";
import { button, input, label, sub, toast } from "../kit.js";

const state = item => !item.heard_at ? "Ещё не входил, выдачу ведёт серверный PM"
  : item.silent ? "Молчит с " + when(item.heard_at) + ", выдачу ведёт серверный PM" : "На связи";

// Блок открыт сразу на двух экранах, а id подсказок на странице один.
let shown = 0;

export function machineLeads() {
  const own = ++shown;
  const list = h("div", {class:"stack"}, sub("Загружаем…"));
  const root = h("section", {class:"stack ag-leads", "data-key":"machine-leads"},
    h("h2", {}, "Дежурные компьютеров"),
    sub("Новая сессия узнаёт дежурного при входе в Офис. Если он молчит больше 10 минут, работу раздаёт серверный PM."), list);

  function row(item) {
    const options = "lead-" + own + "-" + item.computer;
    const field = input("Метка сессии", {value:item.session, required:true, maxlength:128, autocomplete:"off"});
    field.setAttribute("list", options);  // свойство list только для чтения
    const error = h("p", {class:"error", role:"alert"});
    const save = h("button", {type:"submit", class:"plain"}, "Сохранить");
    return h("form", {class:"row wrap", "data-computer":item.computer, onsubmit:async event => {
      event.preventDefault();
      save.disabled = true;
      error.textContent = "";
      try {
        const {items} = await api.setMachineLead(item.computer, field.value.trim());
        event.target.replaceWith(row(items.find(({computer}) => computer === item.computer)));
        toast("Дежурный сохранён");
      } catch (failure) {
        error.textContent = failure.message;
        save.disabled = false;
      }
    }}, label(item.title, field, state(item)),
    h("datalist", {id:options}, ...item.sessions.map(value => h("option", {value}))), save, error);
  }

  async function load() {
    try {
      const {items} = await api.machineLeads();
      list.replaceChildren(...items.map(row));
    } catch (failure) {
      list.replaceChildren(h("p", {class:"error"}, failure.message), button("Повторить", load, "plain", "refresh"));
    }
  }
  void load();
  return root;
}
