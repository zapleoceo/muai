/** Одна строка для любого коннектора: значок, название, суть, состояние и стрелка. */
import { STATUS } from "../connector-states.js";
import { box, h, icon } from "../kit.js";

const ART = {
  threads:["at", "--ink"], instagram:["camera", "--s5"], telegram:["send", "--s1"], gmail:["mail", "--s8"],
  google:["mail", "--s8"], calendar:["calendar", "--s8"], slack:["hash", "--s4"], whatsapp:["phone", "--s2"], zalo:["chat", "--s6"],
  zalo_personal:["chat", "--s6"], listener:["mic", "--s3"], cloudflare:["cloud", "--s3"], sites:["cloud", "--s3"],
  "duet-wake":["clock", "--s7"], "duet-dot":["chat", "--s7"], "cloud-pickup":["play", "--s7"],
};

export const note = text => h("p", {class:"muted"}, text);
export const statusMark = (status, text = STATUS[status]) => h("span", {class:"cn-status", "data-status":status}, text);
export const facts = pairs => pairs.length > 0 && h("dl", {class:"facts"},
  ...pairs.flatMap(([name, value]) => [h("dt", {}, name), h("dd", {}, value)]));
/** Технические сведения одинаково свёрнуты в конце любой карточки; раскрыты, когда сбой именно там. */
export function more(nodes, open = false) {
  const shown = nodes.filter(Boolean);
  return shown.length > 0 && h("details", {class:"cn-more", open}, h("summary", {}, "Подробнее"), h("div", {class:"stack"}, ...shown));
}
/** Вопрос перед отключением. Кнопки передаёт вызывающий: отмена, затем подтверждение. */
export const question = (title, text, ...buttons) => h("div", {class:"connector-confirm", role:"group", "aria-label":title},
  h("strong", {}, title), note(text), box("toolbar", ...buttons));

/** @param item key, title, sub, group — категория, на узком экране только в карточке, status, action — кнопка владельца, art — ключ значка, symbol — рисунок без ключа */
export function connectorRow(item, open) {
  const [name, color] = ART[item.art ?? item.key] ?? [item.symbol ?? "links"];
  const symbol = h("span", {class:"cn-icon"}, icon(name, 17));
  if (color) symbol.style.setProperty("--c", `var(${color})`);
  return h("li", {class:"cn-row", "data-key":item.key},
    h("button", {type:"button", class:"cn-open", onclick:() => open(item.key)}, symbol,
      h("b", {}, item.title), item.status && statusMark(item.status), h("small", {}, item.sub, item.group && h("span", {}, " · " + item.group))),
    item.action, icon("next", 14));
}
