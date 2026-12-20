import { api, box, button, empty, errorPanel, form, h, input, label, modal, span, stamp, sub } from "../kit.js";

const base = "studio/broker/";
const accountStates = {
  ok: "Подключена", logged_out: "Требуется вход", broken: "Ошибка проверки",
  stale: "Данные устарели", unknown: "Проверка ожидается",
};
const loginStates = {
  requested: "Ожидаем исполнителя", starting: "Готовим вход", awaiting_user: "Ожидаем подтверждения",
  code_submitted: "Подтверждение передано", verifying: "Проверяем вход", done: "Вход выполнен",
  failed: "Вход не выполнен", expired: "Время входа истекло", cancelled: "Вход отменён",
};
const signInHosts = new Set(["claude.com", "claude.ai", "auth.openai.com"]);

function modelEvidence(account) {
  const proof = account.model_evidence;
  const label = proof?.kind === "configured_and_completed" ? "Маршрут проверен" :
    proof?.kind === "response" ? "Модель подтверждена" : null;
  if (!label || typeof proof.model_id !== "string" || !proof.model_id.startsWith(account.provider + "/")) {
    return null;
  }
  const at = typeof proof.verified_at === "string" && Number.isFinite(Date.parse(proof.verified_at))
    ? " " + stamp(proof.verified_at) : "";
  return sub(proof.model_id + " · " + label + at);
}

function authLink(value) {
  if (!value) return null;
  try {
    const url = new URL(value);
    if (url.protocol === "https:" && !url.port && !url.username && !url.password && signInHosts.has(url.hostname)) {
      return h("a", { href: url.href, target: "_blank", rel: "noopener noreferrer", class: "plain" }, "Открыть страницу входа");
    }
  } catch {
    return null;
  }
  return null;
}

function accountDetails(account, refresh) {
  const path = base + "subscriptions/" + encodeURIComponent(account.provider) + "/" +
    encodeURIComponent(account.account_id) + "/login";
  const slot = modal(account.name || account.account_id, sub("Проверяем вход…"));
  let sequence = 0;
  const visible = () => slot.isConnected && !!slot.closest(".win.front dialog[open]");

  async function read(action) {
    const current = ++sequence;
    clearTimeout(slot.timer);
    try {
      const panel = await action();
      if (current === sequence && visible()) paint(panel);
    } catch (err) {
      if (current === sequence && visible()) slot.replaceChildren(errorPanel(err, () => read(() => api(path))));
    }
  }

  function paint(panel) {
    const sessionPath = base + "subscription-logins/" + panel.id;
    const link = panel.wants_code && authLink(panel.auth_url);
    const isCodex = account.provider === "codex-sub";
    const code = input("", { type: "password", required: true, maxLength: 4000, autocomplete: "off" });
    const codeForm = link && form("Передать подтверждение", async () => {
      const updated = await api(sessionPath + "/code", { code: code.value.trim() });
      code.value = "";
      if (visible()) paint(updated);
    }, label(isCodex ? "Адрес из браузера после входа" : "Код входа", code));
    slot.replaceChildren(box("stack",
      sub([account.app, account.plan, account.email].filter(Boolean).join(" · ")),
      h("p", { role: "status" }, loginStates[panel.state] ?? accountStates[account.state] ?? "Проверка ожидается"),
      link, codeForm,
      link && panel.expires_at && sub("Действует до " + stamp(panel.expires_at)),
      box("row wrap",
        !panel.active && button(account.state === "ok" ? "Войти заново" : "Войти",
          () => read(() => api(path, {})), "primary", "exec"),
        panel.active && button("Отменить вход", () => read(() => api(sessionPath + "/cancel", {})), "plain"),
        button("Обновить статус", () => read(() => api(path)), "plain", "refresh"))));
    if (panel.polling) slot.timer = setTimeout(() => { if (visible()) read(() => api(path)); }, 3000);
    else if (panel.state === "done" && account.state !== "ok") refresh();
  }

  slot.addEventListener("resume", () => read(() => api(path)));
  read(() => api(path));
}

export function brokerSubscriptions(root) {
  let revision = 0;
  const list = box("stack");
  root.replaceChildren(box("br pad stack", box("row between wrap", h("h1", {}, "Подписки"),
    button("Обновить", () => load(), "plain", "refresh")), list));

  async function load() {
    const current = ++revision;
    list.replaceChildren(sub("Загрузка…"));
    try {
      const { accounts } = await api(base + "subscriptions");
      if (current !== revision) return;
      list.replaceChildren(...(accounts.length ? accounts.map(account => h("button", {
        type: "button", class: "record", onclick: () => accountDetails(account, load),
      }, box("copy", h("b", {}, account.name || account.account_id),
        sub([account.app, account.plan, account.email].filter(Boolean).join(" · ")),
        modelEvidence(account),
        account.checked_at && sub("Проверена " + stamp(account.checked_at))),
      span(account.login?.active ? (loginStates[account.login.state] ?? "Вход начат") :
        (accountStates[account.state] ?? "Проверка ожидается"), "tag " + (account.state === "ok" ? "ok" : ""))))
        : [empty("Подписок пока нет.")]));
    } catch (err) {
      if (current === revision) list.replaceChildren(errorPanel(err, load));
    }
  }
  load();
  return { refresh: ({ keepInput } = {}) => { if (!keepInput) return load(); } };
}
