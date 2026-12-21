const CARD_WIDTH = 172;
const CARD_HEIGHT = 78;
const COLUMN_GAP = 30;
const ROW_GAP = 80;
const CANVAS_PADDING = 24;
const COMPONENT_GAP = 44;
const COLUMN_STEP = CARD_WIDTH + COLUMN_GAP;
const ROW_STEP = CARD_HEIGHT + ROW_GAP;
const names = new Intl.Collator("ru");
const peerPriority = { spouse: 0, partner: 0, sibling: 1, other: 2 };

function connectedComponents(personIds, edges) {
  const links = new Map(personIds.map(id => [id, []]));
  for (const edge of edges) {
    links.get(edge.from).push(edge);
    links.get(edge.to).push(edge);
  }
  const seen = new Set();
  const components = [];
  for (const first of personIds) {
    if (seen.has(first)) continue;
    const ids = [first], componentEdges = new Set();
    seen.add(first);
    for (const id of ids) {
      for (const edge of links.get(id)) {
        componentEdges.add(edge);
        const next = edge.from === id ? edge.to : edge.from;
        if (seen.has(next)) continue;
        seen.add(next);
        ids.push(next);
      }
    }
    components.push({ ids, edges: [...componentEdges] });
  }
  return components;
}

function generationGroups(ids, parents, peers) {
  const groupOf = new Map(ids.map(id => [id, id]));
  const members = new Map(ids.map(id => [id, [id]]));
  function parentGraph() {
    const children = new Map([...members.keys()].map(group => [group, new Set()]));
    for (const { from, to } of parents) children.get(groupOf.get(from)).add(groupOf.get(to));
    return children;
  }
  function reaches(children, from, to) {
    const pending = new Set([from]);
    for (const group of pending) {
      if (group === to) return true;
      for (const child of children.get(group)) pending.add(child);
    }
    return false;
  }

  // Keep peers together only when that cannot collapse an ancestor path.
  let children = parentGraph();
  const ordered = [...peers].sort((a, b) => (peerPriority[a.kind] ?? 3) - (peerPriority[b.kind] ?? 3));
  for (const { from, to } of ordered) {
    const a = groupOf.get(from), b = groupOf.get(to);
    if (a === b || reaches(children, a, b) || reaches(children, b, a)) continue;
    const attached = members.get(b);
    for (const id of attached) groupOf.set(id, a);
    members.get(a).push(...attached);
    members.delete(b);
    children = parentGraph();
  }

  const indegree = new Map([...members.keys()].map(group => [group, 0]));
  for (const targets of children.values()) {
    for (const target of targets) indegree.set(target, indegree.get(target) + 1);
  }
  const depth = new Map([...members.keys()].map(group => [group, 0]));
  const ready = [...members.keys()].filter(group => !indegree.get(group));
  for (const group of ready) {
    for (const child of children.get(group)) {
      depth.set(child, Math.max(depth.get(child), depth.get(group) + 1));
      indegree.set(child, indegree.get(child) - 1);
      if (!indegree.get(child)) ready.push(child);
    }
  }
  // Align short ancestor chains with the nearest child, even if the other
  // parent has more known generations. Keep every parent above every child.
  for (const group of ready.reverse()) {
    const next = children.get(group);
    if (next.size) depth.set(group, Math.min(...[...next].map(child => depth.get(child))) - 1);
  }
  return { groupOf, members, depth };
}

function orderRows(ids, parents, peers, index) {
  const { groupOf, members, depth } = generationGroups(ids, parents, peers);
  const rows = Array.from({ length: Math.max(...depth.values()) + 1 }, () => []);
  for (const group of members.keys()) rows[depth.get(group)].push(group);
  const parentGroups = new Map([...members.keys()].map(group => [group, new Set()]));
  const childGroups = new Map([...members.keys()].map(group => [group, new Set()]));
  for (const { from, to } of parents) {
    const parent = groupOf.get(from), child = groupOf.get(to);
    if (depth.get(parent) >= depth.get(child)) continue;
    parentGroups.get(child).add(parent);
    childGroups.get(parent).add(child);
  }
  const stable = (a, b) => index.get(a) - index.get(b);
  const positions = new Map();
  function place(row) {
    let start = -row.reduce((sum, group) => sum + members.get(group).length, 0) / 2;
    for (const group of row) {
      const size = members.get(group).length;
      positions.set(group, start + size / 2);
      start += size;
    }
  }
  function sweep(order, neighbors) {
    for (const row of order) {
      const scores = new Map(row.map(group => {
        const linked = [...neighbors.get(group)];
        return [group, linked.length ?
          linked.reduce((sum, id) => sum + positions.get(id), 0) / linked.length : positions.get(group)];
      }));
      row.sort((a, b) => scores.get(a) - scores.get(b) || stable(a, b));
      place(row);
    }
  }
  for (const row of rows) {
    row.sort(stable);
    place(row);
  }
  sweep(rows, parentGroups);
  sweep([...rows].reverse(), childGroups);
  sweep(rows, parentGroups);

  const partnerLinks = new Map(ids.map(id => [id, []]));
  for (const { from, to, kind } of peers) {
    if (groupOf.get(from) !== groupOf.get(to) || peerPriority[kind] !== 0) continue;
    partnerLinks.get(from).push(to);
    partnerLinks.get(to).push(from);
  }
  return rows.map(row => row.flatMap(group => {
    const ordered = new Set();
    for (const id of members.get(group).sort(stable)) {
      if (ordered.has(id)) continue;
      ordered.add(id);
      for (const partner of partnerLinks.get(id).sort(stable)) ordered.add(partner);
    }
    return [...ordered];
  }));
}

