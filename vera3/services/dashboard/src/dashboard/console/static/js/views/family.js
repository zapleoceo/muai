import { api, box, button, h, input, modal, stamp, sub, tool } from "../kit.js";
import { parseRoute } from "../apps.js";
import { staleText } from "../stale.js";
import { editFamily, kinds } from "./family-editor.js";
import { createFamilyGraph } from "./family-graph.js";

const labels = { spouse: "Супруг(а)", partner: "Партнёр", sibling: "Брат / сестра" };
const initials = name => name.trim().split(/\s+/).slice(0, 2).map(s => s[0]).join("").toUpperCase();
function portrait(person) {
  const embedded = person.notes?.match(/^Фото профиля: (data:image\/jpeg;base64,[A-Za-z0-9+/=]+)$/m)?.[1];
  const path = embedded || person.notes?.match(/(?:^|\s)(\/_blob\/[a-f0-9]{32})(?=\s|$)/i)?.[1];
  const fallback = h("span", { class: "ft-initials ft-portrait-fallback", "aria-hidden": "true", "data-initials": initials(person.name) });
  if (!path) return fallback;
  const image = h("img", { class: "ft-portrait", src: path, alt: "", loading: "lazy" });
  image.addEventListener("error", () => image.replaceWith(fallback), { once: true });
  return image;
}

const searchKey = value => value.toLocaleLowerCase("ru-RU").replaceAll("ё", "е");
const byline = row => row.actor && sub([row.actor, stamp(row.updated_at)].join(" · "));

function visibleTree(tree) {
  const revoked = row => typeof row.confidence === "string" && row.confidence.startsWith("Отозвано владельцем");
  const hiddenIds = new Set(tree.people.filter(revoked).map(person => person.id));
  return {
    ...tree,
    people: tree.people.filter(person => !hiddenIds.has(person.id)),
    relations: tree.relations.filter(edge => !revoked(edge) && !hiddenIds.has(edge.from_id) && !hiddenIds.has(edge.to_id))
  };
}

function sourceTitle({url, title}) {
  if (/^https?:\/\//i.test(url)) {
    try {
      const link = new URL(url);
      if (link.origin === location.origin && ["/", "/console", "/console/", location.pathname].includes(link.pathname) &&
          !link.search && !link.username && !link.password && parseRoute(decodeURIComponent(link.hash.slice(1)))) {
        return h("a", {href:link.hash}, title);
      }
      return h("a", {href:url, target:"_blank", rel:"noopener noreferrer"}, title + " ↗");
    } catch { /* An invalid archive link still has a readable title. */ }
  }
  return h("strong", {}, title);
}

function sourceCard(source, edit) {
  const title = sourceTitle(source);
  return box("ft-record", box("ft-row", title, tool("Изменить источник", "edit", () => edit("sources", source))),
    source.notes && box("ft-copy", source.notes), byline(source));
}

function initialPerson(people, relations) {
  const connections = new Map();
  for (const { from_id, to_id } of relations) {
    for (const id of [from_id, to_id]) connections.set(id, (connections.get(id) || 0) + 1);
  }
  return people.reduce((best, person) =>
    (connections.get(person.id) || 0) > (connections.get(best.id) || 0) ? person : best).id;
}

