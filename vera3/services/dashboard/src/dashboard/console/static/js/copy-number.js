/** Номер карточки: щелчок копирует его, карточка при этом не открывается. */
import { h } from "./dom.js";
import { toast } from "./kit.js";

export function copyNumber(number, prefix = "") {
  return h("button", { type: "button", class: "knumber", title: "Скопировать номер",
    "aria-label": `Скопировать номер ${number}`, onclick: async () => {
      try { await navigator.clipboard.writeText(String(number)); toast(`Номер ${number} скопирован`, "success"); }
      catch { toast("Не вышло скопировать номер", "error"); }
    } }, prefix + number);
}
