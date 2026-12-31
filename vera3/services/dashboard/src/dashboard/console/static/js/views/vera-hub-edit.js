/** Хаб MCP: правка апстримов и агентов. Секрет апстрима не читается, токен агента показывается один раз. */
import { LONG_MS } from "../api.js";
import { api, box, button, form, h, hide, input, label, modal, select, sub, toast } from "../kit.js";
import { invalidate } from "../store.js";
import { forgetButton, saveAndCheck } from "./hub-save.js";

const AUTH = [["none", "без ключа"], ["bearer", "Bearer"], ["header", "свой заголовок"], ["url", "ключ в адресе"], ["env", "переменная окружения"], ["oauth", "вход через браузер"]];
const SOURCE_NAMES = {
  "releases.ubuntu.com": "Ubuntu Releases", "cdimage.debian.org": "Debian CD",
  "thepiratebay.org": "The Pirate Bay", "uindex.org": "UIndex", "1337x.to": "1337x",
};
const GUIDES = {
  "personal/telegram": "Служебный ключ задаёт оператор хаба. Когда ключ сохранён, включите коннектор. Используется серверная сессия Telegram Веры.",
  "personal/google": "Выберите личный аккаунт Google. Для чтения событий основного календаря нужно отдельное разрешение. Повторно подключать Gmail не нужно.",
  "itstep/atlassian": "Ключ не нужен. Откройте «Параметры сервера», впишите адрес https://mcp.atlassian.com/v2/mcp, выберите тип ключа «вход через браузер», отметьте «Включён» и сохраните. Затем нажмите «Войти через браузер».",
};

export const hubNeedsSetup = item => item.enabled && ["off", "no_secret"].includes(item.state);

/** Слово состояния сервера и пояснение к нему. */
export function hubStatus(item) {
  if (!item.enabled) return ["off", "Выключен"];
  if (item.state === "ok") return ["ok", "Подключён"];
  if (item.state === "pending") return ["checking", "Ещё нет проверки"];
  if (item.state === "off") return ["login", "Не настроен"];
  if (item.state !== "no_secret") return ["down", "Не отвечает"];
  return ["login", !item.login ? "Нужен ключ" : /заново/.test(item.error) ? "Нужно войти заново" : "Нужно войти"];
}

/** Вкладку открываем до запроса: после ответа браузер счёл бы её всплывающим окном. */
export function loginButton(item, text = "Войти через браузер", cls = "primary", appId = null) {
  const control = button(text, async () => {
    const tab = window.open("about:blank", "_blank");
    if (tab) tab.opener = null;
    control.disabled = true;
    try {
      const meta_app_id = appId?.value.trim();
      const { url } = await api("vera/hub/oauth/start", {id: item.id, ...(meta_app_id ? {meta_app_id} : {})}, {ms: LONG_MS});
      (tab || window).location.assign(url);
    } catch (error) { tab?.close(); toast(error.message); }
    finally { control.disabled = false; }
  }, cls);
  return control;
}

function connectionGuide(item) {
  if (!item) return null;
  if (item.login && ["https://mcp.facebook.com/ads", "https://mcp.facebook.com/ads/"].includes(item.url)) {
    const appId = input("Пусто: использовать сохранённый App ID или автоматическую регистрацию",
      {inputMode: "numeric", maxLength: 32, autocomplete: "off"});
    return box("stack", label("Meta App ID", appId),
      sub("Укажите ID своего приложения для входа через Meta. Доступ сменится после подтверждения в Meta."),
      loginButton(item, "Войти через браузер", "primary", appId));
  }
  if (item.login) return box("stack",
    sub("Откроется страница сервиса. Проверьте список прав и подтвердите доступ. Ключ вводить не нужно."), loginButton(item));
  const guide = GUIDES[`${item.project}/${item.slug}`] ||
    (item.auth_kind === "none" ? "Проверьте адрес сервера и включите коннектор."
      : "Возьмите ключ в настройках сервиса или у администратора. Введите его в поле «Секрет».");
  return box("stack", sub(guide), item.setup_url &&
    h("a", {href: item.setup_url, target: "_blank", rel: "noreferrer"}, "Подключить Gmail в браузере"),
    item.calendar_setup_url && h("a", {href: item.calendar_setup_url, target: "_blank", rel: "noreferrer"},
      "Подключить Google Календарь для чтения"));
}

