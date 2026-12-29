/** Вложения раздела Wiki: файлы и ссылки сохранённых событий. Оригинал остаётся у события, раздел хранит привязку. */
import { api, box, button, errorPanel, form, h, input, label, modal, pending, select, stamp, sub, toast } from "../kit.js";
import { fileBlock } from "./inbox-message.js";

const PHOTO_SECTION = "Фото и визуальные референсы";

/** Кнопка на «Про меня», пока личного раздела для фото нет. */
export function photoSectionButton(sections, created) {
  if (sections.some((section) => section.title === PHOTO_SECTION)) return null;
  return button(`Создать раздел «${PHOTO_SECTION}»`, (event) => pending(event.currentTarget, async () => {
    try {
      await api("vera/wiki-photo-section", {});
      created();
    } catch (error) { toast(error.message); }
  }), "plain");
}

function attachWindow(path, attached) {
  const event = input("Например, 1200", { inputMode: "numeric", pattern: "[1-9][0-9]*", maxLength: 18, required: true });
  const what = select([["", "Файл"], ["link:", "Ссылка"]], "");
  const order = h("input", { type: "number", min: 1, max: 999, value: 1, required: true });
  const caption = input("", { maxLength: 1000 });
  const purpose = input("", { maxLength: 1000 });
  modal("Прикрепить к разделу", form("Прикрепить", async (close) => {
    await api(path, { reference: `event:${event.value.trim()}:${what.value}${Number(order.value) - 1}`,
      caption: caption.value.trim(), purpose: purpose.value.trim() });
    close();
    attached();
  }, label("Номер события", event, "Он в заголовке окна события."), label("Что прикрепить", what),
  label("Какой по счёту", order), label("Подпись", caption), label("Для чего", purpose)));
}

export function attachmentsView(section) {
  const path = `vera/wiki-sections/${section}/attachments`;
  const list = h("ul", { class: "rows wiki-files" });
  const note = box("stack");

  function row(item) {
    const href = `api/vera/wiki-sections/${section}/file?asset=${encodeURIComponent(item.asset_id)}`;
    const file = item.kind === "link"
      ? h("li", {}, h("a", { href, target: "_blank", rel: "noopener noreferrer" }, item.name))
      : fileBlock(href, { name: item.name, size: item.size, image: item.kind === "image" });
    file.append(...[item.caption && h("p", {}, item.caption), item.purpose && sub(item.purpose),
      sub(`${item.source}, ${stamp(item.date)}`),
      button("Отвязать", (event) => pending(event.currentTarget, async () => {
        try {
          await api(`vera/wiki-sections/${section}/detach`, { asset_id: item.asset_id });
          file.remove();
          toast("Привязка убрана, оригинал на месте");
        } catch (error) { toast(error.message); }
      }), "plain")].filter(Boolean));
    return file;
  }

  async function load(offset = 0) {
    try {
      const page = await api(`${path}?offset=${offset}`);
      if (!offset) list.replaceChildren();
      list.append(...page.attachments.map(row));
      note.replaceChildren(...[page.closed && sub(`Вложения с недоступным источником: ${page.closed}.`),
        page.next_offset && button("Показать ещё", () => load(page.next_offset), "plain")].filter(Boolean));
    } catch (error) { note.replaceChildren(errorPanel(error, () => load(offset))); }
  }
  void load();
  return box("stack", list, note, box("toolbar", button("Прикрепить", () => attachWindow(path, () => load()), "plain")));
}
