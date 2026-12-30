import { meters } from "./subscription-limits.js";
import { api, box, button, empty, errorPanel, h, input, label, select, stamp, sub, tool } from "../kit.js";
import { exchange, sessionError } from "../api.js";
import { accountModels } from "./broker-account-models.js";
import { openCodeStats } from "./broker-opencode-stats.js";

const base = "studio/broker/";
const SIGN_OUT_MS = 75000;  // сервер сам ждёт отзыва входа до 60 с, общего срока мало
const accountStates = {
  ok: "Подключена", logged_out: "Требуется вход", broken: "Ошибка проверки",
  stale: "Данные устарели", unknown: "Проверка ожидается",
};
const loginStates = {
  requested: "Ожидаем исполнителя", starting: "Готовим вход", awaiting_user: "Ожидаем подтверждения",
  code_submitted: "Подтверждение передано", verifying: "Проверяем вход", done: "Вход выполнен",
  failed: "Вход не выполнен", expired: "Время входа истекло", cancelled: "Вход отменён",
};
const signInHosts = new Set(["claude.com", "claude.ai", "auth.openai.com", "opencode.ai"]);
const accountLabel = account => account.name || account.account_id;
const accountState = account => accountStates[account.state] ?? "Проверка ожидается";
// "Вход выполнен" хранится час: после выхода более свежая проверка важнее
const loginText = (account, panel) => {
  const signedOut = panel?.state === "done" && account.state === "logged_out"
    && Date.parse(account.checked_at) > Date.parse(panel.updated_at);
  return (!signedOut && loginStates[panel?.state]) || accountState(account);
};
const priority = account => account.login?.active ? 2 : Number(account.state === "ok");

function groupAccounts(accounts) {
  const ordered = [...accounts].sort((a, b) => priority(b) - priority(a)
    || (Date.parse(b.checked_at) || 0) - (Date.parse(a.checked_at) || 0));
  const profiles = new Set(), groups = new Map();
  for (const account of ordered) {
    const profile = JSON.stringify([account.provider, account.account_id]);
    if (profiles.has(profile)) continue;
    profiles.add(profile);
    const email = account.email?.trim().toLowerCase();
    const key = email ? JSON.stringify([account.provider, email, "email"]) : profile;
    if (!groups.has(key)) groups.set(key, { key, accounts: [] });
    groups.get(key).accounts.push(account);
  }
  return [...groups.values()];
}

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

function vendorLink(value, text) {
  if (!value) return null;
  try {
    const url = new URL(value);
    if (url.protocol === "https:" && !url.port && !url.username && !url.password && signInHosts.has(url.hostname)) {
      return h("a", { href: url.href, target: "_blank", rel: "noopener noreferrer", class: "plain" }, text);
    }
  } catch {
    return null;
  }
  return null;
}

async function signOut(account) {
  try {
    const {response: reply, body} = await exchange("api/" + base + "subscriptions/opencode-sub/" + encodeURIComponent(account.account_id) + "/logout",
      { method: "POST", cache: "no-store", headers: { "Content-Type": "application/json" }, body: "{}" },
      {ms: SIGN_OUT_MS});
    if (reply.ok) return;
    if (reply.status === 401) throw sessionError();
    throw Object.assign(new Error(typeof body?.detail === "string" ? body.detail : "Не удалось выйти (" + reply.status + ")"),
      { status: reply.status });
  } catch (err) {
    throw err.status ? err : new Error("Ответа нет. Выход мог выполниться, обновите статус.");
  }
}

function billingNotice(account) {
  return account.notice && box("stack",
    sub("Перед входом выключите Use balance на странице подписки Go и поставьте бюджет $0. "
      + "Бюджет закроет и другие платные вызовы этого рабочего пространства."),
    vendorLink(account.notice_url, "Открыть консоль OpenCode"));
}

