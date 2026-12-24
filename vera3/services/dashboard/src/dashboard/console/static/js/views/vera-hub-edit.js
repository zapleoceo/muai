/** Хаб MCP: правка апстримов и агентов. Секрет апстрима не читается, токен агента показывается один раз. */
import { api, box, button, form, h, hide, input, label, modal, select, span, sub, toast } from "../kit.js";
import { invalidate } from "../store.js";
import { forgetButton, saveAndCheck } from "./hub-save.js";

const AUTH = [["none", "без ключа"], ["bearer", "Bearer"], ["header", "свой заголовок"], ["url", "ключ в адресе"], ["env", "переменная окружения"], ["oauth", "вход через браузер"]];
const GUIDES = {
  "personal/telegram": "Служебный ключ задаёт оператор хаба. Когда ключ сохранён, включите коннектор. Используется серверная сессия Telegram Веры.",
  "personal/google": "Выберите личный аккаунт Google. Для чтения событий основного календаря нужно отдельное разрешение. Повторно подключать Gmail не нужно.",
  "itstep/atlassian": "Ключ не нужен. Откройте «Параметры сервера», впишите адрес https://mcp.atlassian.com/v2/mcp, выберите тип ключа «вход через браузер», отметьте «Включён» и сохраните. Затем нажмите «Войти через браузер».",
};

export const hubNeedsSetup = item => item.enabled && ["off", "no_secret"].includes(item.state);

export function hubConnectionStatus(item) {
  const labels = {off: "Не настроен", no_secret: "Нужен ключ", pending: "Ещё нет проверки", ok: "Активен", down: "Не активен"};
  const active = item.enabled && item.state === "ok";
  const word = item.login && item.state === "no_secret" ? (/заново/.test(item.error) ? "Нужно войти заново" : "Нужно войти")
    : labels[item.state];
  const label = item.enabled ? (word || "Не активен") : "Не активен";
  return box("row wrap", span(item.enabled ? "Включён" : "Выключен", "tag"),
    span(label, "tag" + (active ? " ok" : "")));
}

/** Вкладку открываем до запроса: после ответа браузер счёл бы её всплывающим окном. */
function loginButton(item) {
  const control = button("Войти через браузер", async () => {
    const tab = window.open("about:blank", "_blank");
    if (tab) tab.opener = null;
    control.disabled = true;
    try {
      const { url } = await api("vera/hub/oauth/start", {id: item.id});
      (tab || window).location.assign(url);
    } catch (error) { tab?.close(); toast(error.message); }
    finally { control.disabled = false; }
  }, "primary");
  return control;
}

function connectionGuide(item) {
  if (!item) return null;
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
  }, "plain");
  control.setAttribute("aria-label", `${control.textContent} ${item.title || item.slug}`);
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
    hint: input(item?.has_hint ? "Задана. Оставьте пустым, чтобы не менять" : "Подсказка агентам", { maxLength: 2000 }),
    timeout: input("30", { type: "number", min: 1, max: 120, value: item?.timeout_s ?? 30 }), max: input("4", { type: "number", min: 1, max: 16, value: item?.max_concurrency ?? 4 }) };
  const options = [label("Проект", f.project), label("Короткое имя", f.slug), label("Название", f.title),
    label("Категория", category), label("Протокол", f.transport), label("Адрес (для http)", f.url), label("Команда (для stdio)", f.command),
    label("Тип ключа", f.auth_kind), label("Заголовок или переменная", f.auth_header), label("Подсказка", f.hint),
    label("Таймаут, с", f.timeout), label("Одновременно", f.max)];
  const advanced = item ? h("details", {}, h("summary", {}, "Параметры сервера"), box("stack", ...options))
    : box("stack", ...options);
  modal(item ? `Сервер ${item.project}/${item.slug}` : "Новый сервер", form("Сохранить", async (close) => {
    const result = await saveAndCheck({ ...(item ? { id: item.id } : {}), project: f.project.value, slug: f.slug.value.trim().toLowerCase(), title: f.title.value.trim(),
      ...(item && !category.value && category.selectedIndex < 0 ? {} : {category_id: category.value || null}),
      transport: f.transport.value, url: f.url.value.trim(), auth_kind: f.auth_kind.value,
      ...(f.command.value.trim() ? { command: f.command.value } : item ? {} : { command: "" }),
      ...(f.auth_header.value.trim() ? { auth_header: f.auth_header.value.trim() } : item ? {} : { auth_header: "" }),
      ...(f.hint.value.trim() ? { hint: f.hint.value.trim() } : item ? {} : { hint: "" }),
      enabled: f.enabled.checked, timeout_s: Number(f.timeout.value) || 30, max_concurrency: Number(f.max.value) || 4,
      secret: f.secret.value });
    if (close()) {
      if (result.row) upstreamForm(result.row, result.data, done, result);
      else toast(result.text, result.tone);
    }
    done();
  }, saved && h("p", {class: saved.tone === "error" ? "error" : null, role: "status"}, saved.text), connectionGuide(item), !item && advanced, !item?.login && label("Секрет", f.secret),
  item?.has_secret && box("toolbar", forgetButton(item, done)), label("Включён", f.enabled), item && advanced));
}

