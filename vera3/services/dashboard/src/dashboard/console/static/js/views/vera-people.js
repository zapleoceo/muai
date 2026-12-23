import { api, box, button, h, select, sub, toast } from "../kit.js";
import { plural } from "../ui.js";
import { drawGraph } from "./vera-graph.js";
import { showPerson } from "./vera-person.js";

export function peopleView(root) {
  const query = h("input", { type: "search", maxLength: 80, placeholder: "Найти человека", "aria-label": "Найти человека" });
  const matches = box("vera-net-matches");
  const search = box("vera-net-search", query, matches);
  matches.hidden = true;
  const degree = select([["1", "Любые связи"], ["2", "От 2 связей"], ["4", "От 4 связей"], ["8", "От 8 связей"]], "2");
  const predicate = select([["", "Все виды связей"]], "");
  const limit = select([["300", "До 300 узлов"], ["800", "До 800 узлов"]], "300");
  degree.setAttribute("aria-label", "Сколько связей показывать");
  predicate.setAttribute("aria-label", "Вид связи");
  limit.setAttribute("aria-label", "Размер графа");
  const drawing = box("vera-net-drawing");
  const panel = h("aside", { class: "vera-net-panel", "aria-label": "Карточка человека" });
  panel.append(sub("Выберите человека на графе или через поиск."));
  const status = h("small", { class: "muted", role: "status" });
  const scope = button("Связи выбранного", () => {
    neighborhood = neighborhood === undefined ? selected : undefined;
    setScope();
    load({ fit: true });
  }, "plain", "links");
  scope.hidden = true;
  const recluster = button("Пересчитать темы", async () => {
    recluster.disabled = true;
    try {
      const result = await api("vera/people/recluster", {});
      toast(result.started ? "Пересчёт тем запущен. Обновите граф через минуту." : "Пересчёт уже идёт");
    } catch (error) { toast(error.message); } finally { recluster.disabled = false; }
  }, "plain", "refresh");
  let graph, selected, neighborhood, sequence = 0, searchSequence = 0, timer, found = [];
  let predicatesLoaded = false, snapshot;

  function setScope() {
    scope.textContent = neighborhood === undefined ? "Связи выбранного" : "Общий граф";
    scope.hidden = selected === undefined;
    scope.setAttribute("aria-pressed", String(neighborhood !== undefined));
  }

  async function load({ fit = false } = {}) {
    const mine = ++sequence;
    const params = new URLSearchParams({ min_degree: degree.value, limit: limit.value });
    if (predicate.value) params.set("predicate", predicate.value);
    if (neighborhood !== undefined) params.set("focus", String(neighborhood));
    status.textContent = "Загрузка графа…";
    try {
      const data = await api(`vera/people/graph?${params}`);
      if (mine !== sequence || !root.isConnected) return;
      if (!predicatesLoaded) {
        predicatesLoaded = true;
        predicate.append(...data.predicates.map(p => h("option", { value: p.key }, p.label)));
      }
      snapshot = data;
      const camera = fit ? undefined : graph?.camera;
      graph?.dispose();
      if (!data.nodes.length) {
        status.textContent = "";
        drawing.replaceChildren(box("vera-net-empty", "Нет связей по выбранным условиям."));
        graph = undefined;
        return;
      }
      const topics = new Set(data.nodes.flatMap(node => node.cluster == null ? [] : [node.cluster]));
      const nodes = data.nodes.length, edges = data.edges.length;
      status.textContent = [
        nodes + " " + plural(nodes, "узел", "узла", "узлов"),
        edges + " " + plural(edges, "связь", "связи", "связей"),
        topics.size && topics.size + " " + plural(topics.size, "тема", "темы", "тем"),
      ].filter(Boolean).join(" · ");
      graph = drawGraph(data, id => pick(id), selected, camera);
      drawing.replaceChildren(graph.element);
    } catch (error) {
      if (mine === sequence) status.textContent = error.message;
    }
  }

  function pick(id, { reveal = false, openNeighborhood = false } = {}) {
    if (!Number.isSafeInteger(id) || id < 1) return;
    selected = id;
    const visible = graph?.select(id, reveal);
    if (!visible && openNeighborhood) {
      neighborhood = id;
      load({ fit: true });
    }
    setScope();
    const card = box("vera-person");
    panel.replaceChildren(card);
    showPerson(card, id, {
      focus: other => pick(other, { reveal: true, openNeighborhood: true }),
      topic: () => {
        const cluster = snapshot?.nodes.find(n => n.id === id)?.cluster;
        return cluster == null ? undefined : snapshot.cluster_labels?.[cluster];
      },
      done: () => {
        if (selected === id) pick(id);
        load();
      },
    });
    if (getComputedStyle(panel).getPropertyValue("--vera-net-stacked").trim() === "yes") {
      panel.scrollIntoView({ block: "nearest" });
    }
  }

  function useMatch(person) {
    searchSequence++;
    matches.hidden = true;
    query.value = person.name;
    pick(person.id, { reveal: true, openNeighborhood: true });
  }

  async function find() {
    const mine = ++searchSequence, name = query.value.trim();
    if (name.length < 2) return [];
    try {
      const data = await api("vera/people/search?" + new URLSearchParams({ q: name }));
      if (mine !== searchSequence || !root.isConnected) return [];
      found = data.people;
      matches.replaceChildren(...found.map(person => h("button", {
        type: "button", onclick: () => useMatch(person),
      }, h("strong", {}, person.name), person.username && sub("@" + person.username))));
      if (!found.length) matches.append(sub("Совпадений нет."));
      matches.hidden = false;
      return found;
    } catch (error) {
      if (mine === searchSequence) {
        matches.replaceChildren(sub(error.message));
        matches.hidden = false;
      }
      return [];
    }
  }

  query.oninput = () => {
    clearTimeout(timer);
    searchSequence++;
    found = [];
    matches.hidden = true;
    if (query.value.trim().length >= 2) timer = setTimeout(find, 260);
  };
  query.onkeydown = async e => {
    if (e.key === "Escape") { searchSequence++; clearTimeout(timer); matches.hidden = true; }
    if (e.key === "ArrowDown" && !matches.hidden) {
      e.preventDefault();
      matches.querySelector("button")?.focus();
    }
    if (e.key !== "Enter") return;
    e.preventDefault();
    clearTimeout(timer);
    const [first] = found.length ? found : await find();
    if (first) useMatch(first);
  };
  search.onfocusout = e => {
    if (!search.contains(e.relatedTarget)) {
      matches.hidden = true;
      clearTimeout(timer);
      searchSequence++;
    }
  };
  degree.onchange = predicate.onchange = limit.onchange = () => load({ fit: true });

  const legend = box("vera-net-key", h("span", {}, h("i", {}), "Толщина линии — вес связи"),
    h("span", {}, h("i", {}), "Пунктир — участие в группе"));
  root.replaceChildren(h("div", { class: "page vera-net-page" },
    box("vera-net-header", box("vera-net-title", h("h1", {}, "Люди"), status), recluster),
    box("vera-net-filters", search, degree, limit, predicate, scope),
    box("vera-net-deck", box("vera-net-map", drawing, legend), panel)));
  load();
  return {
    refresh: ({ keepInput = true } = {}) => { if (!keepInput) return load(); },
    aim: params => { if (params?.focus) pick(Number(params.focus), { reveal: true, openNeighborhood: true }); },
  };
}
