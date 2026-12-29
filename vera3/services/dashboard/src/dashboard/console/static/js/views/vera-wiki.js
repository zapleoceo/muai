/** «Wiki»: темы, страница темы, поиск и отдельный список непроверенного. У каждого факта есть кнопка источника, она открывает событие. */
import { api, box, button, errorPanel, fill, h, number, stamp, sub, tag, toast } from "../kit.js";
import { candidatesView } from "./vera-wiki-candidates.js";
import { eventWindow } from "./vera-event.js";

/** «1 факт», «3 факта», «7 фактов». */
function plural(n, one, few, many) {
  const form = new Intl.PluralRules("ru").select(n);
  return `${number(n)} ${form === "one" ? one : form === "few" ? few : many}`;
}
const factsOf = (t) => `${plural(t.facts, "факт", "факта", "фактов")}, ${plural(t.sources, "источник", "источника", "источников")}`;

export function wikiView(root, { open } = {}) {
  const text = h("input", { type: "search", maxLength: 200, placeholder: "Имя, организация или слова из факта", "aria-label": "Поиск по Wiki" });
  const kind = h("select", { "aria-label": "Вид темы" }, h("option", { value: "" }, "Все темы"));
  const note = h("p", { class: "muted", role: "status" });
  const list = h("ul", { class: "rows wiki-topics" });
  const more = h("div", {});
  const left = h("p", { class: "muted wiki-left" });
  const unverified = button("Непроверенные", () => review(), "plain");
  const contents = box("stack", box("toolbar wiki-find", text, kind, unverified), note, list, more, left);
  const page = box("stack wiki-page");
  page.hidden = true;
  const rest = box("wiki-more");
  // У списка и темы свои счётчики запросов: открытая тема не отменяет поиск, а поиск — тему.
  let listTurn = 0;
  let topicTurn = 0;
  let topicKey = null;
  let candidates = null;

  const sourceButton = (source) => button(`${source.title}, ${stamp(source.occurred_at)}`,
    () => eventWindow(source.event_id, (entity) => open?.("vera-people", { focus: entity })), "text wiki-source", "links");

  /** Ошибочно подтверждённое уходит со страницы в «Непроверенные» → «Отклонённые». */
  const recall = (item) => button("Отозвать", async (event) => {
    const line = event.target.closest("li");
    try {
      await api("vera/wiki-candidates", { fact: item.fact, version: item.version, confirm: false });
      toast("Факт отозван, он в отклонённых");
      line.remove();
      if (!page.querySelector(".wiki-facts > li")) { back(); load(); }
    } catch (error) { toast(error.message); }
  }, "plain");

  const fact = (item) => h("li", {},
    box("wiki-head", h("b", {}, item.label), item.other && button(item.other.title, () => show(item.other.key), "text"),
      item.status && tag(item.status, item.status === "подтверждён" ? "good" : "neutral")),
    item.text && h("p", {}, item.text), sourceButton(item.source), item.fact && recall(item));

  /** Запись раздела: вид (факт, заметка, гипотеза) всегда виден, источник — событие или слово владельца. */
  const noteLine = (note) => h("li", {},
    box("wiki-head", h("b", {}, note.kind), tag(`версия ${note.version}`, "neutral")),
    h("p", {}, note.text),
    note.source.event_id
      ? sourceButton(note.source)
      : sub(`Источник: ${note.source.label}`));

  /** Раздел темы. «Личное» стоит отметкой у названия: так видно, что это закрытая запись. */
  const sectionBlock = (section) => h("section", { class: "wiki-section" },
    box("wiki-head", h("h3", {}, section.title), section.personal && tag("Личное", "good")),
    section.notes.length ? h("ul", { class: "rows wiki-notes" }, ...section.notes.map(noteLine))
      : h("p", { class: "muted" }, "Записей пока нет."),
    section.closed ? sub(`Не показано: ${plural(section.closed, "запись", "записи", "записей")}, источник недоступен.`) : null);

  const topicRow = (topic) => h("li", {},
    h("button", { type: "button", class: "row-link", onclick: () => show(topic.key) },
      h("span", { class: "row-title" }, topic.title),
      sub([topic.kind, factsOf(topic), topic.sections && plural(topic.sections, "раздел", "раздела", "разделов"),
        topic.updated_at && stamp(topic.updated_at)].filter(Boolean).join(" · "))),
    topic.hit && sub([topic.hit.label, topic.hit.other?.title, topic.hit.text].filter(Boolean).join(" · ")));

  function said(data) {
    if (data.total === 0) return "Фактов с источниками пока нет. Темы появятся, когда Вера их соберёт.";
    if (data.found === 0) return "Ничего не нашлось.";
    return plural(data.found, "тема", "темы", "тем");
  }

  function paintKinds(kinds) {
    const chosen = kind.value;
    kind.replaceChildren(h("option", { value: "" }, "Все темы"), ...kinds.map((k) => h("option", { value: k.key }, k.label)));
    kind.value = kinds.some((k) => k.key === chosen) ? chosen : "";
  }

  async function load(offset = 0) {
    const current = ++listTurn;
    const query = new URLSearchParams({ q: text.value.trim(), kind: kind.value, offset });
    // Прежняя «Показать ещё» дописала бы к старому списку страницу нового запроса.
    if (!offset) { note.textContent = "Загрузка…"; more.replaceChildren(); }
    try {
      const data = await api(`vera/wiki?${query}`);
      if (current !== listTurn) return;
      if (!offset) { list.replaceChildren(); paintKinds(data.kinds); }
      list.append(...data.topics.map(topicRow));
      note.textContent = said(data);
      left.textContent = [data.unsourced && `Без исходного события: ${number(data.unsourced)}.`,
        data.closed && `Источник закрыт или изменился: ${number(data.closed)}.`].filter(Boolean).join(" ");
      if (left.textContent) left.prepend("Здесь не показаны факты, которые нельзя проверить. ");
      more.replaceChildren(...(data.next_offset ? [button("Показать ещё", () => load(data.next_offset), "plain")] : []));
    } catch (error) {
      if (current !== listTurn) return;
      note.textContent = "";
      more.replaceChildren(errorPanel(error, () => load(offset)));
    }
  }

  function back() {
    topicKey = null;
    candidates = null;
    topicTurn += 1;
    page.hidden = true;
    contents.hidden = false;
    text.focus({ preventScroll: true });
  }

  function review() {
    topicTurn += 1;
    contents.hidden = true;
    page.hidden = false;
    const leave = button("Все темы", () => { back(); load(); }, "plain wiki-back");
    candidates = candidatesView(leave, sourceButton);
    page.replaceChildren(...candidates.nodes);
    candidates.load();
  }

  async function show(key, offset = 0) {
    const current = ++topicTurn;
    topicKey = key;
    contents.hidden = true;
    page.hidden = false;
    const leave = button("Все темы", back, "plain wiki-back");
    if (!offset) { page.replaceChildren(leave, h("p", { class: "muted", role: "status" }, "Загрузка…")); }
    try {
      const topic = await api(`vera/wiki/${encodeURIComponent(key)}?offset=${offset}`);
      if (current !== topicTurn) return;
      rest.replaceChildren(...(topic.next_offset ? [button("Показать ещё", () => show(key, topic.next_offset), "plain")] : []));
      if (offset) {
        page.querySelector(".wiki-facts").append(...topic.items.map(fact));
        return;
      }
      const person = topic.kind === "человек" && open
        && button("Открыть в «Людях»", () => open("vera-people", { focus: Number(key.split(":")[1]) }), "plain");
      const title = h("h2", { tabIndex: -1 }, topic.title);
      fill(page, box("toolbar", leave, person), title, sub(`${topic.kind} · ${factsOf(topic)}`),
        h("ul", { class: "rows wiki-facts" }, ...topic.items.map(fact)), rest,
        ...topic.sections.map(sectionBlock));
      title.focus({ preventScroll: true });
      root.closest(".content")?.scrollTo?.({ top: 0 });
    } catch (error) {
      if (current !== topicTurn) return;
      const failed = errorPanel(error, () => show(key, offset));
      if (offset) rest.replaceChildren(failed);
      else page.replaceChildren(leave, failed);
    }
  }

  let timer;
  text.oninput = () => { clearTimeout(timer); timer = setTimeout(() => load(), 250); };
  kind.onchange = () => load();
  root.replaceChildren(h("div", { class: "page vera-page" }, h("h1", {}, "Wiki"), contents, page));
  load();
  return {
    refresh: ({ keepInput = true } = {}) => keepInput ? true : candidates ? candidates.load() : topicKey ? show(topicKey) : load(),
    dispose: () => clearTimeout(timer),
  };
}
