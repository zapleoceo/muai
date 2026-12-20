/** A preview is bound to one recipient and used at most once. */
import { api } from "../api.js";
import { h } from "../dom.js";

const names = {
  tasks:"Задачи", events:"События", chats:"Чаты", contacts:"Контакты",
  accounts:"Аккаунты", documents:"Документы", rules:"Правила", aliases:"Синонимы",
  access:"Сохраняемые допуски и рабочие места", upstreams:"Источники Hub",
};
const field = (title, input) => h("label", {class:"pr-field"}, title, input);
const option = (value, label) => h("option", {value}, label);

export function projectAction(editor, projects, source, areas, done) {
  const status = h("div", {role:"status"});
  const cancel = h("button", {type:"button", class:"plain", onclick:() => done()}, "Отменить");
  const submit = h("button", {type:"submit", class:"primary"}, source ? "Предпросмотр" : "Создать");
  const form = h("form", {class:"pr-form pr-manage"});
  const preview = h("section", {class:"pr-preview"});
  let pending = false;
  async function run(action) {
    if (pending) return;
    pending = true;
    status.textContent = "Подождите…";
    form.inert = true;
    try {
      await action();
      status.textContent = "";
    } catch (err) {
      preview.replaceChildren();
      status.textContent = err.message;
    } finally {
      pending = form.inert = false;
    }
  }

  if (!source) {
    const label = h("input", {required:true, maxLength:80});
    const key = h("input", {required:true, maxLength:24, placeholder:"my_project",
      autocapitalize:"off", spellcheck:false});
    const area = h("select", {}, option("", "Выберите тип"),
      ...Object.entries(areas).map(([k, title]) => option(k, title)));
    area.required = true;
    form.append(h("h2", {}, "Новый проект"), field("Название", label), field("Ключ проекта", key),
      h("p", {class:"muted"}, "Начните со строчной латинской буквы. До 24 символов, можно добавить цифры, дефис и подчёркивание."),
      field("Тип проекта", area));
    form.onsubmit = event => {
      event.preventDefault();
      if (!label.value.trim() || !/^[a-z][a-z0-9_-]{0,23}$/.test(key.value.trim())) {
        status.textContent = "Проверьте название и ключ проекта.";
        return;
      }
      void run(async () => {
        const result = await api.createOfficeProject({
          key:key.value.trim(), label:label.value.trim(), area:area.value,
        });
        done(result.key, "Проект создан");
      });
    };
  } else {
    const target = h("select", {onchange:() => {
      preview.replaceChildren();
      status.textContent = "";
    }}, option("", "Без передачи, если нет связей"),
    ...projects.filter(p => p.key !== source.key).map(p =>
      option(p.key, p.label + " · " + areas[p.area] + " (" + p.key + ")")));
    form.append(h("h2", {}, "Удалить «" + source.label + "» из Пульта"),
      h("p", {}, "При объединении Пульт покажет текущие и будущие объекты у получателя. В исходных сервисах принадлежность объектов и права доступа сохранятся."),
      field("Передать в проект", target));
    form.onsubmit = event => {
      event.preventDefault();
      const request = {source:source.key, target:target.value || null};
      void run(async () => {
        preview.replaceChildren();
        const result = await api.previewOfficeTransfer(request);
        if (result.source !== source.key || result.target !== request.target ||
            !Array.isArray(result.blockers)) throw new Error("Не удалось проверить перенос.");
        const counts = Object.entries(result.counts).filter(([, count]) => count > 0);
        preview.append(counts.length ? h("dl", {}, ...counts.flatMap(([key, count]) =>
          [h("dt", {}, names[key] || key), h("dd", {}, String(count))])) : h("p", {}, "Нет связей"));
        if (result.blockers.length || !result.token) {
          preview.append(h("p", {role:"alert"}, result.blockers.join(" ") || "Удаление недоступно."));
          return;
        }
        const accept = h("input", {type:"checkbox", onchange:() => { commit.disabled = !accept.checked; }});
        const recipient = request.target ? target.selectedOptions[0].textContent : null;
        const commit = h("button", {type:"button", class:"plain pr-remove", disabled:true, onclick:() => {
          if (!accept.checked || request.target !== (target.value || null)) return;
          void run(async () => {
            preview.replaceChildren();
            await api.transferOfficeProject({...request, token:result.token});
            done(request.target, recipient ? "Проекты объединены" : "Проект удалён");
          });
        }}, recipient ? "Объединить и удалить" : "Удалить проект");
        preview.append(h("p", {class:"muted"}, recipient ?
          "Описание уйдёт в архив. Прежние ключи станут синонимами, правила останутся доступны по своим ключам. Настройки получателя сохранятся." :
          "Описание уйдёт в архив. Ключ проекта останется зарезервирован."),
        h("label", {class:"pr-confirm"}, accept, "Подтверждаю удаление «" + source.label + "»" +
          (recipient ? " и передачу в «" + recipient + "»" : "")), commit);
        preview.scrollIntoView({block:"nearest"});
      });
    };
  }
  form.append(h("div", {class:"pr-buttons"}, submit, cancel), status, preview);
  editor.replaceChildren(form);
  form.querySelector("input,select").focus();
}
