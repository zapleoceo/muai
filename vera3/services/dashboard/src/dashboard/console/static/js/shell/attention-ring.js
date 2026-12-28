/** Счётчик «что зависло»: одна цифра и кольцо вокруг неё. Синяя дуга — вопросы владельцу,
 * красная — блокировки; длина дуги по доле, ненулевая дуга видна всегда. Ноль — счётчика нет.
 * Компонент ничего не знает о разделах: ему отдают `{questions, blocked}` и узел, где он живёт. */

const SVG = "http://www.w3.org/2000/svg";
const RADIUS = 10;
const LENGTH = 2 * Math.PI * RADIUS;
/** Самая короткая видимая дуга и просвет между дугами, в долях круга. */
export const MIN_ARC = 0.1;
export const GAP = 0.03;
const SHOWN_MAX = 99;

const plural = (n, [one, few, many]) => {
  const rest = n % 100;
  if (rest > 10 && rest < 15) return many;
  return [many, one, few, few, few][n % 10] ?? many;
};

/** «3 вопроса, 2 блокировки»; нулевая часть не называется. */
export function attentionLabel({ questions = 0, blocked = 0 }) {
  return [
    questions && `${questions} ${plural(questions, ["вопрос", "вопроса", "вопросов"])}`,
    blocked && `${blocked} ${plural(blocked, ["блокировка", "блокировки", "блокировок"])}`,
  ].filter(Boolean).join(", ");
}

/** Дуги по часовой стрелке от верха: `[{kind, start, length}]` в долях круга. */
export function arcs({ questions = 0, blocked = 0 }) {
  if (!questions && !blocked) return [];
  if (!questions || !blocked) return [{ kind: questions ? "questions" : "blocked", start: 0, length: 1 }];
  const room = 1 - 2 * GAP;
  const ask = Math.max(questions / (questions + blocked), MIN_ARC);
  const block = Math.max(blocked / (questions + blocked), MIN_ARC);
  const scale = room / (ask + block);
  return [
    { kind: "questions", start: 0, length: ask * scale },
    { kind: "blocked", start: ask * scale + GAP, length: block * scale },
  ];
}

const svg = (name, attrs = {}) => {
  const node = document.createElementNS(SVG, name);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
  return node;
};

function draw(node, counts) {
  const { questions = 0, blocked = 0 } = counts;
  const label = attentionLabel(counts);
  const total = questions + blocked;
  node.dataset.questions = String(questions);
  node.dataset.blocked = String(blocked);
  node.title = label;
  node.setAttribute("aria-label", label);
  node.querySelector(".attn-number").textContent = total > SHOWN_MAX ? `${SHOWN_MAX}+` : String(total);
  const picture = node.querySelector("svg");
  picture.querySelectorAll(".attn-arc").forEach((arc) => arc.remove());
  const whole = arcs(counts).length === 1;
  for (const arc of arcs(counts)) {
    picture.append(svg("circle", {
      class: `attn-arc ${arc.kind}`, cx: 12, cy: 12, r: RADIUS, fill: "none",
      "stroke-dasharray": `${arc.length * LENGTH} ${LENGTH}`,
      "stroke-dashoffset": String(-arc.start * LENGTH),
      "stroke-linecap": whole ? "butt" : "round",
    }));
  }
}

/** Узел-счётчик. Читалке — одна подпись, внутренности скрыты. */
export function ring(counts) {
  const node = document.createElement("span");
  node.className = "attn";
  node.setAttribute("role", "img");
  const picture = svg("svg", { viewBox: "0 0 24 24", "aria-hidden": "true", focusable: "false" });
  picture.append(svg("circle", { class: "attn-track", cx: 12, cy: 12, r: RADIUS, fill: "none" }));
  const number = document.createElement("span");
  number.className = "attn-number";
  number.setAttribute("aria-hidden", "true");
  node.append(picture, number);
  draw(node, counts);
  return node;
}

/** Показать, обновить или убрать счётчик в `slot`; без изменений DOM не трогается. */
export function paintAttention(slot, counts = {}) {
  const have = slot.querySelector(":scope > .attn");
  if (!(counts.questions || counts.blocked)) {
    have?.remove();
    return;
  }
  if (!have) slot.append(ring(counts));
  else if (have.dataset.questions !== String(counts.questions) || have.dataset.blocked !== String(counts.blocked)) draw(have, counts);
}

/** Сумма по списку частей `{questions, blocked}`. */
export const sumAttention = (parts) => parts.reduce(
  (all, part) => ({ questions: all.questions + (part?.questions ?? 0), blocked: all.blocked + (part?.blocked ?? 0) }),
  { questions: 0, blocked: 0 });
