/** SnifferBot owner screens, backed by the dedicated Hub connector. */
import { api } from "../api.js";
import { box, button, h } from "../kit.js";
import { filterMap, href, note } from "./sniffer-kit.js";
import { chainCard, overview, requestDetail, userDetail } from "./sniffer-overview.js";
import { inventory } from "./sniffer-inventory.js";
import { sessionPanel } from "./sniffer-session.js";

const TABS = [["overview", "Обзор"], ["database", "База"], ["session", "Сессия Telegram"]];
const DETAIL = new Set(["request", "user"]);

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
      else if (page === "session") nodes = sessionPanel(data, message => go(target, message));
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