export async function openHubConnector(item, done) {
  try {
    const data = await api("vera/hub/admin");
    const stored = data.upstreams.find(u => u.personal_hub !== false && u.project === item.project && u.slug === item.slug);
    if (stored) upstreamForm(stored, data, done);
    else toast("Коннектор отсутствует в личном хабе.");
  } catch (error) { toast(error.message); }
}

export function hubSwitch(item, done) {
  const control = button(item.enabled ? "Выключить" : "Включить", async () => {
    control.disabled = true;
    try {
      await api("vera/hub/upstream/enabled", {project: item.project, slug: item.slug, enabled: !item.enabled});
      invalidate();
      await done();
    } catch (error) { toast(error.message); }
    finally { control.disabled = false; }
  }, item.enabled ? "plain danger" : "primary");
  return control;
}

function tokenWindow(name, token) {
  modal(`Токен агента ${name}`, h("p", {}, "Скопируйте токен сейчас: потом его не показать, остаётся только начало."),
    h("input", { readOnly: true, value: token, "aria-label": "Токен", onfocus: (e) => e.target.select() }),
    box("toolbar", button("Скопировать", async () => {
      try { await navigator.clipboard.writeText(token); toast("Скопировано"); } catch { toast("Не вышло скопировать: выделите и скопируйте вручную"); }
    }, "plain"), button("Готово", hide, "primary")));
}

export async function addConnector(done) {
  try { upstreamForm(null, await api("vera/hub/admin"), done); }
  catch (error) { toast(error.message); }
}

export function addCategory(done) {
  const id = input("Например, money", { required: true, maxLength: 16, pattern: "[a-z][a-z0-9]{1,15}" });
  const title = input("Название", { required: true, maxLength: 64 });
  modal("Новая категория", form("Добавить", async close => {
    const key = id.value.trim();
    if ((await api("vera/hub/admin")).categories.some(c => c.id === key)) throw new Error("Этот код уже используется");
    await api("hub/categories", {id: key, title: title.value.trim()});
    if (close()) await done();
  }, label("Код категории", id), label("Название", title)));
}

