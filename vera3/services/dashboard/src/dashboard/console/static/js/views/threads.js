/** Личный профиль Threads: официальный вход и проверка чтения. */
import { api } from "../api.js";
import { box, button, fill, getStored, h, remember } from "../kit.js";
import { note, statusMark } from "./connectorRow.js";

const NAME = "threads-name";
const HOSTS = ["threads.net", "www.threads.net", "threads.com", "www.threads.com"];
const METRICS = {views:"Просмотры", likes:"Лайки", replies:"Ответы", reposts:"Репосты", quotes:"Цитаты", shares:"Отправки"};

function postLink(address) {
  try {
    const url = new URL(address);
    if (url.protocol === "https:" && HOSTS.includes(url.hostname))
      return h("a", {href:url.href, target:"_blank", rel:"noopener noreferrer"}, "Открыть в Threads");
  } catch { /* Без ссылки пост всё равно показываем. */ }
  return null;
}

const post = item => h("li", {class:"cn-post"}, h("p", {}, item.text || "Медиа"),
  h("dl", {}, ...(item.insights?.data || []).map(({name, values}) =>
    h("div", {}, h("dt", {}, METRICS[name] || name), h("dd", {}, String(values?.[0]?.value ?? "—"))))),
  postLink(item.permalink));

export function threadsAccount(changed) {
  let status = "checking", configured = null;
  const state = h("div", {class:"stack"}, note("Проверяем подключение…"));
  const result = h("div", {class:"stack", role:"status", "aria-label":"Результат проверки Threads"});
  const secret = h("input", {type:"password", autocomplete:"new-password", required:true, "aria-label":"Секретный ключ Threads"});
  const save = h("button", {type:"submit"}, "Сохранить ключ");
  const keyTitle = h("summary", {});
  const key = h("details", {}, keyTitle, h("form", {class:"connector-form", onsubmit:event => {
    event.preventDefault();
    run(save, async () => {
      await api.threadsSecret(secret.value);
      secret.value = "";
      await refresh();
    });
  }}, h("label", {}, "Секретный ключ приложения", secret), box("toolbar", save)));
  const connect = button("", () => run(connect, async () => location.assign((await api.threadsConnect()).url)));
  const probe = button("Проверить", () => run(probe, async () => {
    result.textContent = "Читаем профиль, три последних поста и статистику…";
    const {profile, posts} = await api.threadsProbe();
    remember(NAME, profile.username);
    changed();
    fill(result, h("h3", {}, "Последние посты @" + profile.username),
      posts.length ? h("ul", {class:"cn-list"}, ...posts.map(post)) : note("Постов пока нет."));
  }), "plain");

  async function run(control, work) {
    control.disabled = true;
    result.replaceChildren();
    try { await work(); } catch (error) { result.textContent = error.message; }
    finally { control.disabled = false; }
  }
  async function refresh() {
    try {
      const data = await api.threadsStatus();
      status = data.connected ? "ok" : data.configured ? "login" : "off";
      fill(state, statusMark(status), h("p", {}, data.connected
        ? "Вход действует до " + new Date(data.expires_at * 1000).toLocaleDateString("ru-RU") + ". Публикации выходят от вашего имени."
        : data.configured ? "Ключ сохранён. Подтвердите вход в Threads."
          : "Вставьте секретный ключ приложения Threads BEER AI."));
      connect.textContent = data.connected ? "Войти заново" : "Войти в Threads";
      connect.className = data.connected ? "plain" : "primary";
      connect.hidden = !data.configured;
      probe.hidden = !data.connected;
      save.className = data.configured ? "plain" : "primary";
      keyTitle.textContent = data.configured ? "Сменить ключ" : "Ключ приложения";
      if (configured !== data.configured) key.open = !data.configured;
      configured = data.configured;
    } catch (error) {
      status = "down";
      fill(state, statusMark(status), h("p", {}, error.message));
    }
    changed();
  }
  void refresh();
  const node = h("div", {class:"stack"}, state, box("toolbar", connect, probe), result, key);
  return {refresh, row:() => {
    const name = getStored(NAME, "");
    return {key:"threads", title:"Threads", sub:name ? "@" + name : "Личный профиль", status, node:() => node};
  }};
}
