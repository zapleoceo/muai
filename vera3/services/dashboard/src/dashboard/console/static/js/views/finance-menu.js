/** Числа у пунктов меню Финансов. Их считает сервер (`/queue/counts`), экран только показывает. */
import { span } from "../kit.js";
import { store } from "../store.js";
import { subscribeShown } from "../visible.js";

const KEY = "finance-menu";

/** Подписка живёт, пока экран Финансов на странице. `read` — запрос к API Финансов. */
export function watchCounts(page, read, month, onChange) {
  store.define(KEY, {
    topics: ["inbox", "inbox_feed"],
    keyOf: () => "",
    params: { month },
    load: async (params) => ({ meta: await read("/queue/counts?" + new URLSearchParams(params)) }),
  });
  subscribeShown(page, KEY, (state) => {
    if (state.meta) onChange(state.meta);
  });
  /** Перечитать числа, с новым месяцем — уже за него. */
  return (now) => (store.params(KEY).month === now ? store.refresh(KEY) : store.setParams(KEY, { month: now }));
}

/** Ноль и неизвестное не показываются. Имя кнопки остаётся прежним, число читалка берёт из описания. */
export function paintCount(button, count, more = false) {
  const shown = count ? count + (more ? "+" : "") : "";
  const old = button.querySelector(".counter");
  if ((old?.textContent ?? "") === shown) return;
  old?.remove();
  button.removeAttribute("aria-description");
  if (!shown) return;
  const node = span(shown, "counter");
  node.setAttribute("aria-hidden", "true");
  button.append(node);
  button.setAttribute("aria-description", "Ждут решения: " + shown);
}
