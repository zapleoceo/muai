/** Subscription sign-ins, unknown holds and the audit log, as the old AIbroker pages. */
import { api, box, button, h, icon, stamp, usd } from "../../studio/ui.js";

const loginStates = {ok:["Вход в порядке", "pk-ok"], logged_out:["Вход потерян", "pk-bad"], broken:["Не работает", "pk-bad"],
  stale:["Воркер молчит", "pk-warn"], unknown:["Нет данных", "pk-warn"]};
const sessionStates = {requested:"Воркер запускает вход…", starting:"Воркер запускает вход…",
  code_submitted:"Код передан, воркер проверяет…", verifying:"Проверяем…", done:"Вход выполнен",
  failed:"Не удалось", expired:"Время вышло", cancelled:"Отменено"};
const polling = new Set(["requested", "starting", "code_submitted", "verifying"]);

function panel(root) {
  const status = h("div", {class:"bl-status", role:"status", "aria-live":"polite"});
  const list = box("pk-list");
  const reload = button("Обновить", null, "bl-reload", "refresh");
  root.replaceChildren(box("bl-content pk", box("bl-actions pk-head", reload), status, list));
  const say = (text, error=false) => { status.textContent = text; status.classList.toggle("bl-error", error); };
  return {status, list, reload, say};
}

export function brokerSubscriptions(root) {
  const {list, reload, say} = panel(root);
  let timer = null, busy = false;
  reload.onclick = () => load();

  function sessionView(a, s) {
    if (!s) return null;
    const out = box("ps-login");
    if (s.wants_code) {
      const code = h("input", {type:"password", required:true, maxLength:4000, spellcheck:false,
        autocomplete:a.provider === "codex-sub" ? "off" : "one-time-code",
        "aria-label":a.provider === "codex-sub" ? "Адрес страницы 127.0.0.1:1455" : "Код входа",
        placeholder:a.provider === "codex-sub" ? "http://127.0.0.1:1455/auth/callback?code=…" : "Код входа"});
      const steps = a.provider === "codex-sub"
        ? ["Войдите в аккаунт ChatGPT, который должен работать в этом слоте.",
           "Браузер попробует открыть 127.0.0.1:1455 и не сможет — так и должно быть. Скопируйте полный адрес этой страницы и вставьте сюда."]
        : ["Войдите в аккаунт Claude, который должен работать в этом слоте.", "Скопируйте код со страницы и вставьте сюда."];
      const form = h("form", {class:"bl-sheet", onsubmit: e => { e.preventDefault(); act("Передаём код…", async () => {
        const value = code.value.trim();
        code.value = "";
        await api("studio/broker/subscriptions/login/" + s.id + "/code", {code: value});
      }); }},
        h("a", {class:"ps-link", href:s.verify_url, target:"_blank", rel:"noopener noreferrer"}, icon("external", 15), "Открыть страницу входа"),
        h("ol", {class:"ps-steps"}, ...steps.map(t => h("li", {}, t))), code,
        box("bl-actions", h("button", {type:"submit", class:"bl-save"}, icon("check"), "Войти")),
        h("small", {}, "Код шифруется только для воркера этого аккаунта и стирается сразу после использования. Действует около 10 минут."));
      out.append(form);
    } else {
      const [text, cls] = s.state === "done" ? [sessionStates.done, "pk-ok"] :
        polling.has(s.state) ? [sessionStates[s.state], ""] : [sessionStates[s.state] || s.state, "pk-bad"];
      out.append(h("small", {class:cls}, text + (s.message ? " · " + s.message : "")));
    }
    if (s.active) out.append(box("bl-actions", button("Отменить вход", () => act("Отменяем…", () =>
      api("studio/broker/subscriptions/login/" + s.id + "/cancel", {})), "", "close")));
    return out;
  }
  function card(a) {
    const [state, cls] = loginStates[a.state] || [a.state, ""];
    return box("pk-card",
      box("bl-row", h("b", {}, a.name + " · " + a.app), h("span", {class:"pk-state " + cls}, state)),
      h("small", {}, [a.email, a.plan, a.provider + "/" + a.account_id].filter(Boolean).join(" · ")),
      h("small", {}, a.reason + " · проверено " + stamp(a.checked_at)),
      sessionView(a, a.session),
      !a.session?.active && box("bl-actions", button("Войти заново", () => {
        if (!window.confirm("Начать повторный вход для " + a.name + "? Работающие задачи этого аккаунта сначала завершатся.")) return;
        act("Запускаем вход…", () => api("studio/broker/subscriptions/" + a.provider + "/" + a.account_id + "/login", {}));
      }, "", "lock")));
  }
  async function act(text, task) {
    if (busy) return;
    busy = true;
    say(text);
    try { await task(); busy = false; await load(); }
    catch (err) { say(err.message, true); busy = false; }
  }
  async function load() {
    clearTimeout(timer);
    if (busy || !list.isConnected) return;
    // Never re-render while the owner types a code.
    if (list.contains(document.activeElement) && document.activeElement.type === "password") return;
    busy = true;
    try {
      const accounts = await api("studio/broker/subscriptions");
      list.replaceChildren(...accounts.map(card));
      say(accounts.length ? "" : "Подписочных аккаунтов нет");
      if (accounts.some(a => polling.has(a.session?.state))) timer = setTimeout(load, 2000);
    } catch (err) { say(err.message, true); }
    finally { busy = false; }
  }
  load();
  return {refresh: ({keepInput} = {}) => { if (!keepInput) return load(); }};
}

