import { h } from "../dom.js";
import { parseUtc } from "../format.js";

export function presenceDeadline(expiresAt, generatedAt, receivedAt) {
  if (!expiresAt) return null;
  const remaining = parseUtc(expiresAt) - parseUtc(generatedAt);
  return Number.isFinite(remaining) ? receivedAt + remaining : null;
}

const clocks = new Set();
let ticker;

class PresenceClock extends HTMLElement {
  connectedCallback() {
    clocks.add(this);
    this.tick();
    ticker ??= setInterval(() => {
      for (const clock of clocks) clock.tick();
    }, 1000);
  }

  disconnectedCallback() {
    clocks.delete(this);
    if (!clocks.size) {
      clearInterval(ticker);
      ticker = undefined;
    }
  }

  tick() {
    const ms = Math.max(0, Number(this.dataset.deadline) - performance.now());
    const seconds = Math.ceil(ms / 1000);
    const clock = Math.floor(seconds / 60) + ":" + String(seconds % 60).padStart(2, "0");
    const caption = seconds ? "До потери связи: " + clock : "Срок связи истёк";
    this.title = caption;
    this.dataset.soon = String(seconds <= 30);
    this.style.setProperty("--pulse-fill", Math.min(1, ms / Number(this.dataset.window)) + "turn");
    if (this.dataset.detail === "true") this.textContent = caption;
    else this.setAttribute("aria-label", caption);
  }
}
if (!customElements.get("vera-presence-clock")) customElements.define("vera-presence-clock", PresenceClock);

export function presenceClock(person, detail = false) {
  if (person?.pulseDeadline == null || !person.pulseWindow) return null;
  return h("vera-presence-clock", {
    class: detail ? "am-pulse am-pulse-detail" : "am-pulse",
    role: "timer",
    "data-local": [person.pulseDeadline, person.pulseWindow, detail].join(":"),
    "data-deadline": person.pulseDeadline,
    "data-window": person.pulseWindow,
    "data-detail": detail,
  });
}