export function familyView(root, { heading = "Семейное дерево", headingTag = "h1" } = {}) {
  let data, focus, graph, graphKey, branchMode, sequence = 0, readAt = 0;
  let disposed = false;
  let people = new Map(), sources = new Map(), searchMatches = [];
  const openEditors = new Set();
  const counts = h("small", { role: "status" });
  const notice = h("small", { role: "status", class: "ft-notice" });
  const branch = h("section", { class: "ft-branch", "aria-label": "Ближайшие родственники" });
  const canvas = box("ft-canvas");
  const near = button("Ближайшие", () => setMode(true), "plain");
  const all = button("Всё дерево", () => setMode(false), "plain");
  const modes = box("ft-modes", near, all);
  const diagram = box("ft-diagram", modes, branch, canvas);
  const profile = h("aside", { class: "ft-profile", "aria-label": "Карточка человека" });
  const layout = box("ft-split", diagram, profile);
  const search = input("Имя или место", {
    type: "search", "aria-label": "Поиск по семье", "aria-controls": "family-person-results", "aria-expanded": "false"
  });
  const results = h("div", { id: "family-person-results", class: "ft-results", hidden: true });

  function hideSearch() {
    search.value = "";
    searchMatches = [];
    results.hidden = true;
    search.setAttribute("aria-expanded", "false");
  }

  function selectPerson(id, { reveal = false, showProfile = false } = {}) {
    if (!people.has(id)) return;
    focus = id;
    hideSearch();
    graph?.select(id, { reveal });
    if (branchMode) renderBranch();
    renderProfile();
    if (showProfile && layout.clientWidth < 760) profile.scrollIntoView({ block: "nearest" });
  }

  function edit(type, item = {}) {
    for (const entry of openEditors) if (!entry.editor.isOpen()) openEditors.delete(entry);
    const editor = editFamily(type, item, data, focus, (key, saved) => {
      if (key === "people") focus = saved.id;
      if (key === "relations" && ![saved.from_id, saved.to_id].includes(focus)) focus = saved.from_id;
      notice.textContent = "Сохранено в Вере";
      refresh();
    });
    openEditors.add({ type, id: item.id, editor });
  }

  function invalidateHiddenEditors(next) {
    const currentPeople = new Set(next.people.map(person => person.id));
    const currentRelations = new Set(next.relations.map(edge => edge.id));
    const removedPerson = data?.people.some(person => !currentPeople.has(person.id));
    for (const entry of openEditors) {
      const { type, id, editor } = entry;
      const hidden = type === "people" && id && !currentPeople.has(id) ||
        type === "relations" && (removedPerson || id && !currentRelations.has(id));
      if (hidden) editor.invalidate();
      if (hidden || !editor.isOpen()) openEditors.delete(entry);
    }
  }

  function showSources() {
    modal("Источники дерева",
      button("Добавить источник", () => edit("sources"), "primary", "plus"),
      ...data.sources.map(source => sourceCard(source, edit)));
  }

  function evidence(row) {
    const linked = (row.source_ids || []).map(id => sources.get(id)).filter(Boolean);
    return box("ft-facts",
      row.confidence && h("span", { class: "ft-confidence" }, "Достоверность · " + row.confidence),
      row.notes && box("ft-copy", row.notes.replace(/^Фото профиля: data:image\/jpeg;base64,[A-Za-z0-9+/=]+\n?/gm, "").trim()),
      row.questions && box("ft-copy", h("strong", {}, "Открытые вопросы"), h("div", {}, row.questions)),
      ...linked.map(source => sourceCard(source, edit)));
  }

  function personFacts(person) {
    const details = [["Рождение", person.birth], ["Смерть", person.death], ["Место", person.place],
      ["Пол", { male: "Мужской", female: "Женский" }[person.gender]]];
    const visible = details.filter(([, value]) => value);
    return visible.length && h("dl", { class: "ft-details" }, ...visible.map(([label, value]) =>
      box("ft-detail", h("dt", {}, label), h("dd", {}, value))));
  }

  function renderProfile() {
    const person = people.get(focus);
    if (!person) {
      profile.hidden = true;
      profile.replaceChildren();
      return;
    }
    profile.hidden = false;
    const links = data.relations.filter(edge => [edge.from_id, edge.to_id].includes(focus)).map(edge => {
      const direct = edge.from_id === focus;
      const name = edge.kind === "parent" ? direct ? "Ребёнок" : "Родитель" : labels[edge.kind] || kinds[edge.kind];
      return { edge, person: people.get(direct ? edge.to_id : edge.from_id), name };
    }).filter(link => link.person);
    profile.replaceChildren(
      box("ft-identity", portrait(person), h("h2", {}, person.name)),
      button("Изменить", () => edit("people", person), "plain ft-edit", "edit"),
      personFacts(person),
      evidence(person),
      byline(person),
      box("ft-row", h("strong", {}, "Родственные связи"),
        people.size > 1 && button("Добавить связь", () => edit("relations"), "plain", "plus")),
      ...links.map(({ edge, person: related, name }) => box("ft-record", box("ft-row",
        button(name + " · " + related.name, () => selectPerson(related.id, { reveal: true }), "text"),
        tool("Изменить связь", "edit", () => edit("relations", edge))), evidence(edge))));
  }

  function setMode(local) {
    branchMode = local;
    layout.classList.toggle("ft-overview", !local && people.size > 12);
    branch.hidden = !local;
    canvas.hidden = local;
    near.setAttribute("aria-pressed", String(local));
    all.setAttribute("aria-pressed", String(!local));
    if (local) renderBranch();
    else {
      branch.replaceChildren();
      requestAnimationFrame(() => { if (!branchMode) graph?.fit(); });
    }
  }

  function renderBranch() {
    const groups = { parents: [], partners: [], children: [], siblings: [], others: [] };
    for (const edge of data.relations) {
      const outgoing = edge.from_id === focus;
      if (!outgoing && edge.to_id !== focus) continue;
      const person = people.get(outgoing ? edge.to_id : edge.from_id);
      if (!person) continue;
      const group = edge.kind === "parent" ? (outgoing ? "children" : "parents") :
        edge.kind === "sibling" ? "siblings" : labels[edge.kind] ? "partners" : "others";
      groups[group].push({ person, edge });
    }
    const cards = (items, heading) => items.length ? box(items === groups.children ? "ft-tier ft-children" : "ft-tier",
      h("strong", { class: "ft-tier-title" }, heading),
      box("ft-tier-list", ...items.map(({ person, edge }) => {
        const uncertain = /гипотез|предполож|требует сверки|неизвестно, место/i.test(edge.confidence || "");
        const card = h("button", {
          type: "button", class: "ft-relative", title: edge.confidence || person.name,
          onclick: () => {
            selectPerson(person.id);
            branch.querySelector(".ft-anchor").focus({ preventScroll: true });
          }
        }, portrait(person), h("strong", {}, person.name));
        const info = uncertain ? "Требует проверки" : [person.birth, person.death].filter(Boolean).join(" — ");
        if (info) card.append(sub(info));
        return card;
      }))) : null;
    const selected = people.get(focus);
    branch.replaceChildren(
      cards(groups.parents, "Родители"),
      box("ft-tier ft-center", h("strong", { class: "ft-anchor", tabIndex: -1 }, portrait(selected), selected.name)),
      cards(groups.children, "Дети"),
      cards(groups.partners, "Супруги и партнёры"),
      cards(groups.siblings, "Братья и сёстры"),
      cards(groups.others, "Другие связи")
    );
    if (branch.childElementCount === 1) branch.append(sub("Связей пока нет. Выберите человека в поиске или откройте всё дерево."));
    branch.scrollTop = 0;
  }

  function renderGraph() {
    if (!people.size) {
      graph?.dispose();
      graph = null;
      graphKey = "";
      modes.hidden = branch.hidden = true;
      branch.replaceChildren();
      canvas.hidden = false;
      canvas.replaceChildren(box("ft-empty", h("h2", {}, "Добавьте первого человека")));
      renderProfile();
      return;
    }
    if (!people.has(focus)) focus = initialPerson(data.people, data.relations);
    const key = JSON.stringify([
      data.people.map(({ id, name, birth, death, place, confidence, rev }) => [id, name, birth, death, place, confidence, rev]),
      data.relations.map(({ id, from_id, to_id, kind, confidence }) => [id, from_id, to_id, kind, confidence])
    ]);
    if (key !== graphKey) {
      graph?.dispose();
      graph = createFamilyGraph({
        people: data.people, relations: data.relations, selectedId: focus,
        overview: people.size > 12, portrait,
        onPick: id => selectPerson(id, { showProfile: true })
      });
      canvas.replaceChildren(graph.element);
      modes.hidden = false;
      graphKey = key;
    }
    graph?.select(focus);
    setMode(branchMode ?? false);
    renderProfile();
  }

  function renderSearch() {
    const query = searchKey(search.value.trim());
    searchMatches = query ? [...people.values()].filter(p =>
      searchKey([p.name, p.place].join(" ")).includes(query)).slice(0, 20) : [];
    results.replaceChildren(...searchMatches.map(p =>
      button(p.name, () => selectPerson(p.id, { reveal: true, showProfile: true }), "plain")));
    if (query && !searchMatches.length) results.append(sub("Совпадений нет"));
    results.hidden = !query;
    search.setAttribute("aria-expanded", String(Boolean(query)));
  }

  search.oninput = renderSearch;
  const searchBox = box("ft-search", search, results);
  searchBox.onkeydown = event => {
    if (event.key === "Escape" && !results.hidden) {
      event.preventDefault();
      event.stopPropagation();
      hideSearch();
      search.focus();
    } else if (event.target === search && event.key === "ArrowDown") {
      const first = results.querySelector("button");
      if (first) {
        event.preventDefault();
        first.focus();
      }
    } else if (event.target === search && event.key === "Enter" && searchMatches.length) {
      event.preventDefault();
      selectPerson(searchMatches[0].id, { reveal: true, showProfile: true });
    }
  };
  searchBox.onfocusout = event => {
    if (!searchBox.contains(event.relatedTarget)) {
      results.hidden = true;
      search.setAttribute("aria-expanded", "false");
    }
  };
  search.onfocus = renderSearch;

  const addPerson = button("Добавить человека", () => edit("people"), "primary", "plus");
  const library = button("Источники", showSources, "plain");
  addPerson.disabled = library.disabled = search.disabled = true;

  async function refresh() {
    if (disposed) return;
    const mine = ++sequence;
    try {
      const next = visibleTree(await api("family"));
      if (mine !== sequence) return;
      readAt = Date.now();
      counts.textContent = "Людей " + next.people.length + " · Связей " + next.relations.length +
        " · Источников " + next.sources.length;
      if (JSON.stringify(data) === JSON.stringify(next)) return;
      invalidateHiddenEditors(next);
      data = next;
      people = new Map(data.people.map(person => [person.id, person]));
      sources = new Map(data.sources.map(source => [source.id, source]));
      addPerson.disabled = library.disabled = search.disabled = false;
      renderGraph();
      if (!results.hidden) renderSearch();
      else {
        searchMatches = [];
        results.replaceChildren();
      }
    } catch (err) {
      if (mine === sequence) counts.textContent = (readAt ? staleText(readAt) + " " : "") + "Не удалось обновить дерево. " + err.message;
    }
  }

  profile.hidden = true;
  root.replaceChildren(box("page ft-page",
    box("ft-toolbar", box("ft-heading", h(headingTag, {}, heading), counts), searchBox,
      tool("Обновить дерево", "refresh", refresh), library, addPerson),
    notice, layout));
  refresh();
  return {
    refresh,
    dispose() {
      disposed = true;
      sequence += 1;
      graph?.dispose();
      for (const entry of openEditors) entry.editor.invalidate();
    },
  };
}
