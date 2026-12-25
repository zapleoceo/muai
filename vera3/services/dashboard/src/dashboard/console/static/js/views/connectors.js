/** Коннекторы Офиса. Только переход в существующую форму начинает вход. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { preserve } from "../preserve.js";
import { icon } from "../kit.js";

import { deviceActions, deviceForm, deviceInfo } from "./connectorDevices.js";
import { zaloDetails, zaloForm } from "./connectorZalo.js";
import { PERSONAL_ZALO, personalZaloDetails, personalZaloForm } from "./connectorZaloPersonal.js";
import { gmailMailboxes } from "./connectorGmail.js";
import { telegramAccounts } from "./connectorTelegram.js";
import { duetWakeSection } from "./duetWake.js";
import { sitesSection } from "./sites.js";
import { whatsappAccounts, whatsappForm } from "./connectorWhatsApp.js";

const rowKey = s => s.id ? s.key + "-" + s.id : s.key;
const descriptions = {
  listener: ["Listener", "Статус устройства в пульте.", "Для старых установок без кода статус устройства неизвестен. Голосовой сервис работает отдельно."],
  whatsapp: ["Личный аккаунт", "Приём сообщений на сервере, даже когда ноутбук выключен.",
    "Подключите WhatsApp с телефона через QR-код в пульте."],
  telegram: ["Личный аккаунт", "Новые сообщения из диалогов Telegram.",
    "Введите номер основного аккаунта в защищённой форме. После входа можно добавить другие аккаунты."],
  gmail: ["Аккаунт Google", "Проверка почты в подключённых ящиках.",
    "Выберите нужный ящик в Google и разрешите доступ. Если вход отменён или срок подтверждения истёк, откройте форму заново."],
  slack: ["Участник рабочего пространства", "Каналы и ответы в обсуждениях Slack.",
    "Используйте пользовательский доступ в защищённой форме Веры. Доступ бота не подходит."],
  instagram: ["Аккаунт Instagram", "Проверка личных сообщений.",
    "Войдите в форме Веры и пройдите проверку Instagram. Для опроса сообщений на сервере должен быть включён сервис Instagram."],
  trello: ["Аккаунт с доступом к доскам", "Изменения карточек и сроки на досках.",
    "Доступ настраивается на сервере. Пульт показывает только сведения о досках из последнего опроса."],
};
const states = {
  online:"На связи", silent:"Нет свежего сигнала", unlisted:"Нет привязки к пульту", unverified:"Ждём сигнал",
  new:"Не подключён", inactive:"Отключён", connected:"Подключён", partial:"Часть аккаунтов недоступна",
  expired:"Нужен повторный вход", error:"Сбой связи", unknown:"Статус недоступен",
  disconnected:"Нет связи", stale:"Нет свежего сигнала", pairing:"Ждёт привязки", connecting:"Идёт проверка",
  manual:"Нет активных досок", boards:"Доски найдены", unsupported:"Пока недоступен",
  replaced:"Уступает Zalo в браузере",
};
const attention = s => ["expired","error","partial","unknown","stale","disconnected","pairing"].includes(s.state);
const connected = s => ["connected","partial","online"].includes(s.state);
const btn = (title, onclick, cls = "") => h("button", {type:"button", class:cls, onclick}, title);
const line = (...children) => h("div", {class:"connector-line"}, ...children);
const note = text => h("p", {class:"muted"}, text);

function hint(s, guide) {
  if (s.state === "unknown") return "Не удалось прочитать состояние. Обновите статус, прежде чем менять доступ.";
  if (s.key === "listener") {
    if (s.state === "online") return "Имя устройства появится после подтверждения установки.";
    if (s.state === "silent") return "Больше пяти минут без сигнала. Проверьте сеть и запуск Listener, затем обновите статус.";
    if (s.state === "unlisted" && s.last_received) return "Последние данные Listener получены " +
      new Date(s.last_received).toLocaleString("ru-RU") +
      ". Они могли прийти из очереди. Для проверки связи нужен Listener 0.1.2 или новее.";
    if (s.state === "unlisted") return "Пульт ещё не получал сигнал. Проверьте запуск Listener версии 0.1.2 или новее и обновите статус через две минуты.";
    if (s.state === "inactive") return "Для повторного подключения нужен код этой же установки.";
    if (s.state === "stale") return "Проверьте сеть и запустите Listener. Устройство восстановит связь автоматически.";
    if (s.state === "unverified") return "Запустите Listener на этом устройстве и обновите статус через две минуты.";
    return s.trusted ? "Подпись установки проверена." : guide;
  }
  if (s.key === "whatsapp") {
    if (!s.server) return "Серверная привязка пока недоступна.";
    if (s.delivery_error) return "Доставка задерживается. Приёмник повторит попытку автоматически.";
    if (s.state === "connected") return "Сведения о доступной истории — в данных устройства. Для отключения выйдите из связанного устройства на телефоне.";
    if (s.state === "connecting") return "Устанавливаем связь. Обновите статус через несколько секунд.";
    if (s.linked) return "Проверьте связанные устройства на телефоне и обновите статус.";
    return guide;
  }
  if (s.key === "trello") return (s.usable ? "Активных досок — " + s.usable + ". " : "") + guide;
  if (!s.connect) return "Вход недоступен. Для подключения нужна настройка сервера.";
  if (s.state === "partial") return "Работают " + s.usable + " из " + s.active + ". Войдите ещё раз в ящики, которым нужен доступ.";
  if (s.state === "error") return "Последний опрос завершился ошибкой. Проверьте доступ и обновите статус.";
  if (s.state === "connected") return s.key === "gmail" ? "Активных ящиков — " + s.usable + "." : "В Вере включён доступ. Доставка сообщений проверяется отдельно.";
  return guide;
}

function entry(s, view) {
  const selected = view.key === rowKey(s);
  const heading = h("h2", {}, s.title);
  const status = h("span", {class:"connector-state"}, states[s.state] || states.unknown);
  const panel = h("article", {"data-connector":rowKey(s), tabIndex:-1, class:selected ? "chosen" : "",
    "data-tone":attention(s) ? "warn" : connected(s) ? "ok" : "off", "aria-label":s.title},
    line(heading, status));
  if (s.key === "zalo") {
    status.textContent = "OA · " + (states[s.state] || states.unknown);
    panel.append(...zaloDetails(s, view));
    return panel;
  }
  if (s.key === PERSONAL_ZALO) {
    panel.append(...personalZaloDetails(s, view));
    return panel;
  }
  if (s.key === "telegram" && s.accounts?.length) {
    panel.append(...telegramAccounts(s, view, states));
    return panel;
  }
  if (s.key === "whatsapp" && s.accounts?.length) {
    panel.append(...whatsappAccounts(s, view, states));
    return panel;
  }
  const [type, purpose, guide] = descriptions[s.key];
  panel.append(deviceInfo(s),
    ...(s.key === "listener" ? [] : [h("div", {}, h("strong", {}, type), note(purpose))]), h("p", {}, hint(s, guide)));
  if (s.key === "listener") {
    const actions = deviceActions(s, view);
    if (actions) panel.append(actions);
    return panel;
  }
  if (s.mailboxes?.length) panel.append(gmailMailboxes(s, view));
  const actions = line();
  if (s.key === "whatsapp" && s.server && !s.linked && s.state !== "unknown") {
    actions.append(btn("Подключить WhatsApp", () => view.edit("whatsapp", s), "primary"));
  }
  const showForm = s.connect && s.state !== "unknown";
  if (showForm) {
    const title = s.mailboxes?.length ? "Добавить ящик" : s.state === "new" ? "Подключить" : "Переподключить";
    const link = h("a", {href:s.connect, target:"_blank", rel:"noreferrer", class:"connector-start",
      onclick:() => {
        view.pending = view.key = s.key;
        view.render();
      }}, title, icon("external", 14));
    actions.append(link);
  }
  if (s.disconnect) actions.append(btn("Отключить", () => view.confirm(s.key), "danger"));
  if (view.pending === s.key) {
    panel.append(note("Завершите вход в открытой вкладке. Если отказались или срок истёк, начните заново. Существующий доступ сохранится."));
    actions.append(btn("Продолжить проверку", () => view.check(s.key), "primary"));
  } else if (attention(s) || s.state === "connecting") {
    actions.append(btn("Проверить статус", () => view.check(s.key)));
  }
  if (view.confirming === s.key) {
    const extra = s.key === "slack" && "Серверный доступ Slack, если он задан отдельно, сохранится.";
    const yes = btn("Подтвердить отключение", () => view.stop(s), "danger");
    const cancel = btn("Отмена", () => view.confirm(null));
    yes.disabled = cancel.disabled = view.busy;
    panel.append(h("div", {class:"connector-confirm", role:"group", "aria-label":"Отключение"},
      h("strong", {}, "Отключить " + s.title + "?"),
      h("p", {}, "Все активные подключения в Вере (" + s.active + ") будут выключены. История сохранится. Доступ у провайдера не отзывается."),
      extra && note(extra), line(cancel, yes)));
  } else if (actions.childElementCount) panel.append(actions);
  return panel;
}

export function connectorsView(host, ctx) {
  const root = h("div", {});
  // Отдельно от списка: его фоновая перерисовка не должна сбивать ввод ключа и токена.
  const sites = sitesSection();
  const wake = h("div", {class:"connector-page"}, duetWakeSection());
  host.replaceChildren(root);
  let rows = [], sequence = 0, filter = "all", last = 0, message = "", failure = false;
  function reveal() {
    const own = view.key === "sites";
    const active = own ? sites.node : [...root.querySelectorAll("article")].find(el => el.dataset.connector === view.key);
    if (!active) return;
    (own ? active.querySelector("h2") : active).focus({preventScroll:true});
    active.scrollIntoView({block:own ? "start" : "nearest"});
  }
  const view = {
    key:ctx.params?.key, pending:null, confirming:null, busy:false, render,
    editing:null,
    edit(mode, row) {
      if (view.busy) return;
      if (row) view.key = rowKey(row);
      sequence++;
      root.removeAttribute("aria-busy");
      view.editing = mode ? {mode, row} : null;
      view.confirming = null;
      render();
      if (!mode) reveal();
      else if (row?.key === "zalo") {
        const title = root.querySelector(".connector-form h2");
        title?.focus({preventScroll:true});
        title?.scrollIntoView({block:"start"});
      } else root.querySelector(".connector-form input, .connector-form button")?.focus();
    },
    saved(id, text) {
      view.key = ["zalo", PERSONAL_ZALO, "whatsapp", "telegram"].includes(id) ? id : "listener-" + id;
      view.pending = null;
      view.editing = null;
      view.busy = false;
      message = text;
      filter = "all";
      refresh({keepMessage:true});
    },
    confirm(key) {
      view.confirming = key;
      render();
      root.querySelector(".connector-confirm button")?.focus();
    },
    check(key) { view.key = key; refresh({check:key}); },
    async stop(s) {
      if (view.busy || view.confirming !== s.key) return;
      view.busy = true;
      sequence++;
      render();
      try {
        await api.disconnect(s.key, s.active);
        view.pending = null;
        filter = "all";
        message = s.title + " отключён в Вере. История сохранена.";
      } catch {
        message = "Отключение не подтверждено. Проверьте актуальное состояние.";
      } finally {
        view.busy = false;
        view.confirming = null;
        await refresh({keepMessage:true});
      }
    },
  };
  function render() {
    ctx.editing?.(Boolean(view.editing));
    if (view.editing) {
      sites.node.remove();
      wake.remove();
      const editor = view.editing.mode === "whatsapp" ? whatsappForm(view) :
        view.editing.mode === PERSONAL_ZALO ? personalZaloForm(view) :
        view.editing.row?.key === "zalo" ? zaloForm(view) : deviceForm(view);
      root.replaceChildren(h("div", {class:"connector-page"}, editor));
      return;
    }
    if (!wake.parentNode) host.append(sites.node, wake);
    const heading = line(h("h2", {}, "Источники данных"), line(
      btn("Добавить Listener", () => view.edit("approve")), btn("Обновить статус", () => refresh())));
    const visible = rows.filter(s => filter === "all" || (filter === "attention" ? attention(s) : connected(s)));
    const filters = line(...[["all","Все",rows.length], ["attention","Проверить",rows.filter(attention).length],
      ["connected","Подключены",rows.filter(connected).length]].map(([id,label,n]) => {
      const b = btn(label + " · " + n, () => { filter = id; view.key = null; view.confirming = null; render(); });
      b.setAttribute("aria-pressed", String(filter === id));
      return b;
    }));
    const jump = h("select", {"aria-label":"Перейти к коннектору", onchange:() => {
      view.key = jump.value;
      view.confirming = null;
      filter = "all";
      render();
      reveal();
    }}, h("option", {value:"", disabled:true}, "Выберите сервис"),
    h("option", {value:"sites"}, "Сайты и Cloudflare"),
    ...rows.map(s => h("option", {value:rowKey(s)}, s.title + " · " + states[s.state])));
    jump.value = view.key || "";
    filters.classList.add("connector-filters");
    filters.setAttribute("role", "group");
    filters.setAttribute("aria-label", "Статус подключения");
    const grid = h("div", {class:"connector-grid"}, ...visible.map(s => entry(s, view)));
    root.replaceChildren(h("div", {class:"connector-page"}, heading,
      note("После входа обновите статус подключения."),
      message && h("p", {role:failure ? "alert" : "status", class:failure ? "error" : "connector-notice"}, message),
      rows.length > 0 && h("div", {class:"connector-tools"}, filters, jump),
      visible.length ? grid : !failure && note("Нет подключений с таким статусом."),
      h("details", {}, h("summary", {}, "Другие источники"),
        note("Записи Веры и агентов поступают автоматически. Для голоса и синхронизации чатов нужен клиент на устройстве. Данные Perplexity загружаются из экспорта. Вход в эти источники здесь не требуется."))));
  }
  async function refresh({keepInput = false, check, keepMessage = false} = {}) {
    if (view.busy || view.editing || (keepInput && (root.querySelector("details[open]") || view.confirming || view.pending || Date.now() - last < 30000))) return;
    const current = ++sequence, lastBefore = last;
    view.confirming = null;
    if (!keepMessage) message = "";
    root.setAttribute("aria-busy", "true");
    try {
      const data = await api.connectors();
      if (current !== sequence) return;
      rows = data.filter(s => ["zalo", PERSONAL_ZALO].includes(s.key) || Object.hasOwn(descriptions, s.key));
      if (view.key === "listener") {
        const first = rows.find(s => s.key === "listener" && connected(s)) || rows.find(s => s.key === "listener");
        if (first) view.key = rowKey(first);
      }
      last = Date.now();
      failure = false;
      const key = check || view.pending;
      if (key) {
        const s = rows.find(row => rowKey(row) === key);
        if (s) message = s.title + " · " + states[s.state] + ". " + (view.pending ? "Сверьте результат входа в открытой вкладке." : "");
        view.pending = null;
        filter = "all";
      }
    } catch {
      if (current !== sequence) return;
      rows = [];
      failure = true;
      message = "Не удалось проверить подключения. Повторите обновление.";
    } finally {
      if (current === sequence) {
        root.removeAttribute("aria-busy");
        if (keepInput) preserve(root, render);
        else render();
        if (view.key && (!keepInput || !lastBefore)) reveal();
      }
    }
  }
  root.replaceChildren(note("Проверяем подключения…"));
  refresh();
  return {reveal, refresh(options) {
    sites.refresh(options);
    return refresh(options);
  }, aim(params) {
    view.key = params.key;
    view.pending = null;
    view.confirming = null;
    filter = "all";
    last = 0;
    return refresh();
  }};
}

/** Только наблюдаемые сбои и незаконченные проверки. Никаких записей в Room. */
export function connectorAlerts(open) {
  const slot = h("div", {class:"connector-alerts"});
  api.connectors().then(rows => {
    for (const s of rows.filter(attention)) {
      slot.append(btn(s.title + " · " + states[s.state], () => open("connectors", {key:rowKey(s)})));
    }
  }).catch(() => {}); // Сбой сводки не должен закрывать доступ к задачам.
  return slot;
}
