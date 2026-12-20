/** «Люди»: граф связей и карточка человека с объединением и правкой связей. */
import { api, box, button, h, select, sub, toast } from "../kit.js";
import { drawGraph } from "./vera-graph.js";
import { showPerson } from "./vera-person.js";

export function peopleView(root, ctx = {}) {
  const query = h("input", { type: "search", maxLength: 80, placeholder: "Найти человека по имени", "aria-label": "Найти человека" });
  const degree = select([["1", "любые связи"], ["2", "от 2 связей"], ["4", "от 4 связей"], ["8", "от 8 связей"]], "2");
  const predicate = select([["", "все виды связей"]], "");
  const graph = box("vera-graph-box");
  const panel = box("vera-person");
  const note = h("p", { class: "muted", role: "status" });
  const recolor = button("Раскрасить по темам", async () => {
    recolor.disabled = true;
    try {
      const result = await api("vera/people/recluster", {});
      toast(result.started ? "Пересчёт тем запущен, обновите граф через минуту" : "Пересчёт уже идёт");
    } catch (error) { toast(error.message); } finally { recolor.disabled = false; }
  }, "plain");
  let focusId = null;
  let sequence = 0;
  let filled = false;

  async function load() {
    const mine = ++sequence;
    const params = new URLSearchParams({ min_degree: degree.value, limit: "300" });
    if (predicate.value) params.set("predicate", predicate.value);
    if (focusId) params.set("focus", String(focusId));
    else if (query.value.trim()) params.set("q", query.value.trim());
    note.textContent = "Загрузка…";
    try {
      const data = await api(`vera/people/graph?${params}`);
      if (mine !== sequence) return;
      if (!filled) {
        filled = true;
        predicate.append(...data.predicates.map((p) => h("option", { value: p.key }, p.label)));
      }
      note.textContent = data.nodes.length === 0 ? "В графе пока никого нет по этим условиям." : `Показано людей: ${data.nodes.length}`;
      graph.replaceChildren(...(data.nodes.length > 0 ? [drawGraph(data, pick, focusId)] : []));
      if (data.focus_id && data.focus_id !== focusId) pick(data.focus_id, false);
    } catch (error) {
      if (mine === sequence) note.textContent = error.message;
    }
  }

  function pick(id, reload = true) {
    focusId = id;
    showPerson(panel, id, { focus: (other) => pick(other), done: () => load() });
    if (reload) load();
  }

  let timer;
  query.oninput = () => { clearTimeout(timer); focusId = null; timer = setTimeout(load, 350); };
  degree.setAttribute("aria-label", "Сколько связей показывать");
  predicate.setAttribute("aria-label", "Вид связи");
  degree.onchange = predicate.onchange = () => { focusId = null; load(); };
  root.replaceChildren(h("div", { class: "page" }, h("h1", {}, "Люди"),
    box("toolbar", query, degree, predicate, recolor), note,
    box("vera-split", graph, panel), sub("Нажмите на человека, чтобы открыть карточку. Объединение и правка связей подтверждаются отдельно и возвращаются кнопкой «Вернуть».")));
  load();
  return {
    refresh: ({ keepInput = true } = {}) => {
      if (keepInput) return true;
      clearTimeout(timer);
      return load();
    },
    aim: (params) => { if (params?.focus) pick(Number(params.focus)); },
  };
}