function upstreamForm(item, {projects, categories = []}, done, saved) {
  const category = select([["", "Без категории"], ...categories.map(c => [c.id, c.title])], item?.category_id ?? "");
  const f = { project: select(projects.map((p) => [p.key, p.title]), item?.project ?? "vera"), slug: input("slug: a-z, 2–16", { value: item?.slug ?? "", maxLength: 16, required: true }),
    title: input("Название", { value: item?.title ?? "", maxLength: 128 }), transport: select([["http", "http"], ["stdio", "stdio"]], item?.transport ?? "http"),
    url: input("https://…", { value: item?.url ?? "", maxLength: 2000 }),
    command: h("textarea", { rows: 3, maxLength: 2000, placeholder: item?.has_command ? "Задана. Оставьте пустым, чтобы не менять" : "команда, по одному аргументу в строке" }),
    auth_kind: select(AUTH, item?.auth_kind ?? "none"), auth_header: input(item?.has_auth_header ? "Задан. Оставьте пустым, чтобы не менять" : "заголовок или переменная", { maxLength: 64 }),
    secret: input(item?.has_secret ? "Ключ сохранён. Чтобы заменить, вставьте новый" : "Секрет", { type: "password", autocomplete: "off", maxLength: 2000 }),
    enabled: h("input", { type: "checkbox", checked: item?.enabled ?? true }),
    hint: input(item?.has_hint ? "Задана. Оставьте пустым, чтобы не менять" : "Подсказка агентам"),
    timeout: input("30", { type: "number", min: 1, max: 120, value: item?.timeout_s ?? 30 }), max: input("4", { type: "number", min: 1, max: 16, value: item?.max_concurrency ?? 4 }) };
  const priorities = new Map();
  const order = item?.torrent_sources ?? item?.supported_sources ?? [];
  for (const source of item?.supported_sources ?? []) {
    const rank = order.indexOf(source) + 1;
    priorities.set(source, input("", {type: "number", min: 0, max: 5, value: rank, required: true}));
  }
  const options = [label("Проект", f.project), label("Короткое имя", f.slug), label("Название", f.title),
    label("Категория", category), label("Протокол", f.transport), label("Адрес (для http)", f.url), label("Команда (для stdio)", f.command),
    label("Тип ключа", f.auth_kind), label("Заголовок или переменная", f.auth_header), label("Подсказка", f.hint),
    label("Таймаут, с", f.timeout), label("Одновременно", f.max)];
  const advanced = item ? h("details", {}, h("summary", {}, "Параметры сервера"), box("stack", ...options))
    : box("stack", ...options);
  modal(item ? `Сервер ${item.project}/${item.slug}` : "Новый сервер", form("Сохранить", async (close) => {
    const ranked = [...priorities].filter(([, field]) => Number(field.value) > 0)
      .sort((a, b) => Number(a[1].value) - Number(b[1].value));
    if (new Set(ranked.map(([, field]) => Number(field.value))).size !== ranked.length)
      throw new Error("У включённых источников должны быть разные приоритеты");
    const result = await saveAndCheck({ ...(item ? { id: item.id } : {}), project: f.project.value, slug: f.slug.value.trim().toLowerCase(), title: f.title.value.trim(),
      ...(item && !category.value && category.selectedIndex < 0 ? {} : {category_id: category.value || null}),
      transport: f.transport.value, url: f.url.value.trim(), auth_kind: f.auth_kind.value,
      ...(f.command.value.trim() ? { command: f.command.value } : item ? {} : { command: "" }),
      ...(f.auth_header.value.trim() ? { auth_header: f.auth_header.value.trim() } : item ? {} : { auth_header: "" }),
      ...(f.hint.value.trim() ? { hint: f.hint.value.trim() } : item ? {} : { hint: "" }),
      enabled: f.enabled.checked, timeout_s: Number(f.timeout.value) || 30, max_concurrency: Number(f.max.value) || 4,
      ...(priorities.size ? {torrent_sources: ranked.map(([source]) => source)} : {}),
      secret: f.secret.value });
    if (close()) {
      if (result.row) upstreamForm(result.row, result.data, done, result);
      else toast(result.text, result.tone);
    }
    done();
  }, saved && h("p", {class: saved.tone === "error" ? "error" : null, role: "status"}, saved.text), connectionGuide(item),
  priorities.size > 0 && box("stack", sub("Приоритет источника от 1 до 5. Ноль выключает источник."),
    ...[...priorities].map(([source, field]) => label(SOURCE_NAMES[source] ?? source, field))), !item && advanced, !item?.login && label("Секрет", f.secret),
  item?.has_secret && box("toolbar", forgetButton(item, done)), label("Включён", f.enabled), item && advanced));
}

export function agentForm(item, done) {
  const name = input("Имя: a-z, 2–32", { value: item?.name ?? "", maxLength: 32, required: true, disabled: Boolean(item) });
  const note = input(item ? "Пусто: оставить прежнюю" : "Заметка");
  const enabled = h("input", { type: "checkbox", checked: item?.enabled ?? true });
  modal(item ? `Агент ${item.name}` : "Новый агент", form("Сохранить", async (close) => {
    const result = await api("vera/hub/agent", { ...(item ? { id: item.id, enabled: enabled.checked } : { name: name.value.trim() }), ...(note.value.trim() ? { note: note.value.trim() } : {}) });
    if (close()) { done(name.value.trim()); if (result.token) tokenWindow(name.value.trim(), result.token); else toast("Сохранено"); }
  }, label("Имя", name), item && label("Включён", enabled), label("Заметка", note)));
}

export function rotateHubToken(a, load) {
  // Повтор после «ответа нет» вернёт тот же токен, а не выдаст ещё один.
  const request_id = crypto.randomUUID().replaceAll("-", "");
  modal("Новый токен для " + a.name, h("p", {}, "Старый токен перестанет работать сразу."),
    form("Выдать новый токен", async (close) => {
      const result = await api("vera/hub/agent/rotate", { id: a.id, request_id });
      if (close()) { tokenWindow(a.name, result.token); load(); }
    }, sub("Подтвердите замену")));
}
