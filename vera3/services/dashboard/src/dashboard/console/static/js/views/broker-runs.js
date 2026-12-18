/** Requests of every Broker project, as the old Requests page: filters, queue, one card, CSV. */
import { api, box, button, h, icon, number, stamp, usd } from "../../studio/ui.js";

const base = "studio/broker/runs";
const states = {ok:"Готово", failed:"Ошибка", pending:"В очереди", running:"В работе", cancelled:"Отменён"};
const kinds = {job:"Очередь", direct:"Прямой", agent:"Агент"};
const ranges = [["today", "Сегодня"], ["7d", "7 дней"], ["30d", "30 дней"], ["all", "Всё время"]];
const sorts = [["time", "По времени"], ["cost", "По цене"], ["latency", "По задержке"], ["tokens", "По токенам"]];
const blank = () => ({range:"7d", project:"", status:"", type:"", provider:"", capability:"", q:"", sort:"time"});
const tz = () => Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
const tagClass = s => s === "ok" ? "pk-ok" : s === "failed" ? "pk-bad" : "";

function query(f, page) {
  const q = new URLSearchParams({tz: tz()});
  for (const [k, v] of Object.entries(f)) if (v) q.set(k, v);
  if (page) q.set("page", String(page));
  return q.toString();
}

function select(label, entries, value, onchange) {
  const el = h("select", {"aria-label":label, onchange: () => onchange(el.value)},
    ...entries.map(([v, t]) => h("option", {value:v}, t)));
  el.value = value;
  return el;
}

function facts(rows) {
  return box("rx-facts", ...rows.filter(([, v]) => v != null && v !== "" && v !== "—")
    .map(([k, v]) => box("bl-row", h("span", {}, k), h("b", {}, String(v)))));
}

