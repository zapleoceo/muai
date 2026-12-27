/** Дополнения экрана «Агенты»: у каждого своё чтение и срок, список сессий их не ждёт.
 * `undefined` — ещё читается, `null` — не ответило ни разу. После сбоя остаётся прежний ответ с его временем. */
import { h } from "../dom.js";
import { when } from "../format.js";

export function agentExtras(changed) {
  const parts = new Map();

  function read(name, label, load, ttl = 0) {
    const part = parts.get(name) ?? { label, value: undefined, at: 0, until: 0, turn: 0, busy: false, failed: false };
    parts.set(name, part);
    if (part.busy || Date.now() < part.until) return;
    const turn = ++part.turn;
    part.busy = true;
    const settle = (value, failed) => {
      if (turn !== part.turn) return;
      const before = JSON.stringify([part.value, part.failed]);
      const first = part.value === undefined;
      if (!failed) part.at = Date.now();
      Object.assign(part, { value, failed, busy: false, until: failed ? 0 : Date.now() + ttl });
      if (first || before !== JSON.stringify([value, failed])) changed();
    };
    load().then((value) => settle(value ?? null, false), () => settle(part.value ?? null, true));
  }

  return {
    read,
    fresh(name) {
      const part=parts.get(name);
      return part && !part.failed && Date.now()-part.at<120000 ? part.value : null;
    },
    value: (name) => parts.get(name)?.value,
    settled: (...names) => names.every((name) => parts.get(name)?.value !== undefined),
    /** После записи ответ, прочитанный до неё, не нужен. */
    drop(...names) {
      for (const name of names) {
        const part = parts.get(name);
        if (part) Object.assign(part, { turn: part.turn + 1, until: 0, busy: false });
      }
    },
    /** Строка постоянной высоты: её смена не сдвигает список. Сбой важнее ожидания. */
    notes(retry) {
      const waiting = [...parts.values()].filter((part) => part.value === undefined);
      const failed = [...parts.values()].filter((part) => part.failed);
      const line = (key, text, ...more) => h("p", { class: "muted", role: "status", "data-key": key },
        h("span", { title: text }, text), ...more);
      return h("div", { class: "ag-notes", "data-key": "extras" },
        failed.length > 0 ? line("extras-failed", "Не ответили: " + failed.map((part) => part.label +
            (part.at ? " (показано на " + when(new Date(part.at).toISOString()) + ")" : "")).join(", ") + ".",
          h("button", { type: "button", class: "text", onclick: () => retry() }, "Повторить"))
          : waiting.length > 0 && line("extras-waiting", "Загружаем: " + waiting.map((part) => part.label).join(", ") + "…"));
    },
  };
}
