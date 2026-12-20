import { api } from "../api.js";
import { h } from "../dom.js";

const REFRESH_MS = 60_000;
const TICK_MS = 15_000;
const LABELS = {
  dispatcher_unavailable: "Паспорт недоступен",
  broker_unavailable: "Данные Брокера недоступны",
  missing: "Цепочка не найдена",
  inactive: "Нет активной версии",
};
const NO_QUEUE = { off: "Разбор выключен", shadow: "Теневой режим", legacy: "Прежний разбор" };
const TIERS = { free: "бесплатно", paid: "платно" };

function stepLabel(step) {
  const prefix = step.provider + "/";
  const qualified = step.model?.startsWith(prefix);
  const tier = TIERS[step.tier];
  if (step.follow_latest) {
    const fallback = qualified ? step.model.slice(prefix.length) : step.model;
    return [step.provider, "Автообновление", fallback && "резерв " + fallback, tier].filter(Boolean).join(" · ");
  }
  const pinned = step.model && ["codex-sub", "claude-sub"].includes(step.provider) ? "Фиксирована" : null;
  return [qualified ? null : step.provider, step.model, pinned, tier].filter(Boolean).join(" · ");
}

export function inboxRoute(root, openBroker) {
  let checked = 0;
  let pending = false;
  let queue;
  const state = h("span", {class:"inbox-route-state", "aria-live":"polite"}, "Проверяем…");
  const steps = h("ol", {class:"inbox-route-steps", hidden:true});
  const pulse = h("p", {class:"muted", hidden:true});
  const node = h("details", {class:"inbox-route"},
    h("summary", {}, h("span", {class:"inbox-route-summary"}, h("strong", {}, "Маршрут диспетчера"), state)),
    h("div", {class:"inbox-route-body"}, steps, pulse,
      h("button", {type:"button", onclick:() => openBroker(queue)}, "Настроить в Брокере")));

  function show(route) {
    queue = route?.queue;
    const active = route?.status === "active";
    const label = active ? `v${route.version} · Включена`
      : route?.status === "no_queue" ? NO_QUEUE[route.mode] || "Очередь не указана"
      : LABELS[route?.status] || LABELS.dispatcher_unavailable;
    const heading = [route?.queue, label].filter(Boolean).join(" · ");
    if (state.textContent !== heading) state.textContent = heading;
    state.dataset.active = String(active);
    steps.replaceChildren(...(route?.steps || []).map(step =>
      h("li", {}, stepLabel(step))));
    steps.hidden = !active;
    pulse.textContent = route?.alive ? "Пульс диспетчера подтверждён" : "Пульс диспетчера не подтверждён";
    pulse.hidden = route?.mode !== "live";
  }

  async function refresh(force = false) {
    if (pending || document.hidden || !root.isConnected || root.closest("[hidden]")) return;
    if (!force && Date.now() - checked < REFRESH_MS) return;
    pending = true;
    try {
      const route = await api.inboxDispatcherRoute(AbortSignal.timeout(5000));
      if (root.isConnected) show(route);
    } catch {
      if (root.isConnected) show(null);
    } finally {
      checked = Date.now();
      pending = false;
    }
  }

  const timer = setInterval(() => {
    if (root.isConnected) void refresh();
    else clearInterval(timer);
  }, TICK_MS);
  return {node, refresh};
}