function accountDetails(slot, accounts, refresh) {
  let account = accounts[0], sequence = 0, timer, polling = false, stopped = false;
  let shown, note;               // нарисованный ответ и строка под ним о сбое
  const visible = () => !stopped && slot.isConnected && !!slot.getClientRects().length;
  const loginPath = () => base + "subscriptions/" + encodeURIComponent(account.provider) + "/" +
    encodeURIComponent(account.account_id) + "/login";
  const readStatus = () => read(() => api(loginPath()), true);

  async function read(action, quiet) {
    const current = ++sequence;
    clearTimeout(timer);
    timer = null;
    try {
      const panel = await action();
      if (current !== sequence || stopped) return;
      // тот же ответ не перерисовываем: иначе теряются фокус и выделенный код
      if (JSON.stringify([account, panel ?? {}]) !== shown) return paint(panel ?? {});
      note.hidden = true;
    } catch (err) {
      if (current !== sequence || stopped) return;
      if (!shown) return view(errorPanel(err, readStatus));
      note.textContent = quiet && polling ? "Нет связи. Проверяем дальше." : err.message;
      note.hidden = false;
    }
    pollLater();
  }

  function pollLater() {
    if (polling) timer = setTimeout(() => { timer = null; if (visible()) void readStatus(); }, 3000);
  }

  function view(content) {
    const profiles = accounts.length > 1 && select(accounts.map(item => [
      item.account_id, item.account_id + " · " + accountState(item),
    ]), account.account_id);
    if (profiles) profiles.onchange = () => {
      account = accounts.find(item => item.account_id === profiles.value);
      polling = false;
      shown = null;
      view(sub("Проверяем вход…"));
      void readStatus();
    };
    slot.replaceChildren(...[
      sub([account.app, account.plan, account.email].filter(Boolean).join(" · ")),
      modelEvidence(account),
      account.checked_at && sub("Проверка " + stamp(account.checked_at)),
      profiles && label("Профиль входа", profiles), content,
      account.provider !== "opencode-sub" && accountModels(account),
    ].filter(Boolean));
  }

  function paint(panel) {
    const sessionPath = base + "subscription-logins/" + panel.id;
    const link = vendorLink(panel.auth_url, "Открыть страницу входа"), wantsCode = link && panel.wants_code;
    const code = wantsCode && input("", { type: "password", required: true, maxLength: 4000, autocomplete: "off" });
    const send = wantsCode && h("button", { type: "submit", class: "primary" }, "Передать подтверждение");
    const error = h("p", { class: "error", role: "alert", hidden: true });
    const submit = async event => {
      event.preventDefault();
      if (send.disabled || !code.value.trim()) return;
      const current = ++sequence;
      send.disabled = true;
      error.hidden = true;
      try {
        const updated = await api(sessionPath + "/code", { code: code.value.trim() });
        code.value = "";
        if (current === sequence && !stopped) paint(updated ?? {});
      } catch (err) {
        error.textContent = err.message;
        error.hidden = false;
      } finally {
        send.disabled = false;
      }
    };
    shown = JSON.stringify([account, panel]);
    note = h("p", { class: "muted", role: "status", hidden: true });
    view(box("stack",
      h("p", { role: "status" }, loginText(account, panel)),
      link,
      link && panel.user_code && h("p", {}, "Проверьте, что на странице тот же код, и подтвердите: ",
        h("strong", {}, panel.user_code)),
      wantsCode && h("form", { class: "stack", onsubmit: submit },
        label(account.provider === "codex-sub" ? "Адрес из браузера после входа" : "Код входа", code),
        send, error),
      link && panel.expires_at && sub("Действует до " + stamp(panel.expires_at)),
      !panel.active && billingNotice(account),
      box("row wrap",
        !panel.active && button(account.state === "ok" ? "Войти заново" : "Войти",
          () => read(() => api(loginPath(), {})), "primary", "exec"),
        !panel.active && account.can_sign_out && button("Выйти", () => read(async () => {
          note.textContent = "Выходим…";
          note.hidden = false;
          await signOut(account);
          await refresh();
          return api(loginPath());
        }), "plain"),
        panel.active && button("Отменить вход", () => read(() => api(sessionPath + "/cancel", {})), "plain"),
        button("Обновить статус", readStatus, "plain", "refresh")), note));
    polling = panel.polling === true;
    pollLater();
    if (!polling && panel.state === "done" && account.state !== "ok") refresh();
  }

  view(sub("Проверяем вход…"));
  void readStatus();
  return {
    stop: () => { stopped = true; clearTimeout(timer); },
    update: next => {
      const was = account;
      accounts = next;
      account = next.find(item => item.account_id === was.account_id) ?? next[0];
      if (account.state !== was.state) void readStatus();
    },
    resume: () => { if (polling && timer === null && visible()) void readStatus(); },
  };
}