export function agentForm(item, done) {
  const name = input("Имя: a-z, 2–32", { value: item?.name ?? "", maxLength: 32, required: true, disabled: Boolean(item) });
  const allow = input("vera, sniffer/catalog", { value: (item?.allow ?? []).join(", "), maxLength: 2000 });
  const note = input(item?.has_note ? "Заметка задана. Оставьте пустой, чтобы не менять" : "Заметка", { maxLength: 500 });
  const enabled = h("input", { type: "checkbox", checked: item?.enabled ?? true });
  modal(item ? `Агент ${item.name}` : "Новый агент", form("Сохранить", async (close) => {
    const grants = allow.value.split(",").map((s) => s.trim()).filter(Boolean);
    const result = await api("vera/hub/agent", { ...(item ? { id: item.id, enabled: enabled.checked } : { name: name.value.trim() }), allow: grants, ...(note.value.trim() ? { note: note.value.trim() } : {}) });
    if (close()) { done(); if (result.token) tokenWindow(name.value.trim(), result.token); else toast("Сохранено"); }
  }, label("Имя", name), label("Разрешённые серверы через запятую", allow), item && label("Включён", enabled), label("Заметка", note)));
}

export function rotateHubToken(a, load) {
  modal("Новый токен для " + a.name, h("p", {}, "Старый токен перестанет работать сразу."),
    form("Выдать новый токен", async (close) => {
      const result = await api("vera/hub/agent/rotate", { id: a.id });
      if (close()) { tokenWindow(a.name, result.token); load(); }
    }, sub("Подтвердите замену")));
}

export function hubEditView(root) {
  const body = box("stack");
  let latest = 0;
  async function load() {
    const request = ++latest;
    try {
      const data = await api("vera/hub/admin");
      if (request !== latest) return;
      const personal = data.upstreams.filter(u => u.personal_hub !== false);
      function list(title, items) {
        if (!items.length) return null;
        const rows = items.map(u => {
          const info = box("copy", h("b", {}, u.title || u.slug), sub(`${u.project}/${u.slug} · ${u.transport}`));
          const controls = box("toolbar",
            u.login && loginButton(u),
            button("Подключить", () => upstreamForm(u, data, load), "plain"), hubSwitch(u, load));
          return h("li", {}, box("row between wrap", info, hubConnectionStatus(u), controls));
        });
        return box("stack", h("h3", {}, title), h("ul", {class: "rows"}, ...rows));
      }
      body.replaceChildren(
        h("section", {}, box("row between wrap", h("h2", {}, "Серверы"), button("Добавить сервер", () => upstreamForm(null, data, load), "primary")),
          list("Включённые", personal.filter(u => u.enabled && !hubNeedsSetup(u))),
          list("Требуют настройки", personal.filter(hubNeedsSetup)),
          list("Выключенные", personal.filter(u => !u.enabled)),
          !personal.length && sub("Серверов нет")),
        h("section", {}, box("row between wrap", h("h2", {}, "Агенты"), button("Добавить агента", () => agentForm(null, load), "primary")),
          data.agents.length > 0 ? h("ul", { class: "rows" }, ...data.agents.map((a) => h("li", {}, box("row between wrap",
            button(`${a.name} · ${a.token_prefix}…`, () => agentForm(a, load), "text"),
            box("toolbar", sub(`${a.enabled ? "включён" : "выключен"} · ${(a.allow ?? []).join(", ") || "нет прав"}`),
              button("Новый токен", () => rotateHubToken(a, load), "plain")))))) : sub("Агентов нет")));
    } catch (error) {
      if (request === latest) body.replaceChildren(h("p", { class: "error", role: "alert" }, error.message));
    }
  }
  root.replaceChildren(h("div", { class: "page vera-page" }, h("h1", {}, "Настройка хаба MCP"), body));
  load();
  return { refresh: ({ keepInput = true } = {}) => keepInput ? true : load() };
}
