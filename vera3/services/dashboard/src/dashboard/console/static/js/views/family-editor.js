import { api, form, h, input, label, modal, select, sub } from "../kit.js";

export const kinds = {
  parent: "Родитель → ребёнок", spouse: "Супруги", sibling: "Братья и сёстры",
  partner: "Партнёры", other: "Другая связь"
};
const titles = { people: "Человек", relations: "Родственная связь", sources: "Источник" };

export function editFamily(type, item, data, focus, saved) {
  const controls = {}, fields = [], checks = [];
  function field(key, title, control, hint) {
    controls[key] = control;
    fields.push(label(title, control, hint));
  }
  function text(key, title, maxLength, required = false) {
    const props = { maxLength, required, value: item[key] || "" };
    field(key, title, maxLength >= 4000 ? h("textarea", { rows: 3, ...props }) :
      input("", { ...props, type: key === "url" ? "url" : "text" }));
  }
  if (type === "people") {
    text("name", "Имя", 300, true);
    field("gender", "Пол", select([["unknown", "Не указан"], ["male", "Мужской"], ["female", "Женский"]], item.gender));
    text("birth", "Дата или год рождения", 100);
    text("death", "Дата или год смерти", 100);
    text("place", "Место", 300);
  } else if (type === "relations") {
    const options = data.people.map(p => [p.id, [p.name, p.birth, p.place].filter(Boolean).join(" · ")]);
    field("kind", "Тип связи", select(Object.entries(kinds), item.kind));
    field("from_id", "Первый человек", select(options, item.from_id || focus));
    field("to_id", "Второй человек", select([["", "Выберите человека"], ...options], item.to_id));
    controls.to_id.required = true;
    const names = () => {
      const parent = controls.kind.value === "parent";
      fields[1].firstChild.textContent = parent ? "Родитель" : "Первый человек";
      fields[2].firstChild.textContent = parent ? "Ребёнок" : "Второй человек";
    };
    controls.kind.onchange = names;
    names();
  } else {
    text("title", "Название источника", 300, true);
    text("url", "Ссылка (https или http)", 2048);
  }
  text("notes", "Заметки", 8000);
  if (type !== "sources") {
    text("confidence", "Достоверность", 80);
    text("questions", "Открытые вопросы", 4000);
    fields.push(h("strong", {}, "Источники"));
    for (const s of data.sources) {
      const check = h("input", { type: "checkbox", value: s.id, checked: !!item.source_ids?.includes(s.id) });
      checks.push(check);
      fields.push(h("label", { class: "ft-check" }, check, s.title));
    }
    if (!checks.length) fields.push(sub("Добавьте документ или рассказ во вкладке «Источники», затем отметьте здесь."));
  }
  const body = modal(titles[type], form("Сохранить в Вере", async close => {
    const payload = { rev: item.rev || 0 };
    if (item.id) payload.id = item.id;
    for (const [key, el] of Object.entries(controls)) payload[key] = el.value.trim();
    if (type === "relations" && payload.from_id === payload.to_id) throw Error("Выберите двух разных людей.");
    if (type !== "sources") payload.source_ids = checks.filter(c => c.checked).map(c => c.value);
    const result = await api("family/" + type, payload);
    close();
    saved(type, result);
  }, ...fields));
  const dialog = body.closest("dialog");
  const containsEditor = state => state.nodes.some(node => node === body || node.contains(body));
  return {
    isOpen: () => Boolean(dialog?.open && (dialog.contains(body) || dialog.trail?.some(containsEditor))),
    invalidate: () => {
      if (!dialog?.open) return;
      if (dialog.contains(body)) {
        dialog.close();
        dialog.trail = [];
        dialog.replaceChildren();
      } else if (dialog.trail) {
        dialog.trail = dialog.trail.filter(state => !containsEditor(state));
      }
    }
  };
}
