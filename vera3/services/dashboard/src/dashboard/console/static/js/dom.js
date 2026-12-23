/** Узлы строятся только через textContent: текст задач и событий не становится разметкой. */

const present = (c) => c !== null && c !== undefined && c !== false;

/** `replaceChildren` с тем же правилом, что у `h`: нативный печатает false и null словами. */
export const fill = (node, ...children) => node.replaceChildren(...children.filter(present));

/**
 * @param {string} tag
 * @param {Record<string, unknown>} [props] class, свойства DOM, on* — обработчики, data-*, aria-* и role
 * @param {...(Node|string|null|undefined|false)} children
 * @returns {HTMLElement}
 */
export function h(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === null || value === undefined) continue;
    if (key === "class") node.className = String(value);
    else if (key.startsWith("data-") || key.startsWith("aria-") || key === "role") node.setAttribute(key, String(value));
    else node[key] = value;
  }
  node.append(...children.filter(present));
  return node;
}
