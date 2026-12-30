/** Owner credentials stay in this form only until the request completes. */
import { exchange, LONG_MS } from "../api.js";
import { box, button, fill, h } from "../kit.js";
import { note } from "./connectorRow.js";

const STATUS = {connected:"ok", new:"off", challenge:"login", two_factor:"login", expired:"login"};

export function instagramAccount(changed) {
  let status = "checking", linked = null;
  const state = h("div", {class:"stack", role:"status", "aria-label":"Статус Instagram"}, note("Проверяем подключение…"));
  const username = h("input", {name:"username", autocomplete:"username", required:true, "aria-label":"Логин Instagram"});
  const password = h("input", {name:"password", type:"password", autocomplete:"current-password",
    required:true, "aria-label":"Пароль Instagram"});
  const code = h("input", {name:"code", autocomplete:"one-time-code", inputMode:"numeric",
    "aria-label":"Код подтверждения Instagram"});
  const login = h("button", {type:"submit"}, "Войти в Instagram");
  const again = h("summary", {});
  const entry = h("details", {}, again, h("form", {class:"connector-form", onsubmit:event => {event.preventDefault(); run("login");}},
    h("label", {}, "Логин", username), h("label", {}, "Пароль", password),
    h("label", {}, "Код подтверждения, если запрошен", code), box("toolbar", login),
    note("Если Instagram запросит проверку, пройдите её в приложении Instagram и повторите вход.")));
  const disconnect = button("Отключить Instagram", () => run("disconnect"), "plain danger");
  const check = button("Проверить", () => refresh(), "plain");

  function show(next, text) {
    status = next;
    const on = next === "ok";
    fill(state, text && h("p", {}, text));
    disconnect.hidden = next === "off" || next === "login";
    login.className = on ? "plain" : "primary";
    again.textContent = on ? "Войти заново" : "Вход";
    if (linked !== on) entry.open = !on;
    linked = on;
    changed();
  }
  const read = data => show(STATUS[data.state] ?? "down", // Форма входа уже на экране: просить войти словами незачем.
    data.state === "expired" ? "" : data.hint || data.error || (data.linked
    ? "Агенты работают с постами, комментариями и сообщениями от вашего имени."
    : "Войдите, чтобы агенты работали с постами, комментариями и сообщениями."));
  async function run(action) {
    login.disabled = disconnect.disabled = true;
    try {
      const body = action === "login" ? {username:username.value, password:password.value, code:code.value} : {};
      const {response, body:data} = await exchange("api/connectors/instagram/" + action, {
        method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body)}, {ms:LONG_MS});
      if (!response.ok) throw new Error();
      read(data);
    } catch { show("down", "Instagram не ответил. Проверьте статус перед повтором."); }
    finally { password.value = code.value = ""; login.disabled = disconnect.disabled = false; }
  }
  async function refresh() {
    try {
      const {response, body:data} = await exchange("api/connectors/instagram");
      if (!response.ok) throw new Error();
      read(data);
    } catch { show("down", "Статус Instagram недоступен."); }
  }
  void refresh();
  const node = h("div", {class:"stack"}, state, box("toolbar", check, disconnect), entry);
  return {refresh, row:() => ({key:"instagram", title:"Instagram", sub:"Личный профиль", status, node:() => node})};
}