const point = (x, y) => ({ x, y });
const centerX = node => node.x + CARD_WIDTH / 2;

function routeEdge(from, to, kind, outerX) {
  const x1 = centerX(from), x2 = centerX(to);
  if (from.y === to.y) {
    const direction = Math.sign(x2 - x1);
    const y = from.y + CARD_HEIGHT / 2;
    const start = x1 + direction * CARD_WIDTH / 2, end = x2 - direction * CARD_WIDTH / 2;
    if (Math.abs(x2 - x1) <= COLUMN_STEP) return [point(start, y), point(end, y)];
    const lift = from.y - 16;
    const a = start + direction * COLUMN_GAP / 3, b = end - direction * COLUMN_GAP / 3;
    return [point(start, y), point(a, y), point(a, lift), point(b, lift), point(b, y), point(end, y)];
  }
  const down = from.y < to.y;
  const y1 = from.y + (down ? CARD_HEIGHT : 0), y2 = to.y + (down ? 0 : CARD_HEIGHT);
  if (Math.abs(to.y - from.y) <= ROW_STEP) {
    const mid = (y1 + y2) / 2;
    return [point(x1, y1), point(x1, mid), point(x2, mid), point(x2, y2)];
  }
  const direction = down ? 1 : -1;
  const offset = kind === "parent" ? ROW_GAP / 3 : ROW_GAP / 4;
  const a = y1 + direction * offset, b = y2 - direction * offset;
  return [point(x1, y1), point(x1, a), point(outerX, a), point(outerX, b), point(x2, b), point(x2, y2)];
}

function layoutComponent({ ids, edges }, index) {
  const parents = edges.filter(edge => edge.kind === "parent");
  const peers = edges.filter(edge => edge.kind !== "parent");
  const rows = orderRows(ids, parents, peers, index);
  const span = count => count * COLUMN_STEP - COLUMN_GAP;
  const width = span(Math.max(...rows.map(row => row.length)));
  const nodes = rows.flatMap((row, rank) => row.map((id, column) => ({
    id, x: (width - span(row.length)) / 2 + column * COLUMN_STEP,
    y: rank * ROW_STEP, width: CARD_WIDTH, height: CARD_HEIGHT
  })));
  const byId = new Map(nodes.map(node => [node.id, node]));
  let outer = width;
  const routes = edges.map(edge => {
    const from = byId.get(edge.from), to = byId.get(edge.to);
    if (Math.abs(to.y - from.y) > ROW_STEP) outer += outer === width ? 20 : 8;
    return { ...edge, points: routeEdge(from, to, edge.kind, outer) };
  });
  return { width: outer, height: (rows.length - 1) * ROW_STEP + CARD_HEIGHT, nodes, edges: routes };
}

export function layoutFamilyGraph(people = [], relations = []) {
  const records = new Map();
  for (const person of people || []) {
    if (typeof person?.id === "string" && person.id && !records.has(person.id)) records.set(person.id, person);
  }
  if (!records.size) return { width: 0, height: 0, nodes: [], edges: [] };
  const ids = [...records.keys()].sort((a, b) =>
    names.compare(records.get(a).name || "", records.get(b).name || "") || names.compare(a, b));
  const index = new Map(ids.map((id, position) => [id, position]));
  const edges = [];
  for (const edge of relations || []) {
    if (!edge || edge.from_id === edge.to_id || !records.has(edge.from_id) || !records.has(edge.to_id)) continue;
    edges.push({ id: edge.id || edges.length, from: edge.from_id, to: edge.to_id, kind: edge.kind || "other" });
  }
  edges.sort((a, b) => index.get(a.from) - index.get(b.from) || index.get(a.to) - index.get(b.to) ||
    names.compare(a.kind, b.kind) || names.compare(String(a.id), String(b.id)));
  const components = connectedComponents(ids, edges).sort((a, b) => b.ids.length - a.ids.length)
    .map(component => layoutComponent(component, index));
  const targetWidth = Math.max(components[0].width, ...components.map(c => c.width),
    Math.min(4, components.length) * (CARD_WIDTH + COMPONENT_GAP) - COMPONENT_GAP);
  const nodes = [], routes = [];
  let x = 0, y = 0, rowHeight = 0, width = 0;
  for (const component of components) {
    if (x && x + component.width > targetWidth) {
      x = 0;
      y += rowHeight + COMPONENT_GAP;
      rowHeight = 0;
    }
    const dx = x + CANVAS_PADDING, dy = y + CANVAS_PADDING;
    nodes.push(...component.nodes.map(node => ({ ...node, x: node.x + dx, y: node.y + dy })));
    routes.push(...component.edges.map(edge => ({ ...edge, points: edge.points.map(p => point(p.x + dx, p.y + dy)) })));
    width = Math.max(width, x + component.width);
    rowHeight = Math.max(rowHeight, component.height);
    x += component.width + COMPONENT_GAP;
  }
  return { width: width + CANVAS_PADDING * 2, height: y + rowHeight + CANVAS_PADDING * 2, nodes, edges: routes };
}
