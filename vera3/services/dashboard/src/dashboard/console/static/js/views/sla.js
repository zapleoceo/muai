/** Отчёт SLA: доля захватов в пределах порога. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { duration } from "../format.js";
import { liveView } from "../view.js";

const PERIODS = [1, 7, 30];

function figure(value, caption, tone = "") {
  return h("div", { class: `figure ${tone}` }, h("b", {}, value), h("span", { class: "muted" }, caption));
}

export function slaView(root) {
  let days = 7;
  const view = liveView(root, () => api.sla(days), (data) => {
    const share = data.share_pct;
    const tone = share === null ? "" : share >= data.target_pct ? "hit" : "miss";
    const periods = h("div", { class: "toolbar", role: "group", "aria-label": "Период" },
      ...PERIODS.map((n) => h("button", {
        type: "button", "aria-pressed": n === days,
        onclick: () => { days = n; view.refresh(); },
      }, `${n} дн`)));
    const note = data.measured === "first_claim"
      ? "Пока считается первый захват задачи; атомарный office_accept появится с этапом E4."
      : "Считается только успешный office_accept.";
    return [
      periods,
      h("div", { class: "figures" },
        figure(share === null ? "—" : `${share}%`,
          `захвачено за ≤${data.target_s} с, цель ${data.target_pct}%`, tone),
        figure(duration(data.median_s), "медиана"),
        figure(duration(data.p95_s), "p95"),
        figure(`${data.claimed}/${data.total}`, "захвачено / задач")),
      h("p", { class: "muted" }, note),
    ];
  });
  return view;
}