export function brokerHolds(root) {
  const {list, reload, say} = panel(root);
  reload.onclick = () => load();
  async function load() {
    say("Загружаем…");
    try {
      const d = await api("studio/broker/holds");
      list.replaceChildren(
        h("p", {class:"ps-warn"}, "Эти резервы учитываются в лимитах. Сверьте данные с провайдером. Здесь только просмотр. Через " +
          d.age_hours + " ч без подтверждения резерв помечается «оценка, не сверено»."),
        ...d.holds.map(x => box("pk-card",
          box("bl-row", h("b", {}, x.project + " · " + usd(x.amount_usd)),
            h("span", {class:"pk-state " + (x.aged || x.undetermined ? "pk-bad" : "pk-warn")},
              x.undetermined ? "Не определён" : x.aged ? "Оценка, не сверено" : "Удержано")),
          h("small", {}, [x.kind, x.model, "задача " + x.job_id, x.provider_ref && "у провайдера " + x.provider_ref]
            .filter(Boolean).join(" · ")),
          h("small", {}, "Вызов " + stamp(x.since)), h("small", {}, x.guidance))));
      say(d.holds.length ? "Открытых резервов " + d.holds.length + " на " + usd(d.total_usd) : "Неясных резервов нет");
    } catch (err) { say(err.message, true); }
  }
  load();
  return {refresh: ({keepInput} = {}) => { if (!keepInput) return load(); }};
}

export function brokerAudit(root) {
  const {list, reload, say} = panel(root);
  const actor = h("input", {type:"search", maxLength:100, placeholder:"Кто: dashboard, console:owner…", "aria-label":"Кто"});
  const action = h("input", {type:"search", maxLength:50, placeholder:"Действие: key., project.…", "aria-label":"Действие"});
  const more = button("Ещё", () => load(next), "", "down");
  let next = null;
  reload.parentElement.replaceChildren(box("rx-bar ps-audit", actor, action, reload));
  reload.onclick = () => load();
  actor.onchange = action.onchange = () => load();
  list.after(more);
  async function load(before = null) {
    say("Загружаем…");
    try {
      const q = new URLSearchParams();
      if (before) q.set("before", before);
      if (actor.value.trim()) q.set("actor", actor.value.trim());
      if (action.value.trim()) q.set("action", action.value.trim());
      const d = await api("studio/broker/audit" + (q.size ? "?" + q : ""));
      const rows = d.entries.map(e => box("pk-card",
        box("bl-row", h("b", {}, e.action), h("small", {}, stamp(e.created_at))),
        h("small", {}, [e.actor, e.target, e.ip].filter(Boolean).join(" · ")),
        Object.keys(e.metadata || {}).length > 0 && h("code", {class:"ps-meta"}, JSON.stringify(e.metadata))));
      if (before) list.append(...rows); else list.replaceChildren(...rows);
      next = d.next_before;
      more.hidden = !next;
      say(list.childElementCount ? "" : "Записей нет");
    } catch (err) { say(err.message, true); }
  }
  load();
  return {refresh: ({keepInput} = {}) => { if (!keepInput) return load(); }};
}
