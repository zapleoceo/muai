/** Лицо по модели. Одна таблица: семейство → знак для запасного портрета и разработчик, от которого цвет фона. */
import { svg } from "./kit.js";

// Порядок важен: первое совпадение. Версия и место запуска лицо не меняют.
export const FAMILIES = [
  ["opus", /opus/i, "Opus", "claude"],
  ["sonnet", /sonnet/i, "Sonnet", "claude"],
  ["haiku", /haiku/i, "Haiku", "claude"],
  ["fable", /fable/i, "Fable", "claude"],
  ["sol", /\bsol\b/i, "Sol", "gpt"],
  ["astra", /\bastra\b/i, "Astra", "gpt"],
  ["gpt", /gpt|codex/i, "GPT", "gpt"],
  ["gemini", /gemini/i, "Gemini", "gemini"],
];

export function familyOf(model) {
  const row = FAMILIES.find(([, match]) => match.test(model ?? ""));
  return row ? {id:row[0], name:row[2], maker:row[3]} : null;
}

/** «Opus 5.6» для таблички на столе. Незнакомая модель подписана своим именем. */
export function modelTitle(model) {
  if (!model) return null;
  model = model.split(" · ")[0];  // дальше среда и комната, на табличке они не нужны
  const family = familyOf(model), version = model.match(/\d+(?:[.-]\d{1,2}(?!\d))?/)?.[0].replace("-", ".");
  return family ? [family.name, version].filter(Boolean).join(" ") : model.split("/").at(-1);
}

const part = (tag, attrs) => svg(tag, attrs);

/** Модель неизвестна: силуэт без черт. */
export const silhouette = () => svg("svg", {viewBox:"0 0 40 40"},
  part("circle", {cx:20, cy:15.5, r:7, fill:"currentColor"}), part("path", {d:"M6 40a14 13 0 0 1 28 0Z", fill:"currentColor"}));

// Программы без модели отличаются предметом: трубка с письмом, фонарь, искра памяти, лупа.
const GEAR = {
  dispatcher:() => [part("path", {d:"M8 19v-4a12 12 0 0 1 24 0v4", fill:"none", stroke:"var(--bot-trim)", "stroke-width":2.4}),
    part("rect", {x:5, y:17, width:5, height:8, rx:2.4, fill:"var(--bot-trim)"}), part("rect", {x:30, y:17, width:5, height:8, rx:2.4, fill:"var(--bot-trim)"}),
    part("path", {d:"M32.5 25q0 4.5-7 4.5", fill:"none", stroke:"var(--bot-trim)", "stroke-width":1.8})],
  watch:() => [part("path", {d:"M10 12.5q1-7 10-7t10 7Z", fill:"var(--bot-trim)"}), part("rect", {x:7.5, y:11.5, width:25, height:3, rx:1.5, fill:"var(--bot-trim)"}),
    part("circle", {cx:20, cy:9, r:1.8, fill:"#fff"})],
  vera:() => [part("path", {d:"M20 1.5q.6 4.4 5 5-4.4.6-5 5-.6-4.4-5-5 4.4-.6 5-5Z", fill:"var(--bot-trim)"})],
  sniffer:() => [part("path", {d:"M20 11V6", stroke:"var(--bot-trim)", "stroke-width":2}), part("circle", {cx:20, cy:5, r:2.4, fill:"var(--bot-trim)"})],
};
export const isBot = id => Object.hasOwn(GEAR, id);

export const bot = id => svg("svg", {viewBox:"0 0 40 40", class:"bot", "data-bot":id},
  part("path", {d:"M7 41q0-9 13-9t13 9Z", fill:"var(--bot-body)"}), part("circle", {cx:20, cy:36.5, r:1.7, fill:"var(--bot-eye)"}),
  part("rect", {x:9.5, y:12.5, width:21, height:18, rx:6.5, fill:"var(--bot-body)"}),
  part("rect", {x:12, y:16.5, width:16, height:8, rx:4, fill:"#0d1a28"}),
  part("circle", {cx:16.5, cy:20.5, r:1.9, fill:"var(--bot-eye)"}), part("circle", {cx:23.5, cy:20.5, r:1.9, fill:"var(--bot-eye)"}),
  part("path", {d:"M17 27.5h6", stroke:"#0d1a28", "stroke-width":1.4, "stroke-linecap":"round"}),
  ...GEAR[id]());
