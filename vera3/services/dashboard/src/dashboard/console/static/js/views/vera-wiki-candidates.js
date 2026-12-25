/** «Непроверенные» в Wiki: кандидаты, которых нет на страницах тем, пока владелец их не подтвердит. */
import { api, box, button, errorPanel, h, number, sub, tag, toast } from "../kit.js";

export function candidatesView(leave, sourceButton) {
  const state = h("select", { "aria-label": "Какие показать" },
    h("option", { value: "" }, "Ждут решения"), h("option", { value: "1" }, "Отклонённые"));
  const note = h("p", { class: "muted", role: "status" });
  const list = h("ul", { class: "rows wiki-facts" });
  const more = h("div", {});
  let turn = 0;

  function row(item) {
    const decide = (confirm, text) => async () => {
      buttons.forEach((b) => { b.disabled = true; });
      try {
        await api("vera/wiki-candidates", { fact: item.fact, version: item.version, confirm });
        toast(text);
        line.remove();
        if (!list.children.length) load();
      } catch (error) {
        toast(error.message);
        buttons.forEach((b) => { b.disabled = false; });
      }
    };
    const buttons = [button("Подтвердить", decide(true, "Факт подтверждён, он появился в Wiki"), "primary"),
      ...(state.value ? [] : [button("Отклонить", decide(false, "Кандидат отклонён"), "plain")])];
    const line = h("li", {}, box("wiki-head", h("b", {}, item.topic), sub(item.label), tag(item.status, "neutral")),
      h("p", {}, item.text), sourceButton(item.source), box("toolbar", ...buttons));
    return line;
  }

  // Решённые строки уже ушли из списка, поэтому следующая страница считается от оставшихся.
  async function load(offset = 0) {
    const current = ++turn;
    if (!offset) { note.textContent = "Загрузка…"; list.replaceChildren(); more.replaceChildren(); }
    try {
      const data = await api(`vera/wiki-candidates?${new URLSearchParams({ rejected: Boolean(state.value), offset })}`);
      if (current !== turn) return;
      list.append(...data.items.map(row));
      note.textContent = [data.found ? `Всего: ${number(data.found)}. В темах, поиске и ответах их нет.` : "Здесь пусто.",
        data.closed && `Источник закрыт или изменился: ${number(data.closed)}.`].filter(Boolean).join(" ");
      more.replaceChildren(...(data.next_offset ? [button("Показать ещё", () => load(list.children.length), "plain")] : []));
    } catch (error) {
      if (current !== turn) return;
      note.textContent = "";
      more.replaceChildren(errorPanel(error, () => load(offset)));
    }
  }

  state.onchange = () => load();
  return { load, nodes: [box("toolbar", leave, state), h("h2", {}, "Непроверенные факты"), note, list, more] };
}
