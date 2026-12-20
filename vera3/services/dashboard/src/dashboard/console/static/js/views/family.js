import { api, box, button, h, input, stamp, sub, svg, tool } from "../kit.js";
import { parseRoute } from "../apps.js";
import { editFamily, kinds } from "./family-editor.js";

const years = p => [p.birth || (p.death && "?"), p.death].filter(Boolean).join(" — ");
const labels = { spouse: "Супруг(а)", partner: "Партнёр", sibling: "Брат / сестра" };
const initials = name => name.trim().split(/\s+/).slice(0, 2).map(s => s[0]).join("").toUpperCase();

// Each edge refers only to the selected person. Never infer a second parent from a marriage.
function branch(person, links, pick) {
  const groups = [
    links.filter(l => l.role === "Родитель"),
    [{ person, role: "В центре" }],
    links.filter(l => l.role === "Ребёнок")
  ];
  const peers = links.filter(l => l.edge.kind !== "parent");
  peers.forEach((peer, i) => i % 2 ? groups[1].unshift(peer) : groups[1].push(peer));
  const depth = groups[0].length ? 1 : 0;
  const pitch = 158, step = 122;
  const width = Math.max(...groups.map(row => row.length)) * pitch;
  const height = (1 + depth + Number(!!groups[2].length)) * step;
  const cx = width / 2 - (peers.length % 2) * pitch / 2, cy = depth * step + step / 2;
  const wires = svg("svg", { width, height, "aria-hidden": "true" });
  const tree = box("ft-tree", wires);
  groups.forEach((row, index) => row.forEach(({ person: p, role, edge }, i) => {
    const x = width / 2 + (i - (row.length - 1) / 2) * pitch;
    const y = cy + (index - 1) * step;
    if (edge) {
      const mid = (y + cy) / 2;
      const path = index === 1 ? "M" + cx + " " + (cy - 38) + " V" + (cy - 53) + " H" + x + " V" + cy :
        "M" + cx + " " + cy + " V" + mid + " H" + x + " V" + y;
      wires.append(svg("path", { d: path, class: index === 1 ? "ft-peer" : "" }));
    }
    const node = h("button", { type: "button", class: "ft-node", title: p.name,
      "aria-pressed": !edge, onclick: () => pick(p) }, sub(role), h("strong", {}, p.name), sub(years(p) || p.place || "·"));
    node.style.left = x + "px";
    node.style.top = y + "px";
    tree.append(node);
  }));
  const viewport = box("ft-viewport", tree);
  requestAnimationFrame(() => { viewport.scrollLeft = cx - viewport.clientWidth / 2; });
  return viewport;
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

function sourceCard(s, edit) {
  const title = sourceTitle(s);
  return box("ft-record", box("ft-row", title, tool("Изменить источник", "edit", () => edit("sources", s))),
    s.notes && box("ft-copy", s.notes), byline(s));
}

const byline = row => row.actor && sub([row.actor, stamp(row.updated_at)].join(" · "));

export function familyView(root) {
  let data, focus, tab = "tree", sequence = 0;
  const content = box("ft-content"), tabs = box("ft-row"), status = h("small", { role: "status" });
  const search = input("Поиск по имени или месту", { type: "search", "aria-label": "Поиск по семье" });
  function pick(p) {
    focus = p.id;
    search.value = "";
    tab = "tree";
    render();
  }
  function edit(type, item = {}) {
    editFamily(type, item, data, focus, (key, row) => {
      if (key === "people") { focus = row.id; tab = "tree"; }
      if (key === "relations" && ![row.from_id, row.to_id].includes(focus)) focus = row.from_id;
      search.value = "";
      refresh(true);
    });
  }
  function evidence(row) {
    const sources = data.sources.filter(s => row.source_ids?.includes(s.id));
    return box("ft-facts", row.notes && box("ft-copy", row.notes),
      row.confidence && sub("Достоверность · " + row.confidence),
      row.questions && box("ft-copy", "Вопросы · " + row.questions),
      ...sources.map(s => sourceCard(s, edit)), byline(row));
  }
  function render() {
    if (!data) return;
    const { people, relations, sources } = data;
    const query = search.value.toLocaleLowerCase().trim();
    const mode = query ? "people" : tab;
    tabs.replaceChildren(...[["tree", "Дерево"], ["people", "Люди"], ["sources", "Источники"]].map(([key, title]) =>
      h("button", { type: "button", class: "plain", "aria-pressed": mode === key, onclick: () => {
        tab = key; search.value = ""; render();
      } }, title)));
    content.replaceChildren();
    if (mode === "sources") {
      content.append(button("Добавить источник", () => edit("sources"), "plain", "plus"),
        ...sources.map(s => sourceCard(s, edit)));
      if (!sources.length) content.append(sub("Сохраните ссылку на документ или запишите семейное воспоминание."));
      return;
    }
    if (!people.length) {
      content.append(box("ft-empty", h("h2", {}, "Начните с одного человека"),
        sub("После добавления второго человека можно указать родство и связать записи с источниками.")));
      return;
    }
    if (mode === "people") {
      const found = people.filter(p => [p.name, p.place].join(" ").toLocaleLowerCase().includes(query));
      if (!found.length) content.append(sub("Совпадений нет"));
      content.append(box("ft-list", ...found.map(p => h("button", { class: "plain", type: "button",
        onclick: () => pick(p) }, h("strong", {}, p.name), sub([years(p), p.place].filter(Boolean).join(" · "))))));
      return;
    }
    const lookup = new Map(people.map(p => [p.id, p]));
    if (!lookup.has(focus)) {
      const degree = new Map();
      for (const e of relations) for (const id of [e.from_id, e.to_id]) degree.set(id, (degree.get(id) || 0) + 1);
      focus = people.reduce((a, b) => (degree.get(a.id) || 0) >= (degree.get(b.id) || 0) ? a : b).id;
    }
    const p = lookup.get(focus);
    const links = relations.filter(e => [e.from_id, e.to_id].includes(focus)).map(edge => {
      const direct = edge.from_id === focus;
      const role = edge.kind === "parent" ? direct ? "Ребёнок" : "Родитель" : labels[edge.kind] || kinds[edge.kind];
      return { edge, person: lookup.get(direct ? edge.to_id : edge.from_id), role };
    }).filter(l => l.person);
    const profile = box("ft-profile", box("ft-row", box("ft-initials", initials(p.name)), h("h2", {}, p.name),
      tool("Изменить человека", "edit", () => edit("people", p))),
      sub([years(p), p.place, { male: "Мужской", female: "Женский" }[p.gender]].filter(Boolean).join(" · ")),
      evidence(p), box("ft-row", h("strong", {}, "Связи · " + links.length),
        people.length > 1 ? button("Добавить связь", () => edit("relations"), "plain", "plus") : sub("Добавьте ещё человека")),
      ...links.map(({ edge, person, role }) => box("ft-record", box("ft-row",
        button(role + " · " + person.name, () => pick(person), "text"),
        tool("Изменить связь", "edit", () => edit("relations", edge))), evidence(edge))));
    content.append(box("ft-split", box("ft-branch", branch(p, links, pick),
      sub(links.length ? "Выберите человека, чтобы увидеть его ближайших родственников." : "Для этого человека пока нет связей.")), profile));
  }

  async function refresh(force = false) {
    const mine = ++sequence;
    try {
      const next = await api("family");
      if (mine !== sequence) return;
      status.textContent = "Людей " + next.people.length + "   ·   Связей " + next.relations.length + "   ·   Источников " + next.sources.length;
      if (force || JSON.stringify(data) !== JSON.stringify(next)) {
        data = next;
        add.disabled = false;
        render();
      }
    } catch (err) {
      if (mine === sequence) status.textContent = "Не удалось обновить дерево. " + err.message;
    }
  }
  search.oninput = render;
  const add = button("Добавить человека", () => edit("people"), "primary", "plus");
  add.disabled = true;
  root.replaceChildren(box("page ft-page", box("ft-row", box("ft-heading", h("h1", {}, "Семейное дерево"), status),
    tool("Обновить дерево", "refresh", () => refresh(true)), add), box("ft-row", tabs, search), content));
  refresh();
  return { refresh: () => refresh() };
}
