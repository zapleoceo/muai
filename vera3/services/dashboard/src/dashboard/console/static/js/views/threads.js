/** Official Threads connection and the read-only acceptance probe. */
import { api } from "../api.js";
import { h } from "../dom.js";

export function threadsPanel() {
  const status = h("p", {}, "Проверяем подключение Threads…");
  const secret = h("input", {type:"password", autocomplete:"new-password", "aria-label":"Секретный ключ Threads"});
  const result = h("div", {class:"stack", role:"status", "aria-label":"Результат проверки Threads"});
  const connect = h("button", {type:"button", class:"primary", onclick:async () => {
    connect.disabled = true;
    try { location.assign((await api.threadsConnect()).url); }
    catch (error) { result.textContent = error.message; connect.disabled = false; }
  }}, "Подключить Threads");
  const save = h("button", {type:"button", class:"primary", onclick:async () => {
    save.disabled = true;
    try {
      await api.threadsSecret(secret.value);
      secret.value = "";
      await refresh();
    } catch (error) { result.textContent = error.message; }
    finally { save.disabled = false; }
  }}, "Сохранить ключ");
  const probe = h("button", {type:"button", class:"ghost", onclick:async () => {
    probe.disabled = true;
    result.textContent = "Читаем профиль, три последних поста и статистику…";
    try {
      const data = await api.threadsProbe();
      result.replaceChildren(h("p", {}, "Профиль: @" + data.profile.username),
        ...data.posts.map(post => {
          let link = null;
          try {
            const url = new URL(post.permalink);
            if (url.protocol === "https:" && ["threads.net", "www.threads.net", "threads.com", "www.threads.com"].includes(url.hostname))
              link = h("a", {href:url.href, target:"_blank", rel:"noopener noreferrer"}, "Открыть пост в Threads");
          } catch { /* Missing permalinks do not prevent displaying the read result. */ }
          const metrics = (post.insights?.data || []).map(item =>
            item.name + ": " + (item.values?.[0]?.value ?? "—")).join(" · ");
          return h("article", {}, h("p", {}, post.text || "Медиа"), link, h("p", {}, metrics));
        }), h("p", {}, "Проверка чтения выполнена. Постов: " + data.posts.length));
    } catch (error) { result.textContent = error.message; }
    finally { probe.disabled = false; }
  }}, "Проверить профиль и три поста");
  async function refresh() {
    try {
      const data = await api.threadsStatus();
      connect.disabled = !data.configured;
      probe.disabled = !data.connected;
      status.textContent = data.connected
        ? "Threads подключён. Токен действует до " + new Date(data.expires_at * 1000).toLocaleDateString()
        : data.configured ? "Ключ сохранён. Подтвердите вход в Threads." : "Вставьте секретный ключ приложения Threads BEER AI.";
    } catch (error) { status.textContent = error.message; }
  }
  void refresh();
  return h("section", {class:"tile stack"}, h("h2", {}, "Threads"),
    h("p", {}, "Личный профиль владельца. Публикации выходят от его имени."), status,
    h("label", {}, "Секретный ключ приложения Threads", secret), save, connect, probe, result);
}
