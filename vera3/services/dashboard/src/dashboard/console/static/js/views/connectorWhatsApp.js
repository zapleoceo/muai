import { api } from "../api.js";
import { h } from "../dom.js";

const note = text => h("p", {class:"muted"}, text);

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

export function whatsappForm(view) {
  let running = false, timer, deadline;
  const status = h("p", {role:"status"}), holder = h("div", {class:"wa-code"});
  const start = h("button", {type:"button", class:"primary", onclick:() => request("start")}, "Показать QR-код");
  const cancel = h("button", {type:"button", onclick:close}, "Назад");
  const form = h("section", {class:"connector-confirm connector-form"},
    h("h2", {}, "WhatsApp на сервере"),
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
    start.hidden = false;
    cancel.textContent = "Назад";
  }
  function close() {
    if (running) api.whatsapp("cancel").catch(() => {});
    finish("");
    view.edit(null);
    view.check("whatsapp");
  }
  async function request(action) {
    if (!form.isConnected || (action === "start" && running)) return;
    if (action === "start") {
      form.classList.add("wa-scanning");
      running = true;
      start.hidden = true;
      cancel.textContent = "Отменить";
      status.textContent = "Ожидаем код от WhatsApp…";
      deadline = setTimeout(() => finish("Срок кода истёк. Запросите новый."), 120000);
    }
    try {
      const data = await api.whatsapp(action);
      if (!form.isConnected || !running) return;
      if (data.linked || data.state === "connected") {
        finish("Устройство привязано. Проверьте состояние синхронизации.");
        start.hidden = true;
        return;
      }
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
