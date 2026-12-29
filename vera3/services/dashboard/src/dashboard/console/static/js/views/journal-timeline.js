import { api, button, h } from "../kit.js";
import { fill } from "../dom.js";

const PERIODS = { "24h": "24 ч", "7d": "7 д", "30d": "30 д" };
const GROUPS = { actions: "Действия", confirmed: "Подтверждено", problems: "Проблемы" };
const TIME_ZONE = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
const NUMBER = new Intl.NumberFormat("ru-RU");
const PLURAL = new Intl.PluralRules("ru-RU");
const EVENT_WORD = { one: "событие", few: "события", many: "событий", other: "события" };
const DAY = new Intl.DateTimeFormat("ru-RU", { day: "numeric", month: "short" });
const HOUR = new Intl.DateTimeFormat("ru-RU", {
  day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", timeZoneName: "short",
});
const total = (bucket) => Object.keys(GROUPS).reduce((n, key) => n + bucket[key], 0);

export function journalTimeline(onFilter) {
  let period = "24h", query = "", selected = null, epoch = 0;
  const controls = h("div", { class: "jr-periods", role: "group", "aria-label": "Период графика" });
  const count = h("span", { class: "jr-chart-count" });
  const bars = h("div", { class: "jr-bars", role: "group", "aria-label": "Гистограмма событий" });
  const help = h("span", { class: "jr-chart-help" });
  const reset = h("button", { type: "button", class: "jr-chart-reset", hidden: true,
    onclick: () => select(null) }, "Сбросить интервал");
  const legend = h("span", { class: "jr-chart-legend" }, ...Object.entries(GROUPS).map(([key, label]) =>
    h("span", {}, h("i", { class: `jr-segment jr-${key}`, "aria-hidden": "true" }), label)));
  const root = h("section", { class: "jr-timeline", "aria-label": "Активность по времени" },
    h("div", { class: "jr-chart-top" }, controls, count, reset), bars,
    h("div", { class: "jr-chart-bottom" }, legend, help));

  function select(bucket) {
    selected = bucket;
    reset.hidden = !selected;
    for (const bar of bars.querySelectorAll("button")) {
      bar.setAttribute("aria-pressed", String(bar.dataset.start === selected?.from_at));
    }
    onFilter(selected);
  }

  const periods = Object.entries(PERIODS).map(([id, label]) => h("button", { type: "button",
    "aria-pressed": String(id === period), onclick: () => {
      if (period === id) return;
      period = id;
      for (const control of periods) control.setAttribute("aria-pressed", String(control.textContent === label));
      if (selected) select(null);
      void refresh(query);
    } }, label));
  fill(controls, ...periods);

  function draw({ buckets, total: countForPeriod }) {
    count.textContent = `${NUMBER.format(countForPeriod)} ${EVENT_WORD[PLURAL.select(countForPeriod)]}`;
    fill(help);
    if (!countForPeriod) {
      fill(bars, h("span", { class: "jr-chart-state", role: "status" }, "За период событий нет"));
      return;
    }
    const max = Math.max(...buckets.map(total));
    const formatter = period === "24h" ? HOUR : DAY;
    fill(bars, ...buckets.map((bucket) => {
      const time = formatter.format(Date.parse(bucket.from_at));
      const hint = `${time} · ${Object.entries(GROUPS).map(([key, label]) => `${label} ${NUMBER.format(bucket[key])}`).join(" · ")}`;
      const bar = h("button", { type: "button", class: "jr-bar", title: hint, "aria-label": hint,
        "aria-pressed": String(bucket.from_at === selected?.from_at), "data-start": bucket.from_at,
        onclick: () => select(bucket.from_at === selected?.from_at ? null : bucket),
        onpointerenter: () => fill(help, hint), onpointerleave: () => fill(help),
        onfocus: () => fill(help, hint), onblur: () => fill(help) });
      for (const key of Object.keys(GROUPS)) {
        if (!bucket[key]) continue;
        const segment = h("span", { class: `jr-segment jr-${key}`, "aria-hidden": "true" });
        segment.style.height = `${bucket[key] / max * 100}%`;
        bar.append(segment);
      }
      return bar;
    }));
  }

  async function refresh(text) {
    query = text;
    const current = ++epoch;
    bars.setAttribute("aria-busy", "true");
    try {
      const data = await api("office/journal/timeline?" + new URLSearchParams({ period, tz: TIME_ZONE, q: query }));
      if (epoch === current) draw(data);
    } catch (error) {
      if (epoch !== current) return;
      fill(count);
      fill(help);
      fill(bars, h("span", { class: "jr-chart-state", role: "status", title: error.message },
        "График недоступен", " ", button("Обновить график", () => void refresh(query), "text")));
    } finally {
      if (epoch === current) bars.removeAttribute("aria-busy");
    }
  }

  return { root, refresh };
}
