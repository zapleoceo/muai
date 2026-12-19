/** Хаб MCP: правка апстримов и агентов. Секрет апстрима не читается, токен агента показывается один раз. */
import { api, box, button, form, h, hide, input, label, modal, select, sub, toast } from "../../studio/ui.js";

const AUTH = [["none", "без ключа"], ["bearer", "Bearer"], ["header", "свой заголовок"], ["url", "ключ в адресе"], ["env", "переменная окружения"]];

function tokenWindow(name, token) {
  modal(`Токен агента ${name}`, h("p", {}, "Скопируйте токен сейчас: потом его не показать, остаётся только начало."),
    h("input", { readOnly: true, value: token, "aria-label": "Токен", onfocus: (e) => e.target.select() }),
    box("toolbar", button("Скопировать", async () => {
      try { await navigator.clipboard.writeText(token); toast("Скопировано"); } catch { toast("Не вышло скопировать: выделите и скопируйте вручную"); }
    }, "plain"), button("Готово", hide, "primary")));
}

function upstreamForm(item, projects, done) {
  const f = { project: select(projects.map((p) => [p.key, p.title]), item?.project ?? "vera"), slug: input("slug: a-z, 2–16", { value: item?.slug ?? "", maxLength: 16, required: true }),
    title: input("Название", { value: item?.title ?? "", maxLength: 128 }), transport: select([["http", "http"], ["stdio", "stdio"]], item?.transport ?? "http"),
    url: input("https://…", { value: item?.url ?? "", maxLength: 2000 }),
    command: h("textarea", { rows: 3, maxLength: 2000, placeholder: item?.has_command ? "Задана. Оставьте пустым, чтобы не менять" : "команда, по одному аргументу в строке" }),
    auth_kind: select(AUTH, item?.auth_kind ?? "none"), auth_header: input(item?.has_auth_header ? "Задан. Оставьте пустым, чтобы не менять" : "заголовок или переменная", { maxLength: 64 }),
    secret: input(item?.has_secret ? "Секрет задан. Новый — только если меняете" : "Секрет", { type: "password", autocomplete: "off", maxLength: 2000 }),
    clear: h("input", { type: "checkbox" }), enabled: h("input", { type: "checkbox", checked: item?.enabled ?? true }),
    hint: input(item?.has_hint ? "Задана. Оставьте пустым, чтобы не менять" : "Подсказка агентам", { maxLength: 2000 }),
    timeout: input("30", { type: "number", min: 1, max: 120, value: item?.timeout_s ?? 30 }), max: input("4", { type: "number", min: 1, max: 16, value: item?.max_concurrency ?? 4 }) };
  modal(item ? `Сервер ${item.project}/${item.slug}` : "Новый сервер", form("Сохранить", async (close) => {
    await api("vera/hub/upstream", { ...(item ? { id: item.id } : {}), project: f.project.value, slug: f.slug.value.trim().toLowerCase(), title: f.title.value.trim(),
      transport: f.transport.value, url: f.url.value.trim(), auth_kind: f.auth_kind.value,
      ...(f.command.value.trim() ? { command: f.command.value } : item ? {} : { command: "" }),
      ...(f.auth_header.value.trim() ? { auth_header: f.auth_header.value.trim() } : item ? {} : { auth_header: "" }),
      ...(f.hint.value.trim() ? { hint: f.hint.value.trim() } : item ? {} : { hint: "" }),
      enabled: f.enabled.checked, timeout_s: Number(f.timeout.value) || 30, max_concurrency: Number(f.max.value) || 4,
      secret: f.secret.value, clear_secret: f.clear.checked });
    if (close()) { toast("Сохранено"); done(); }
  }, label("Проект", f.project), label("Короткое имя", f.slug), label("Название", f.title), label("Протокол", f.transport),
  label("Адрес (для http)", f.url), label("Команда (для stdio)", f.command), label("Ключ", f.auth_kind), label("Заголовок или переменная", f.auth_header),
  label("Секрет", f.secret), item?.has_secret && label("Стереть сохранённый секрет", f.clear), label("Включён", f.enabled),
  label("Подсказка", f.hint), label("Таймаут, с", f.timeout), label("Одновременно", f.max)));
}

function agentForm(item, done) {
  const name = input("Имя: a-z, 2–32", { value: item?.name ?? "", maxLength: 32, required: true, disabled: Boolean(item) });
  const allow = input("vera, aib/video", { value: (item?.allow ?? []).join(", "), maxLength: 2000 });
  const note = input(item?.has_note ? "Заметка задана. Оставьте пустой, чтобы не менять" : "Заметка", { maxLength: 500 });
  const enabled = h("input", { type: "checkbox", checked: item?.enabled ?? true });
  modal(item ? `Агент ${item.name}` : "Новый агент", form("Сохранить", async (close) => {
    const grants = allow.value.split(",").map((s) => s.trim()).filter(Boolean);
    const result = await api("vera/hub/agent", { ...(item ? { id: item.id, enabled: enabled.checked } : { name: name.value.trim() }), allow: grants, ...(note.value.trim() ? { note: note.value.trim() } : {}) });
    if (close()) { done(); if (result.token) tokenWindow(name.value.trim(), result.token); else toast("Сохранено"); }
  }, label("Имя", name), label("Разрешённые серверы через запятую", allow), item && label("Включён", enabled), label("Заметка", note)));
}

export function hubEditView(root) {
  const body = box("stack");
  async function load() {
    try {
      const data = await api("vera/hub/admin");
      body.replaceChildren(
        h("section", {}, box("row between wrap", h("h2", {}, "Серверы"), button("Добавить сервер", () => upstreamForm(null, data.projects, load), "primary")),
          data.upstreams.length > 0 ? h("ul", { class: "rows" }, ...data.upstreams.map((u) => h("li", {}, box("row between wrap",
            button(`${u.project}/${u.slug}${u.title ? " · " + u.title : ""}`, () => upstreamForm(u, data.projects, load), "text"),
            sub(`${u.transport} · ${u.enabled ? "включён" : "выключен"}${u.has_secret ? " · секрет задан" : ""}`))))) : sub("Серверов нет")),
        h("section", {}, box("row between wrap", h("h2", {}, "Агенты"), button("Добавить агента", () => agentForm(null, load), "primary")),
          data.agents.length > 0 ? h("ul", { class: "rows" }, ...data.agents.map((a) => h("li", {}, box("row between wrap",
            button(`${a.name} · ${a.token_prefix}…`, () => agentForm(a, load), "text"),
            box("toolbar", sub(`${a.enabled ? "включён" : "выключен"} · ${(a.allow ?? []).join(", ") || "нет прав"}`),
              button("Новый токен", () => modal(`Новый токен для ${a.name}`, h("p", {}, "Старый токен перестанет работать сразу."),
                form("Выдать новый токен", async (close) => {
                  const result = await api("vera/hub/agent/rotate", { id: a.id });
                  if (close()) { tokenWindow(a.name, result.token); load(); }
                }, sub("Подтвердите замену"))), "plain")))))) : sub("Агентов нет")));
    } catch (error) { body.replaceChildren(h("p", { class: "error", role: "alert" }, error.message)); }
  }
  root.replaceChildren(h("div", { class: "page" }, h("h1", {}, "Хаб MCP: настройка"), body));
  load();
  return { refresh: () => true };
}
