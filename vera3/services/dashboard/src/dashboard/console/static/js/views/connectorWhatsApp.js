import { api } from "../api.js";
import { h } from "../dom.js";
import { deviceInfo } from "./connectorDevices.js";

const note = text => h("p", {class:"muted"}, text);
const REFUSED_HINT = "Вера не приняла эти сообщения. Они сохранены в приёмнике и сами не повторяются.";

/** Число сообщений, которые Вера отказалась принять. Пусто, пока таких нет. */
export function refusedNote(s) {
  return s.rejected > 0 ? h("p", {class:"muted", title:REFUSED_HINT}, "Не принято: " + s.rejected) : null;
}

// Render the ephemeral matrix locally under the existing self-only content policy.
function paint({size, pixels}) {
  const width = (size + 8) * 5;
  const canvas = h("canvas", {width, height:width, role:"img", "aria-label":"QR-код для WhatsApp"});
  const ctx = canvas.getContext("2d"), data = atob(pixels);
  ctx.fillStyle = "#fff";
  ctx.fillRect(0, 0, width, width);
  ctx.fillStyle = "#000";
  for (let i = 0; i < data.length; i++) {
    if (data.charCodeAt(i)) ctx.fillRect(20 + (i % size) * 5, 20 + Math.floor(i / size) * 5, 5, 5);
  }
  return canvas;
}

export function whatsappAccounts(row, view, states) {
  const button = (text, onclick, cls = "") => h("button", {type:"button", class:cls, onclick}, text);
  const edit = account => view.edit("whatsapp", {key:"whatsapp", account});
  const items = row.accounts.map(account => {
    const {name, state, linked, id, revision} = account;
    const info = deviceInfo({...account, key:"whatsapp"});
    info.classList.add("wa-account");
    const detail = info.querySelector("summary");
    const text = account.delivery_error ? "Доставка задерживается" :
      state === "duplicate" ? "Проверьте аккаунт" : states[state] || states.unknown;
    detail.replaceChildren(h("span", {}, name), h("span", {}, text),
      ...(account.rejected > 0 ? [h("span", {title:REFUSED_HINT}, "Не принято: " + account.rejected)] : []));
    info.dataset.tone = state === "connected" && !account.delivery_error ? "ok" : "off";
    if (!linked && row.accounts.length > 1) {
      info.append(button(state === "pairing" ? "Продолжить привязку" : "Подключить WhatsApp", () => edit(account)));
    } else if (revision) {
      const stop = button("Отключить", confirmStop, "danger");
      const question = h("div", {class:"connector-confirm", hidden:true});
      function confirmStop() {
        stop.hidden = true;
        question.hidden = false;
        const cancel = button("Отмена", () => { question.hidden = true; stop.hidden = false; });
        const yes = button("Подтвердить отключение", async () => {
          if (view.busy) return;
          view.busy = cancel.disabled = yes.disabled = true;
          try {
            const result = await api.whatsapp("revoke", {id, revision});
            view.saved("whatsapp", "Аккаунт «" + name + "» отключён. История сохранена." +
              (result.check_phone ? " Проверьте связанные устройства на телефоне и завершите сеанс." : ""));
          } catch {
            view.saved("whatsapp", "Не удалось подтвердить отключение. Проверьте статус аккаунта.");
          }
        }, "danger");
        question.replaceChildren(h("strong", {}, "Отключить «" + name + "»?"),
          note("История останется в Вере. Другие аккаунты продолжат работать."),
          h("div", {class:"connector-line"}, cancel, yes));
        cancel.focus();
      }
      info.append(stop, question);
    }
    return info;
  });
  const first = row.accounts.length === 1 && !row.accounts[0].linked ? row.accounts[0] : null;
  const add = first ? button("Подключить WhatsApp", () => edit(first), "primary") :
    button("Добавить ещё WhatsApp", () => edit(null), "primary");
  const refresh = button("Проверить статус", () => view.check("whatsapp"));
  return [note("Откройте аккаунт, чтобы проверить синхронизацию или изменить подключение."),
    ...items, h("div", {class:"connector-line"}, add, refresh)];
}

