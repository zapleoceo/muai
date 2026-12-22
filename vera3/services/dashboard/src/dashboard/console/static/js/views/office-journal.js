import { api, box, button, h, sub } from "../kit.js";

const DATE = new Intl.DateTimeFormat("ru-RU", { dateStyle: "short", timeStyle: "medium" });
const USD = new Intl.NumberFormat("ru-RU", { style: "currency", currency: "USD", maximumFractionDigits: 6 });
const time = value => DATE.format(new Date(value));
const periods = [["24h","24 ч"],["7d","7 дней"],["30d","30 дней"],["60d","60 дней"]];
const unknown = "Не зафиксировано";

function field(name, value) {
  return value == null ? null : box("oj-field", h("dt", {}, name), h("dd", {}, value));
}

function entry(item) {
  const ref = item.reference;
  const url = ref?.inbox ? "#event:" + ref.inbox
    : ref?.task ? "#task:" + encodeURIComponent(ref.room) + ":" + encodeURIComponent(ref.task) : null;
  const following = item.following || [];
  return h("details", {class:"oj-entry"},
    h("summary", {}, h("time", {datetime:item.at}, time(item.at)),
      box("oj-activity", h("strong", {}, item.action), sub(item.subject)),
      box("oj-agent", h("strong", {}, item.agent), sub(item.model || unknown), sub(item.role || unknown)),
      h("span", {class:"oj-result"}, item.result || "—")),
    box("oj-details", h("dl", {}, field("Основание", item.reason), field("Ответ", item.answer),
       field("Ошибка", item.error), field("Источник", url ? h("a", {href:url}, ref.inbox ? "Открыть входящее" : "Открыть задачу") : "Нет ссылки в журнале")),
      h("h3", {}, "Следующие события"),
      following.length ? h("ol", {}, ...following.map(e => h("li", {},
        h("time", {datetime:e.at}, time(e.at)), " · ", e.action))) : sub("Не зафиксированы в этой выборке."),
      item.following_limited ? sub("Продолжение может быть неполным: предел журнала.") : null));
}

function counters(data) {
  return box("oj-counters",
    box("oj-counter", sub("Отдел не нашёлся"), h("strong", {}, data.unmatched ?? "—"),
      sub("Только неназначенные события, связанные с доступными карточками Офиса.")),
    box("oj-counter", h("details", {}, h("summary", {}, "Подтверждённые расходы по агентам"),
      data.costs.length ? h("ul", {}, ...data.costs.map(r=>h("li", {},
        h("strong", {}, r.agent), r.role ? " · " + r.role : "", " · ", r.priced ? USD.format(r.usd) : "стоимость неизвестна",
        r.unknown ? " · без суммы: " + r.unknown : ""))) : sub("Нет связанных с доступными карточками подтверждённых квитанций в выборке."),
      data.costs_limited ? sub("Выборка затрат неполна: показаны только последние подтверждённые записи.") : null)));
}

export function officeJournalView(root) {
  const content = box("oj-content");
  const status = h("div", {role:"status",class:"oj-status"});
  const period = h("select", {"aria-label":"Период"}, ...periods.map(([value,label])=>h("option", {value},label)));
  period.value = "7d";
  const agent = h("input", {type:"search", placeholder:"Например, dot", maxlength:96});
  const task = h("input", {type:"search", placeholder:"Точный ID задачи", maxlength:96});
  let epoch = 0;
  const form = h("form", {class:"oj-filters"}, h("label", {}, "Период", period),
    h("label", {}, "Агент", agent), h("label", {}, "Задача", task),
    h("button", {type:"submit"}, "Показать"), button("Сбросить", () => {
      period.value = "7d"; agent.value = ""; task.value = ""; refresh();
    }));
  form.addEventListener("submit", e=>{e.preventDefault(); refresh();});
  period.addEventListener("change", refresh);
  root.replaceChildren(box("page oj-page",
    box("oj-top", sub("ОФИС / ИСТОРИЯ"), h("h1", {}, "Журнал работы"),
      sub("Последние 60 дней · время устройства · без удаления истории")),
    form, status, content));

  async function refresh() {
    const mine = ++epoch;
    status.textContent = "Загружаю факты журнала…";
    try {
      const q = new URLSearchParams({period:period.value, agent:agent.value.trim(), task:task.value.trim()});
      const data = await api("office/journal?" + q.toString());
      if (mine !== epoch) return;
      status.textContent = data.limited ? "Показаны последние 120 записей. Сузьте период или выберите агента либо задачу."
        : "Найдено записей: " + data.items.length;
      content.replaceChildren(counters(data), ...data.items.map(entry));
      if (!data.items.length) content.append(sub("Нет зарегистрированных событий в этой выборке."));
    } catch {
      if (mine !== epoch) return;
      status.textContent = "Журнал недоступен.";
      content.replaceChildren(button("Повторить", refresh));
    }
  }

  refresh();
  return {refresh};
}
