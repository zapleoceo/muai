import { api } from "../api.js";
import { connectorLabel, connectorStatus } from "../connector-states.js";
import { box, button, h } from "../kit.js";
import { accountItem } from "./connectorAccounts.js";
import { deviceFacts } from "./connectorDevices.js";
import { note } from "./connectorRow.js";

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

export function whatsappAccounts(row, view) {
  const edit = (text, account, cls = "plain") => button(text, () => view.edit("whatsapp", {key:"whatsapp", account}), cls);
  const items = row.accounts.map(account => {
    const {name, state, linked, id, revision} = account;
    const text = account.delivery_error ? "Доставка задерживается" : state === "duplicate" ? "Проверьте аккаунт" : connectorLabel(state);
    return accountItem({id, name, status:account.delivery_error ? "down" : connectorStatus(state), text,
      facts:deviceFacts({...account, key:"whatsapp"}), extra:[refusedNote(account), !linked && row.accounts.length > 1 &&
        edit(state === "pairing" ? "Продолжить привязку" : "Подключить WhatsApp", account)]},
    (linked || row.accounts.length === 1) && revision && {key:"whatsapp", title:"Отключить «" + name + "»?",
      text:"История останется в Вере. Другие аккаунты продолжат работать.",
      run:() => api.whatsapp("revoke", {id, revision}).then(result => "Аккаунт «" + name + "» отключён. История сохранена." +
        (result.check_phone ? " Проверьте связанные устройства на телефоне и завершите сеанс." : ""),
      () => "Не удалось подтвердить отключение. Проверьте статус аккаунта.")}, view);
  });
  const only = row.accounts.length === 1 && !row.accounts[0].linked;
  return {body:items, actions:[only ? edit("Подключить WhatsApp", row.accounts[0], "primary") : edit("Добавить ещё WhatsApp", null)]};
}

export function whatsappForm(view) {
  const account = view.editing.row.account;
  const adding = account === null;
  const name = h("input", {maxLength:40, autocomplete:"off", placeholder:"Например, Рабочий"});
  const target = adding ? {id:crypto.randomUUID().replaceAll("-", "").slice(0, 16)} : account ? {id:account.id} : {};
  let running = false, timer, deadline;
  const status = h("p", {role:"status"}), holder = h("div", {class:"wa-code"});
  name.oninput = () => { status.textContent = ""; };
  const start = button("Показать QR-код", () => request("start"), "primary");
  const cancel = button("Назад", close, "plain");
  const form = h("section", {class:"connector-form"},
    h("h3", {}, adding ? "Добавить ещё WhatsApp" : account ? "WhatsApp · " + account.name : "WhatsApp на сервере"),
    adding && h("label", {}, "Имя аккаунта", name),
    adding && note("Имя появится во входящих. Не указывайте номер телефона."),
    h("p", {}, "После сканирования Вера сможет читать и анализировать личные и групповые чаты, ваши ответы, доступную историю и вложения. Полнота истории зависит от WhatsApp."),
    note("Подключение через неофициальный клиент Baileys. Сообщения от вашего имени не отправляются."),
    note("На телефоне откройте WhatsApp → Связанные устройства → Привязка устройства. Отсканируйте код с другого экрана. Не пересылайте его."),
    holder, status, box("toolbar", start, cancel));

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
  /** Карточку закрыли крестиком: код больше некому показать, привязку отменяем. */
  function gone() {
    if (form.isConnected) return false;
    if (running) api.whatsapp("cancel", target).catch(() => {});
    running = false;
    return true;
  }
  async function request(action) {
    if (gone() || (action === "start" && running)) return;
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
      if (gone() || !running) return;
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
