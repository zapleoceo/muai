/** Исполнители: живые аренды сейчас; реестр и квоты — когда появится бэкенд E1. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { duration, when } from "../format.js";
import { liveView } from "../view.js";

function line(...cells) {
  return h("li", {}, h("p", { class: "text" }, cells.filter(Boolean).join(" · ")));
}

function list(items, draw, empty) {
  return items.length
    ? h("ul", { class: "rows" }, ...items.map(draw))
    : h("p", { class: "muted" }, empty);
}

function registry(data) {
  if (!data.available) {
    return h("p", { class: "muted" }, `Готовность и квоты появятся с этапом ${data.stage}.`);
  }
  return list(data.executors, (e) => line(
    `${e.principal}@${e.machine}`, e.runtime, e.status, `tier ${e.tier}`,
    `квота ${e.quota_state}`, e.quota_reset_at && `сброс ${when(e.quota_reset_at)}`,
  ), "Никто не зарегистрирован");
}

export function executorsView(root) {
  return liveView(root, () => api.executors(), (data) => [
    h("h3", {}, "Держат задачи сейчас"),
    list(data.holders, (holder) => line(
      holder.agent, holder.session, holder.account, `до ${when(holder.lease_until)}`,
      holder.tasks.join(", "),
    ), "Живых аренд нет"),
    h("h3", {}, "Экземпляры за сутки"),
    list(data.instances, (i) => line(
      i.principal, i.label, `эпоха ${i.epoch}`, `был ${duration(i.seen_age_s)} назад`,
    ), "Экземпляры не регистрировались"),
    h("h3", {}, "Реестр и квоты"),
    registry(data.registry),
  ]);
}
