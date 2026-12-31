/** Личный Zalo: вход по QR с телефона, состояние приёма и отключение. Отправки в пульте нет. */
import { api } from "../api.js";
import { box, button, h } from "../kit.js";
import { deviceFacts } from "./connectorDevices.js";
import { note } from "./connectorRow.js";
import { refusedNote } from "./connectorWhatsApp.js";

export const PERSONAL_ZALO = "zalo_personal";
const risk = "Zalo не разрешает такие подключения официально и может ограничить или заблокировать аккаунт.";
const hints = {
  new:"Вера ничего не делает в Zalo, пока вы не отсканируете код телефоном.",
  connecting:"Восстанавливаем связь. Обновите статус через минуту.",
  connected:"Новые сообщения приходят в Веру.",
  replaced:"Zalo открыт в браузере, а он допускает только одно такое подключение. Вера вернётся сама в течение 15 минут или позже, если Zalo снова откроют. Пропущенное дочитает.",
  expired:"Zalo завершил сеанс Веры. Подключите аккаунт заново.",
  unknown:"Приёмник Zalo не отвечает. Обновите статус позже.",
};
const outcomes = {
  declined:"На телефоне отказались от входа. Можно запросить новый код.",
  error:"Zalo не выдал код или не подтвердил вход. Повторите через минуту.",
  busy:"Подключение открыто в другом сеансе пульта. Дождитесь окончания срока кода.",
};

const done = {
  start:() => "Вера подключается к Zalo. Обновите статус через минуту.",
  revoke:result => "Личный Zalo отключён, сохранённый вход стёрт. История осталась в Вере." +
    (result.check_phone ? " Zalo не подтвердил выход: завершите сеанс на телефоне в списке устройств." : ""),
};
const failed = {
  start:"Приёмник Zalo не ответил. Обновите статус.",
  revoke:"Отключение не подтверждено. Проверьте статус личного Zalo.",
};

export function personalZaloDetails(s, view) {
  async function run(action) {
    if (view.busy) return;
    view.busy = true;
    view.render();
    view.saved(PERSONAL_ZALO, await api.zaloPersonal(action).then(done[action], () => failed[action]));
  }
  const lost = s.state === "expired" || (!s.linked && s.state !== "unknown");
  const warning = note("Подключение неофициальное. " + risk);
  return {
    body:[h("p", {}, s.delivery_error ? "Доставка в Веру задерживается. Приёмник повторит сам." : hints[s.state] || hints.unknown),
      refusedNote(s), !s.linked && warning], details:[deviceFacts(s), s.linked && warning],
    actions:[lost && button("Подключить личный Zalo", () => view.edit(PERSONAL_ZALO, s), "primary"),
      s.state === "replaced" && button("Подключить сейчас", () => run("start"), "primary")],
    danger:s.linked && {title:"Отключить личный Zalo?", run:() => run("revoke"),
      text:"Вера выйдет из Zalo и сотрёт сохранённый вход. Уже полученные сообщения останутся."},
  };
}

/** Код приходит картинкой: рисуем на canvas, политика страницы не пускает data-адреса. */
async function paint(image) {
  const bytes = Uint8Array.from(atob(image), c => c.charCodeAt(0));
  const bitmap = await createImageBitmap(new Blob([bytes], {type:"image/png"}));
  const edge = 16, canvas = h("canvas", {width:bitmap.width + 2 * edge, height:bitmap.height + 2 * edge, role:"img",
    "aria-label":"QR-код для входа в Zalo"});
  const ctx = canvas.getContext("2d");
  // Белое поле нужно сканеру, в тёмной теме его иначе нет.
  ctx.fillStyle = "#fff";
  ctx.fillRect(0, 0, canvas.width, canvas.height);
  ctx.drawImage(bitmap, edge, edge);
  return canvas;
}

export function personalZaloForm(view) {
  let running = false, timer, drawn = "";
  const status = h("p", {role:"status"}), holder = h("div", {class:"wa-code"});
  const start = button("Показать QR-код", () => request("start"), "primary");
  const cancel = button("Назад", close, "plain");
  const form = h("section", {class:"connector-form"},
    h("h3", {}, "Личный Zalo"),
    h("p", {}, "Вера будет получать новые сообщения из личных и групповых чатов, ваши ответы и недавнюю историю, которую отдаст Zalo."),
    h("p", {}, risk + " Массовых рассылок, заявок в друзья и автоответов Вера не делает."),
    note("Агенты отправляют сообщения от вашего имени по карточке Офиса, каждая отправка записывается в её журнал. Zalo в браузере и Вера мешают друг другу, приложение на телефоне работает как обычно."),
    note("На телефоне откройте Zalo → значок сканера QR вверху. Отсканируйте код с другого экрана и подтвердите вход. Не пересылайте код."),
    holder, status, box("toolbar", start, cancel));

  function finish(text) {
    clearTimeout(timer);
    holder.replaceChildren();
    form.classList.remove("wa-scanning");
    status.textContent = text;
    running = false;
    drawn = "";
    start.hidden = false;
    cancel.textContent = "Назад";
  }
  async function close() {
    if (running) {
      finish("");
      cancel.disabled = start.disabled = true;
      await api.zaloPersonal("cancel").catch(() => {});
      if (!form.isConnected) return;
    }
    view.edit(null);
    view.check(PERSONAL_ZALO);
  }
  /** Карточку закрыли крестиком: код больше некому показать, привязку отменяем. */
  function gone() {
    if (form.isConnected) return false;
    if (running) api.zaloPersonal("cancel").catch(() => {});
    running = false;
    return true;
  }
  async function request(action) {
    if (gone() || (action === "start" && running)) return;
    if (action === "start") {
      running = start.hidden = true;
      form.classList.add("wa-scanning");
      cancel.textContent = "Отменить";
      status.textContent = "Ожидаем код от Zalo…";
    }
    try {
      const data = await api.zaloPersonal(action);
      if (gone() || !running) return;
      if (!data.pairing) {
        if (data.linked && data.state !== "expired") {
          finish("Личный Zalo подключён. Первые сообщения появятся через минуту.");
          start.hidden = true;
        } else finish(outcomes[data.state] || "Срок кода истёк. Запросите новый.");
        return;
      }
      if (data.image && data.image !== drawn) {
        const canvas = await paint(data.image);
        if (!running) return;
        holder.replaceChildren(canvas);
        drawn = data.image;
      }
      if (data.state === "scanned") holder.replaceChildren();
      status.textContent = data.state === "scanned" ? "Код отсканирован. Подтвердите вход на телефоне. Осталось " + data.remaining + " с." :
        data.image ? "Отсканируйте код в Zalo. Осталось " + data.remaining + " с." : "Ожидаем код от Zalo…";
      timer = setTimeout(() => request("poll"), 2000);
    } catch {
      if (form.isConnected && running) finish("Нет связи с приёмником. Проверьте статус и повторите попытку.");
    }
  }
  return form;
}
