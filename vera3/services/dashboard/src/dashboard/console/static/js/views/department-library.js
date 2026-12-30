/** Инструменты фабрик и документы, которые агент получает при запуске. */
import {api, box, button, dialogSheet, empty, face, form, h, hide, icon, input, label, modal, span, stamp, sub, toast} from "../kit.js";

import {eventName} from "./event-names.js";

const grantFor = (data, agent) => data.grants.find(g => g.id === agent.agent_def_id)
  || {rev:0, tools:[], documents:[]};
const mode = t => t.write ? "Изменение данных" : "Чтение";
function assigned(data, key, id) {
  return data.grants.filter(g => g[key].includes(id))
    .map(g => data.agents.find(a => a.agent_def_id === g.id)?.name || g.id).join(", ");
}

export async function libraryView(ctx, section) {
  if (section === "knowledge") {
    const [data, docs] = await Promise.all([api("department"), api("department/documents")]);
    return box("pad department", box("row between wrap", h("h1", {}, "Центр правды"),
      button("Новый документ", () => editDocument(ctx), "primary", "plus")),
      !docs.length && empty("Создайте первый документ и выберите его в карточке агента."),
      ...docs.map(d => {
        const agents = assigned(data, "documents", d.id);
        return box("tile stack", box("row wrap between", h("h3", {}, d.title), span("Версия " + d.rev, "tag")),
          sub(agents ? "Получают при запуске · " + agents : "Не назначен агентам"),
          h("details", {}, h("summary", {}, "Текст документа"), box("note", d.text || "Пустой документ")),
          box("row between wrap", sub(stamp(d.at) + " · " + d.id),
            box("row wrap", d.rev>1 && button("История", () => history(ctx,d), "plain", "clock"),
              button("Изменить", () => editDocument(ctx, d), "plain", "edit"))));
      }));
  }
  const data = await api("department");
  const services = { office: "tasks", broker: "usage", vera: "sources", knowledge: "knowledge" };
  return box("pad department", h("h1", {}, "Фабрики и инструменты"),
    !data.factories.length && empty("Фабрики пока не подключены."),
    box("dual", ...data.factories.map(f => box("tile stack",
      box("row wrap", box("metric-icon", icon("zones")), h("h3", {}, f.title), span(String(f.tools.length), "tag"),
        services[f.id] && button("Открыть", () => ctx.open(services[f.id]), "text", "next")),
      data.subscriptions[f.id]?.length > 0 && h("details", {}, h("summary", {}, "События · " + data.subscriptions[f.id].length),
        ...data.subscriptions[f.id].map(k => box("row between wrap", span(eventName(k)), sub(k)))),
      ...f.tools.map(t => {
        const names = assigned(data, "tools", t.id);
        return h("details", {class:"dept-tool"}, h("summary", {class:"row"}, icon("next", 14),
          box("copy", h("b", {}, t.title), sub(t.id)), span(mode(t), t.write ? "tag warn" : "tag")),
          box("stack", sub(names ? "Назначено · " + names : "Не назначено агентам"),
            h("pre", {class:"note"}, JSON.stringify(t.schema, null, 2))));
      })))),
    h("h2", {}, "Назначения агентам"),
    !data.agents.length && box("note", "Сначала создайте агента на «Карте связей».",
      button("К карте связей", () => ctx.open("team", "agents-live"), "text", "team")),
    box("", ...data.agents.map(a => {
      const g = grantFor(data, a);
      return button(box("row", face(a.agent_def_id),
        box("copy", h("b", {}, a.name), sub("Инструменты · " + g.tools.length + "   Документы · " + g.documents.length)),
        icon("next", 15)), () => editGrants(ctx, data, a), "record dept-agent");
    })));
}

async function history(ctx, doc) {
  const pane = modal("История документа", empty("Загрузка…"));
  try {
    const versions = await api("department/documents/" + encodeURIComponent(doc.id) + "/history");
    pane.replaceChildren(...versions.map(v => h("details", {class:"tile"},
      h("summary", {}, "Версия " + v.rev + " · " + stamp(v.at)), h("h3", {}, v.title),
      box("note", v.text), v.rev !== versions[0].rev && button("Взять за основу",
        () => editDocument(ctx, {...v, rev:versions[0].rev}, pane), "plain", "edit"))));
  } catch (err) { pane.replaceChildren(box("error", err.message)); }
}