export function brokerSubscriptions(root) {
  let revision = 0, selected, detailsController, statistics, groups = [];
  let go, pending, measured = 0, detailLimits;
  const list = box("bs-grid");
  function readQuota() {
    if (pending) return pending;
    if (Date.now() - measured < 30000) return Promise.resolve(go);
    pending = api(base + "providers").then(data => {
      measured = Date.now();
      go = data.opencode_go;
      return go;
    }).catch(err => {
      go = undefined;
      throw err;
    }).finally(() => {
      pending = null;
      if (list.isConnected) updateMeters();
    });
    return pending;
  }

  function updateMeters() {
    groups.forEach(({key, accounts}, index) => {
      const account = accounts[0];
      const windows = account.provider === "opencode-sub" ? go?.windows : account.quota_windows;
      list.children[index]?.querySelector(".bs-mini")?.replaceChildren(meters(windows));
      if (key === selected && detailLimits) detailLimits.replaceChildren(meters(windows, true));
    });
  }
  const drawer = h("aside", { class: "bs-details", "aria-label": "Настройки подписки", hidden: true });
  const layout = box("bs-layout", list, drawer);
  root.replaceChildren(box("br pad stack", box("row between wrap", h("h1", {}, "Подписки"),
    tool("Обновить", "refresh", reload)), layout));

  function stopDetails() {
    detailsController?.stop();
    statistics?.stop();
    detailsController = statistics = detailLimits = null;
  }

  function close() {
    const last = selected;
    stopDetails();
    selected = null;
    drawer.hidden = true;
    drawer.replaceChildren();
    layout.classList.remove("bs-has-details");
    render();
    list.children[groups.findIndex(group => group.key === last)]?.focus({ preventScroll: true });
  }

  function open(group) {
    if (group.key === selected) return;
    stopDetails();
    selected = group.key;
    const title = h("h2", { tabIndex: -1 }, accountLabel(group.accounts[0]));
    const slot = box("bs-settings");
    drawer.replaceChildren(box("bs-details-head", title, tool("Закрыть настройки", "close", close)), slot);
    drawer.hidden = false;
    layout.classList.add("bs-has-details");
    render();
    title.focus();
    detailsController = accountDetails(slot, group.accounts, load);
    if (group.accounts[0].provider === "opencode-sub") {
      const quota = h("section", { class: "bs-quota stack", "aria-label": "Подписка OpenCode Go" });
      drawer.append(quota);
      statistics = openCodeStats(quota, readQuota);
    } else {
      detailLimits = box("bs-lines");
      drawer.insertBefore(box("bs-quota stack", h("h3", {}, "Лимиты подписки"), detailLimits), slot);
      updateMeters();
    }
  }

  function render() {
    list.replaceChildren(...(groups.length ? groups.map(group => {
      const account = group.accounts[0];
      const connected = group.accounts.some(item => item.state === "ok");
      const status = connected ? "Подключена" : loginText(account, account.login);
      return h("button", { type: "button", class: "bs-card", "aria-pressed": String(selected === group.key),
        onclick: () => open(group) },
        box("row between wrap", h("strong", {}, accountLabel(account)), sub(status)),
        sub([account.app, account.plan, account.email].filter(Boolean).join(" · ")),
        box("bs-mini"), modelEvidence(group.accounts.find(item => item.model_evidence) ?? account));
    }) : [empty("Подписок пока нет.")]));
    updateMeters();
  }

  async function load(readGo = true) {
    const current = ++revision;
    if (!groups.length) list.replaceChildren(sub("Загрузка…"));
    try {
      const { accounts } = await api(base + "subscriptions");
      if (current !== revision) return;
      groups = groupAccounts(accounts);
      if (readGo && accounts.some(a => a.provider === "opencode-sub")) void readQuota().catch(() => {});
      const chosen = groups.find(group => group.key === selected);
      if (selected && !chosen) close();
      else render();
      if (chosen) detailsController?.update(chosen.accounts);
    } catch (err) {
      if (current === revision) list.replaceChildren(errorPanel(err, load));
    }
  }
  load();

  function reload() {
    measured = 0;
    return Promise.all([load(!statistics), statistics?.refresh()]);
  }

  return {
    dispose: () => { ++revision; stopDetails(); },
    refresh: ({ keepInput } = {}) => {
      detailsController?.resume();
      if (!keepInput) return reload();
    },
  };
}
