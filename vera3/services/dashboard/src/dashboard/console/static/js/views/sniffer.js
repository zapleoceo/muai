/** SnifferBot owner screens, backed by the dedicated Hub connector. */
import { api } from "../api.js";
import { style } from "../apps.js";
import { box, button, h } from "../kit.js";
import { filterMap, href, note } from "./sniffer-kit.js";
import { chainCard, overview, requestDetail, userDetail } from "./sniffer-overview.js";
import { inventory } from "./sniffer-inventory.js";
import { sessionPanel } from "./sniffer-session.js";
import { searchSettings } from "./sniffer-settings.js";

const TABS = [["overview", "Обзор"], ["database", "База"], ["session", "Сессия Telegram"]];
const DETAIL = new Set(["request", "user"]);

/** Встроенная сессия в «Агентах». Цепочка управляется общей карточкой агента. */
export function snifferSettings(root, ctx) {
  const status = h("p", { class: "sn-note", role: "status" });
  const content = box("sn-content");
  const reload = button("Обновить состояние", () => refresh(), "plain");
  const search = searchSettings();
  const panel = box("sniffer sn-settings", search.form,
    box("sn-strip", h("strong", {}, "Сессия Telegram"), reload), status, content);
  root.replaceChildren(panel);
  let controller, destroyed = false, editable, checked = 0;

  async function refresh({ keepInput = false } = {}) {
    if (destroyed || (keepInput && (reload.disabled || Date.now() - checked < 30000))) return;
    controller?.abort();
    const request = controller = new AbortController();
    reload.disabled = true;
    status.textContent = "Проверяем сессию…";
    try {
      const [, data] = await Promise.all([style("sniffer"), api.sniffer("session", request.signal)]);
      if (request.signal.aborted) return;
      if (!Array.isArray(data?.sessions)) throw new Error();
      checked = Date.now();
      const [summary, action] = sessionPanel(data, saved);
      const previous = content.firstElementChild;
      if (previous) previous.replaceWith(summary);
      else content.append(summary);
      // Обновление статуса не сбрасывает номер, введённый код или запрос пароля.
      if (editable !== Boolean(data.can_reauth)) {
        content.querySelector(".sn-session")?.remove();
        content.append(action);
        editable = Boolean(data.can_reauth);
      }
      status.textContent = "";
    } catch {
      if (!request.signal.aborted) {
        status.textContent = "Не удалось проверить сессию Telegram. Обновите состояние.";
      }
    } finally {
      if (!request.signal.aborted) reload.disabled = false;
    }
  }
  function saved(message) {
    editable = undefined;
    void refresh().then(() => {
      if (!destroyed && !status.textContent) status.textContent = message;
    });
  }
  void refresh();
  return { refresh: options => Promise.all([refresh(options), search.refresh()]), destroy() {
    destroyed = true;
    search.destroy();
    controller?.abort();
    panel.remove();
  } };
}

export function snifferView(root, ctx) {
  const tabs = h("nav", { class: "sn-tabs", "aria-label": "Разделы SnifferBot" });
  const status = h("p", { class: "sn-note", role: "status", hidden: true });
  const content = box("sn-content");
  const chain = box("sn-connection");
  const filters = filterMap();
  const pending = new Map();
  let target = {};
  let controller;
  let chainLoaded = false;

  root.replaceChildren(h("div", { class: "page sniffer" }, h("h2", {}, "SnifferBot"), tabs, chain, status, content));

  function say(message) {
    status.hidden = !message;
    status.textContent = message ?? "";
  }

  async function loadChain() {
    if (chainLoaded) return;
    chainLoaded = true;
    const display = await api.sniffer("chain").catch(() => ({ status: "unavailable" }));
    chain.replaceChildren(chainCard(display, ctx.open));
  }

  function renderTabs(page) {
    tabs.replaceChildren(...TABS.map(([key, label]) => h("a", {
      href: href(key), "aria-current": (DETAIL.has(page) ? "overview" : page) === key ? "page" : null,
    }, label)));
  }

  async function go(params = {}, message = "") {
    const page = params.page ?? "overview";
    target = { page, id: params.id };
    controller?.abort();
    const next = new AbortController();
    controller = next;
    renderTabs(page);
    say(message);
    content.replaceChildren(note("Загрузка…"));
    let path = page;
    if (page === "database") path = "inventory";
    if (page === "request") path = "requests/" + params.id;
    if (page === "user") path = "users/" + params.id;

    try {
      const data = await api.sniffer(path, next.signal);
      if (next.signal.aborted) return;
      let nodes;
      if (page === "overview") nodes = overview(data, filters);
      else if (page === "database") nodes = inventory(data, filters, retry);
      else nodes = [
        h("a", { class: "sn-back", href: href("overview") }, "← К обзору"),
        ...(data.item == null ? [note("Запись не найдена.")] : page === "request" ? requestDetail(data.item) : userDetail(data.item)),
      ];
      content.replaceChildren(...nodes.filter(Boolean));
    } catch (error) {
      if (!next.signal.aborted) {
        content.replaceChildren(note(error.message || "Данные Sniffer недоступны.", "sn-error"),
          button("Повторить загрузку", () => go(target), "plain"));
      }
    }
  }

  async function retry(key, trigger) {
    if (trigger.disabled) return;
    const op = pending.get(key) ?? crypto.randomUUID().replaceAll("-", "");
    pending.set(key, op);
    trigger.disabled = true;
    try {
      const result = await api.snifferRetry(key, op);
      pending.delete(key);
      const done = ["created", "replayed"].includes(result.status);
      if (target.page === "database") {
        await go(target, done ? "Повтор поставлен в очередь." : result.decision?.message ?? "Повтор не поставлен в очередь.");
      }
    } catch {
      if (target.page === "database") say("Не удалось подтвердить постановку. Обновите базу и проверьте журнал повторов.");
    } finally {
      trigger.disabled = false;
    }
  }

  void loadChain();
  void go(ctx.params);
  return {
    aim: params => go(params),
    refresh: ({ keepInput } = {}) => {
      if (!keepInput) {
        chainLoaded = false;
        void loadChain();
        return go(target);
      }
    },
  };
}