function editDocument(ctx, doc = {}, historyPane) {
  const id = doc.id || crypto.randomUUID();
  const title = input("Название документа", {required:true, value:doc.title || "", autofocus:true});
  const text = h("textarea", {rows:12, value:doc.text || "", placeholder:"Правила, инструкции или сведения для работы агента"});
  const owner = ctx.windows.get(ctx.focus()), section = owner?.section, route = location.hash;
  const editor = dialogSheet(doc.id ? "Изменить документ" : "Новый документ",
    form(doc.id ? "Сохранить версию" : "Создать документ", async close => {
      if (!title.value.trim()) throw Error("Укажите название документа.");
      const result = await api("department/documents/" + encodeURIComponent(id),
        {rev:doc.rev ?? 0, title:title.value.trim(), text:text.value});
      const current = ctx.windows.get(ctx.focus()) === owner && owner?.section === section && location.hash === route
        && (!historyPane || owner?.panel.querySelector(".body") === historyPane);
      if (!close() || !current) return;
      if (historyPane) hide();
      toast("Сохранена версия " + result.rev);
      await ctx.reload();
    }, doc.id && sub("Текущая версия · " + doc.rev), label("Название", title), label("Текст", text)));
  closeOnRoute(editor);
}

function closeOnRoute(editor) {
  const dialog = editor.closest("dialog"), close = () => dialog.close();
  window.addEventListener("hashchange", close, {once:true});
  dialog.addEventListener("close", () => window.removeEventListener("hashchange", close), {once:true});
}

function editGrants(ctx, data, agent) {
  const owner = ctx.windows.get(ctx.focus()), section = owner?.section, route = location.hash;
  const inspector = owner?.panel.querySelector(".body");
  const current = () => ctx.windows.get(ctx.focus()) === owner && owner?.section === section
    && location.hash === route && owner?.panel.querySelector(".body") === inspector;
  const fields = grants(ctx, data, agent, current);
  closeOnRoute(dialogSheet("Назначения · " + agent.name, fields));
  fields.querySelector('input[type="checkbox"], button[type="submit"]')?.focus();
}

export async function toolPanel(ctx, agent) {
  return grants(ctx, await api("department"), agent);
}

function grants(ctx, data, agent, isCurrent = () => true) {
  const current = grantFor(data, agent);
  // Порядок выбранных документов определяет порядок контекста. Не теряем неизвестные ссылки.
  const tools = new Set(current.tools), documents = new Set(current.documents);
  function choice(set, id, title, hint) {
    const toggle = h("input", {type:"checkbox", value:id, checked:set.has(id),
      onchange:() => toggle.checked ? set.add(id) : set.delete(id)});
    return h("label", {class:"choice"}, toggle, box("copy", h("b", {}, title), sub(hint)));
  }
  function missing(set, catalog) {
    return [...set].filter(id => !catalog.some(item => item.id === id))
      .map(id => choice(set, id, id, "Сейчас отсутствует в каталоге"));
  }
  return form("Сохранить назначения", async close => {
    await api("department/grants/" + encodeURIComponent(agent.agent_def_id),
      {rev:current.rev, tools:[...tools], documents:[...documents]});
    if (close() && isCurrent()) { toast("Назначения сохранены"); await ctx.reload(); }
  }, ...data.factories.flatMap(f => [
    h("h3", {}, f.title),
    f.tools.length ? box("dual department", ...f.tools.map(t => choice(tools, t.id, t.title, mode(t) + " · " + t.id)))
      : sub("Нет инструментов")
  ]), ...missing(tools, data.factories.flatMap(f => f.tools)),
  h("h3", {}, "Документы из Центра правды"),
  data.documents.length ? box("dual department", ...data.documents.map(d =>
    choice(documents, d.id, d.title, "Версия " + d.rev))) : sub("В Центре правды пока нет документов."),
  ...missing(documents, data.documents));
}
