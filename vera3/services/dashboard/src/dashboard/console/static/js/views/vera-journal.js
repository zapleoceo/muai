/** Журнал Веры. Аудит хранит 64-битные идентификаторы, в браузере они остаются строками. */
import {api, box, button, empty, h, stamp, sub, toast} from "../kit.js";

const link = id => h("a", {href: "#vera-journal:" + id}, "№" + id);

export function journalView(root, {params}) {
  const list = box("stack");
  const note = h("p", {role: "status"});
  const all = h("a", {href: "#vera-journal"}, "Все правки");
  const more = button("Показать ещё", () => load(null, cursor));
  let cursor, version = 0;
  root.replaceChildren(box("page stack", box("row between wrap", h("h1", {}, "Журнал правок"), all),
    note, list, more));

  function entry(item) {
    const undo = button("Вернуть", async () => {
      undo.disabled = true;
      try {
        const result = await api("vera/journal/" + item.id + "/undo", {});
        undo.replaceWith(sub("Возвращено"));
        list.prepend(box("row", "Откат записан", link(result.id)));
      } catch (error) {
        undo.disabled = false;
        toast(error.message);
      }
    });
    return box("tile row between wrap", box("copy",
      h("b", {}, item.description),
      box("row wrap", link(item.id), sub(item.client), sub(stamp(item.at)),
        item.original && "Исходная запись", item.original && link(item.original))),
    item.can_undo ? undo : item.undone && sub("Возвращено"));
  }

  async function load(id, before) {
    const seq = ++version;
    all.hidden = !id;
    more.hidden = true;
    note.textContent = "Загрузка…";
    if (!before) list.replaceChildren();
    try {
      const query = id ? "?audit_id=" + id : before ? "?before=" + before : "";
      const page = await api("vera/journal" + query);
      if (seq !== version) return;
      note.textContent = "";
      if (!page.items.length && !before) list.append(empty(id ? "Запись не найдена" : "Правок пока нет"));
      list.append(...page.items.map(entry));
      cursor = page.items.at(-1)?.id;
      more.hidden = !page.more;
    } catch (error) {
      if (seq === version) note.replaceChildren(error.message, button("Повторить", () => load(id, before)));
    }
  }

  load(params?.key);
  return {aim: ({key}) => load(key), refresh: () => load()};
}
