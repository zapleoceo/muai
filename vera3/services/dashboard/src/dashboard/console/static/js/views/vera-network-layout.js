const TURN = Math.PI * (3 - Math.sqrt(5));
const CELL = 72;
const ITERATIONS = 42;

/** Stable, bounded-force layout in model coordinates. Only relationships in the snapshot act as springs. */
export function networkLayout(nodes, relationships) {
  const points = [...nodes].sort((a, b) => b.degree - a.degree || a.id - b.id).map((data, index) => {
    const distance = 29 * Math.sqrt(index);
    return { data, x: Math.cos(index * TURN) * distance, y: Math.sin(index * TURN) * distance };
  });
  const byId = new Map(points.map(p => [p.data.id, p]));
  const edges = relationships.flatMap(edge => {
    const from = byId.get(edge.source), to = byId.get(edge.target);
    return from && to && from !== to ? [{ from, to, edge }] : [];
  });

  for (let step = 0; step < ITERATIONS && points.length > 1; step++) {
    const grid = new Map(), damping = 1 - step / (ITERATIONS + 5);
    for (const p of points) {
      p.dx = -p.x * .014;
      p.dy = -p.y * .014;
      p.column = Math.floor(p.x / CELL);
      p.row = Math.floor(p.y / CELL);
      const key = p.column + "," + p.row;
      if (!grid.has(key)) grid.set(key, []);
      grid.get(key).push(p);
    }
    for (const p of points) {
      for (let i = -1; i <= 1; i++) for (let j = -1; j <= 1; j++) {
        const near = grid.get((p.column + i) + "," + (p.row + j));
        for (const other of near || []) {
          if (p === other) continue;
          const x = p.x - other.x, y = p.y - other.y;
          const distance = Math.hypot(x, y);
          if (distance > CELL) continue;
          const force = (CELL - distance) / Math.max(4, distance) * .34;
          p.dx += x * force;
          p.dy += y * force;
        }
      }
    }
    for (const { from, to, edge } of edges) {
      const x = from.x - to.x, y = from.y - to.y;
      const distance = Math.max(1, Math.hypot(x, y));
      const force = (distance - 62) / distance * (.02 + (edge.weight ?? 0) * .025);
      from.dx -= x * force;
      from.dy -= y * force;
      to.dx += x * force;
      to.dy += y * force;
    }
    for (const p of points) {
      p.x += Math.max(-16, Math.min(16, p.dx)) * damping;
      p.y += Math.max(-16, Math.min(16, p.dy)) * damping;
    }
  }
  const halfWidth = Math.max(40, ...points.map(p => Math.abs(p.x)));
  const halfHeight = Math.max(40, ...points.map(p => Math.abs(p.y)));
  return { points, edges, halfWidth, halfHeight };
}