export function brokerRuns(root) {
  let f = blank(), page = 0, choices = null, busy = false, again = false;
  const status = h("div", {class:"bl-status", role:"status", "aria-live":"polite"});
  const strip = box("rx-strip"), bar = box("rx-bar"), list = box("pk-list rx-list"), pager = box("bl-actions rx-pager");
  const csv = h("a", {class:"ps-link", download:"aibroker-requests.csv"}, icon("down", 15), "CSV");
  const view = box("bl-content rx", strip, bar, box("bl-actions pk-head", csv,
    button("Сбросить", () => { f = blank(); page = 0; load(); }, "", "refresh")), status, list, pager);
  root.replaceChildren(view);

  function say(text, error=false) { status.textContent = text; status.classList.toggle("bl-error", error); }
  function set(key, value) { f[key] = value; page = 0; load(); }
  function filters() {
    const options = (all, values, names = {}) => [["", all], ...values.map(v => [String(v), names[v] || String(v)])];
    const search = h("input", {type:"search", value:f.q, placeholder:"ID запроса или job-…", "aria-label":"Поиск по ID",
      onchange: () => set("q", search.value.trim())});
    bar.replaceChildren(
      select("Период", ranges, f.range, v => set("range", v)),
      select("Проект", options("Все проекты", choices.projects.map(p => p.id),
        Object.fromEntries(choices.projects.map(p => [p.id, p.name]))), f.project, v => set("project", v)),
      select("Статус", options("Все статусы", choices.statuses, states), f.status, v => set("status", v)),
      select("Тип", options("Все типы", choices.kinds, kinds), f.type, v => set("type", v)),
      select("Провайдер", options("Все провайдеры", choices.providers), f.provider, v => set("provider", v)),
      select("Операция", options("Все операции", choices.capabilities), f.capability, v => set("capability", v)),
      select("Сортировка", sorts, f.sort, v => set("sort", v)), search);
    const q = choices.queue, by = q.by_status || {};
    const tile = (title, n, st, range, bad) => h("button", {type:"button", class:bad ? "pk-bad" : "",
      "aria-pressed":String(f.type === "job" && f.status === st),
      onclick: () => { f = {...blank(), type:"job", status:st, range}; page = 0; load(); }},
      h("small", {}, title), h("strong", {}, number(n)));
    strip.replaceChildren(tile("Ждут", by.pending || 0, "pending", "all"),
      tile("В работе", by.running || 0, "running", "all"),
      tile("Сбои за 24 ч", q.failed_24h || 0, "failed", "7d", q.failed_24h > 0));
  }
  function row(r) {
    const title = (r.is_job ? r.ref : "№" + r.ref) + " · " + (r.project || "проект удалён");
    const line = [r.capability, r.model_served || r.model, r.provider].filter(Boolean).join(" · ");
    const nums = [stamp(r.created_at), usd(r.cost_usd), r.tokens_in != null ? number(r.tokens_in) + " / " +
      number(r.tokens_out) + " ток." : null, r.latency_ms != null ? number(r.latency_ms) + " мс" : null,
      r.tries > 1 ? "попыток " + r.tries : null].filter(Boolean).join(" · ");
    return h("button", {type:"button", class:"pk-card rx-row", onclick: () => card(r.ref)},
      box("bl-row", h("b", {}, title), h("span", {class:"pk-state " + tagClass(r.state)},
        (states[r.state] || r.state) + (r.is_agent ? " · агент" : r.is_job ? " · очередь" : ""))),
      line && h("small", {}, line), h("small", {}, nums),
      (r.error_label || r.job_error) && h("small", {class:"pk-bad"}, r.error_label || r.job_error));
  }
  async function load() {
    if (busy) { again = true; return; }
    busy = true;
    again = false;
    say("Загружаем запросы…");
    try {
      choices ??= await api(base + "/filters");
      filters();
      const data = await api(base + "?" + query(f, page));
      csv.href = "api/" + base + ".csv?" + query(f);
      list.replaceChildren(...data.runs.map(row));
      pager.replaceChildren(page > 0 ? button("Назад", () => { page--; load(); }, "") : "",
        h("small", {}, "Страница " + (page + 1)),
        data.has_more ? button("Дальше", () => { page++; load(); }, "", "next") : "");
      say(data.runs.length ? "" : "Нет запросов по этим условиям");
    } catch (err) { say(err.message, true); }
    finally { busy = false; if (again) load(); }
  }
  async function card(ref) {
    const back = button("К списку", () => { root.replaceChildren(view); }, "", "close");
    const slot = box("bl-sheet rx-card", h("h3", {}, "Запрос " + ref), h("small", {}, "Загружаем…"));
    root.replaceChildren(box("bl-content rx", box("bl-actions pk-head", back), slot));
    try {
      const d = await api(base + "/" + encodeURIComponent(ref)), s = d.summary, j = d.job;
      slot.replaceChildren(h("h3", {}, "Запрос " + (s.request_id || ref)),
        facts([["Проект", s.project], ["Статус", states[s.state] || s.state], ["Тип", s.is_agent ? "Агент" : s.is_job ? "Очередь" : "Прямой"],
          ["Операция", s.capability], ["Сценарий", s.workflow], ["Провайдер", s.provider], ["Модель", s.model],
          ["Ответила модель", s.model_served], ["Ключ", s.key_label], ["Создан", stamp(s.created_at)],
          ["Ожидание, мс", s.wait_ms != null ? number(s.wait_ms) : null], ["Задержка, мс", number(s.latency_ms)],
          ["Токены вход / выход", number(s.tokens_in) + " / " + number(s.tokens_out)],
          ["Кэш чтение / запись", number(s.cache_read_tokens) + " / " + number(s.cache_write_tokens)],
          ["Стоимость", usd(s.cost_usd)], ["Попыток", s.tries], ["Метки", Object.entries(s.labels || {}).map(x => x.join("=")).join(", ")]]),
        j && box("pk-card", h("b", {}, "Задача очереди №" + j.id),
          facts([["Статус", j.status], ["Повторов", j.retry_count], ["Поставлена", stamp(j.created_at)],
            ["Начата", stamp(j.started_at)], ["Завершена", stamp(j.completed_at)]]),
          j.error_message && h("small", {class:"pk-bad"}, j.error_message)),
        h("h3", {}, "Попытки · " + d.attempts.length),
        ...d.attempts.map((a, i) => box("pk-card",
          box("bl-row", h("b", {}, (i + 1) + ". " + [a.provider, a.model_served || a.model].filter(Boolean).join(" · ")),
            h("span", {class:"pk-state " + (a.status === "ok" ? "pk-ok" : "pk-bad")}, a.status === "ok" ? "Успех" : "Ошибка")),
          h("small", {}, [stamp(a.created_at), a.key_label && "ключ " + a.key_label, usd(a.cost_usd),
            a.latency_ms != null && number(a.latency_ms) + " мс"].filter(Boolean).join(" · ")),
          (a.error_label || a.http_status) && h("small", {class:"pk-bad"},
            [a.error_label, a.http_status && "HTTP " + a.http_status, a.error_kind].filter(Boolean).join(" · ")))));
    } catch (err) {
      slot.replaceChildren(h("h3", {}, "Запрос " + ref), h("div", {class:"bl-status bl-error"}, err.message));
    }
  }
  load();
  return {refresh: ({keepInput} = {}) => { if (!keepInput && view.isConnected) return load(); }};
}
