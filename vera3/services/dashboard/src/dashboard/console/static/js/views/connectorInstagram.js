/** Owner credentials stay in this form only until the request completes. */
import { exchange, LONG_MS } from "../api.js";
import { h } from "../dom.js";

export function instagramSection() {
  const status = h("p", {role:"status", "aria-label":"Статус Instagram"});
  const username = h("input", {name:"username", autocomplete:"username", required:true,
    "aria-label":"Логин Instagram"});
  const password = h("input", {name:"password", type:"password", autocomplete:"current-password",
    required:true, "aria-label":"Пароль Instagram"});
  const code = h("input", {name:"code", autocomplete:"one-time-code", inputMode:"numeric",
    "aria-label":"Код подтверждения Instagram"});
  const login = h("button", {type:"submit"}, "Войти в Instagram");
  const disconnect = h("button", {type:"button", onclick:() => run("disconnect")}, "Отключить Instagram");
  const form = h("form", {onsubmit:event => {event.preventDefault(); run("login");}},
    h("h2", {}, "Instagram"),
    h("p", {}, "Войдите для работы редактора BEER AI с постами, комментариями и сообщениями. " +
      "Если Instagram запросит проверку, пройдите её в приложении Instagram и повторите вход."),
    h("label", {}, "Логин", username), h("label", {}, "Пароль", password),
    h("label", {}, "Код подтверждения, если запрошен", code), login, disconnect, h("button", {type:"button", onclick:check}, "Проверить статус"), status);
  async function run(action) {
    login.disabled = disconnect.disabled = true;
    try {
      const body = action === "login" ? {username:username.value, password:password.value, code:code.value} : {};
      const {response, body:data} = await exchange("api/connectors/instagram/" + action, {
        method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body)}, {ms:LONG_MS});
      if (!response.ok) throw new Error();
      status.textContent = data.hint || data.error || (data.linked ? "Instagram подключён." : "Instagram отключён.");
    } catch { status.textContent = "Instagram не ответил. Проверьте статус перед повтором."; }
    finally { password.value = code.value = ""; login.disabled = disconnect.disabled = false; }
  }
  async function check() {
    try {
      const {response, body:data} = await exchange("api/connectors/instagram");
      if (!response.ok) throw new Error();
      status.textContent = data.hint || data.error || (data.linked ? "Instagram подключён." : "Войдите в Instagram.");
    } catch { status.textContent = "Статус Instagram недоступен."; }
  }
  check();
  return form;
}
