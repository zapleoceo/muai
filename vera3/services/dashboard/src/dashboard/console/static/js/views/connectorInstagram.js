/** Instagram: вход по cookies браузера, где владелец уже вошёл. Вставленное живёт в поле до ответа. */
import { exchange, LONG_MS } from "../api.js";
import { box, button, fill, h } from "../kit.js";
import { note, question } from "./connectorRow.js";

const STATUS = {connected:"ok", new:"off", challenge:"login", expired:"login", refused:"login", unavailable:"unknown"};

export function instagramAccount(changed) {
  let status = "checking", linked = null;
  const state = h("div", {class:"stack", role:"status", "aria-label":"Статус Instagram"}, note("Проверяем подключение…"));
  const cookies = h("input", {name:"cookies", type:"password", autocomplete:"off", spellcheck:false, required:true,
    "aria-label":"Cookies Instagram"});
  const login = h("button", {type:"submit"}, "Подключить");
  const again = h("summary", {});
  const entry = h("details", {}, again, h("form", {class:"connector-form", onsubmit:event => {
    event.preventDefault();
    run("login", {cookies:cookies.value});
  }},
    h("ol", {class:"cn-steps"},
      h("li", {}, "На компьютере откройте ", h("a", {href:"https://www.instagram.com/", target:"_blank", rel:"noreferrer"}, "instagram.com"), ", где вы уже вошли."),
      h("li", {}, "Нажмите F12, затем Application → Cookies → https://www.instagram.com."),
      h("li", {}, "Скопируйте значение строки sessionid и вставьте сюда.")),
    h("label", {}, "sessionid или все cookies сразу", cookies), box("toolbar", login),
    note("Пароль и код не нужны. Не выходите из Instagram в этом браузере: выход закроет доступ и Вере.")));
  const check = button("Проверить", () => refresh(), "plain");
  const disconnect = button("Отключить", () => ask(true), "plain danger");
  const cancel = button("Отмена", () => ask(false), "plain");
  const asked = question("Отключить Instagram?", "Вера забудет этот вход. Посты и переписка в Instagram останутся.", cancel,
    button("Подтвердить отключение", () => { ask(false); run("disconnect"); }, "plain danger"));
  const actions = box("toolbar", check, disconnect);
  asked.hidden = true;

  function ask(on) {
    asked.hidden = !on;
    actions.hidden = on;
    (on ? cancel : disconnect).focus();
  }
  function show(next, text) {
    status = next;
    const on = next === "ok";
    fill(state, text && h("p", {}, text));
    disconnect.hidden = !on && next !== "down";
    login.className = on ? "plain" : "primary";
    again.textContent = on ? "Войти заново" : "Вход";
    if (linked !== on) entry.open = !on;
    linked = on;
    changed();
  }
  const read = data => show(STATUS[data.state] ?? "down", data.hint || data.error || (data.linked
    ? "Агенты работают с постами, комментариями и сообщениями от вашего имени."
    : "Войдите, чтобы агенты работали с постами, комментариями и сообщениями."));
  async function run(action, body = {}) {
    login.disabled = disconnect.disabled = true;
    try {
      const {response, body:data} = await exchange("api/connectors/instagram/" + action, {
        method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body)}, {ms:LONG_MS});
      if (response.status === 400) return fill(state, h("p", {class:"error"}, data.detail));
      if (!response.ok) throw new Error();
      read(data);
    } catch { show("down", "Instagram не ответил. Проверьте статус перед повтором."); }
    finally { cookies.value = ""; login.disabled = disconnect.disabled = false; }
  }
  async function refresh() {
    try {
      const {response, body:data} = await exchange("api/connectors/instagram");
      if (!response.ok) throw new Error();
      read(data);
    } catch { show("unknown", "Вера не успела прочитать состояние. Нажмите «Проверить»."); }
  }
  void refresh();
  const node = h("div", {class:"stack"}, state, actions, asked, entry);
  return {refresh, row:() => ({key:"instagram", title:"Instagram", sub:"Личный профиль", status, node:() => node})};
}