export function whatsappForm(view) {
  const account = view.editing.row.account;
  const adding = account === null;
  const name = h("input", {maxLength:40, autocomplete:"off", placeholder:"Например, Рабочий"});
  const target = adding ? {id:crypto.randomUUID().replaceAll("-", "").slice(0, 16)} : account ? {id:account.id} : {};
  let running = false, timer, deadline;
  const status = h("p", {role:"status"}), holder = h("div", {class:"wa-code"});
  name.oninput = () => { status.textContent = ""; };
  const start = h("button", {type:"button", class:"primary", onclick:() => request("start")}, "Показать QR-код");
  const cancel = h("button", {type:"button", onclick:close}, "Назад");
  const form = h("section", {class:"connector-confirm connector-form"},
    h("h2", {}, adding ? "Добавить ещё WhatsApp" : account ? "WhatsApp · " + account.name : "WhatsApp на сервере"),
    adding && h("label", {}, "Имя аккаунта", name),
    adding && note("Имя появится во входящих. Не указывайте номер телефона."),
    h("p", {}, "После сканирования Вера сможет читать и анализировать личные и групповые чаты, ваши ответы, доступную историю и вложения. Полнота истории зависит от WhatsApp."),
    note("Подключение через неофициальный клиент Baileys. Сообщения от вашего имени не отправляются."),
    note("На телефоне откройте WhatsApp → Связанные устройства → Привязка устройства. Отсканируйте код с другого экрана. Не пересылайте его."),
    holder, status, h("div", {class:"connector-line"}, cancel, start));

  function finish(text) {
    clearTimeout(timer);
    clearTimeout(deadline);
    holder.replaceChildren();
    form.classList.remove("wa-scanning");
    status.textContent = text;
    running = false;
    name.disabled = false;
    start.hidden = false;
    cancel.textContent = "Назад";
  }
  async function close() {
    const cancelAttempt = running;
    finish("");
    if (cancelAttempt) {
      cancel.disabled = start.disabled = true;
      await api.whatsapp("cancel", target).catch(() => {});
      if (!form.isConnected) return;
    }
    view.edit(null);
    view.check("whatsapp");
  }
  async function request(action) {
    if (!form.isConnected || (action === "start" && running)) return;
    if (action === "start") {
      if (adding && !/^[\p{L}\p{M}\p{N} ._-]{1,40}$/u.test(name.value.trim())) {
        status.textContent = "Введите имя. Допустимы буквы, цифры, пробелы, точки, дефисы и подчёркивания.";
        name.focus();
        return;
      }
      name.disabled = true;
      form.classList.add("wa-scanning");
      running = true;
      start.hidden = true;
      cancel.textContent = "Отменить";
      status.textContent = "Ожидаем код от WhatsApp…";
      deadline = setTimeout(() => finish("Срок кода истёк. Запросите новый."), 120000);
    }
    try {
      const data = await api.whatsapp(action, adding && action === "start"
        ? {...target, name:name.value.trim()} : target);
      if (!form.isConnected || !running) return;
      if (data.linked || data.state === "connected") {
        finish("Устройство привязано. Проверьте состояние синхронизации.");
        start.hidden = true;
        name.disabled = true;
        return;
      }
      if (data.state === "duplicate") return finish("Выберите другой аккаунт. Этот номер уже привязан или не совпадает с выбранным аккаунтом.");
      if (data.state === "name_taken") return finish("Такое имя уже есть. Выберите другое или откройте нужный аккаунт в списке.");
      if (data.state === "busy") return finish("Привязка открыта в другом сеансе. Дождитесь окончания срока кода.");
      if (!data.remaining) return finish("Срок кода истёк. Запросите новый.");
      holder.replaceChildren(...(data.image ? [paint(data.image)] : []));
      status.textContent = data.image ? "Отсканируйте код в WhatsApp. Осталось " +
        data.remaining + " с." : "Ожидаем код от WhatsApp…";
      timer = setTimeout(() => request("poll"), 2000);
    } catch {
      if (form.isConnected && running) finish("Нет связи с приёмником. Проверьте статус и повторите попытку.");
    }
  }
  return form;
}
