/** Мелкие детали разметки экрана Финансов: блоки, заголовки, кнопки, выбор и полоса. */
import { h } from "../dom.js";

export const div = (cls, ...children) => h("div", {class:"fin-" + cls}, ...children);
export const title = text => h("h2", {}, text);
export const note = text => h("p", {class:"fin-note"}, text);
export const bold = text => h("strong", {}, text);
export const btn = (label, onclick, cls="", props={}) => h("button",{type:"button",class:cls,onclick,...props},label);
const option = (value, name, selected) => h("option",{value, selected},name);
export const choose = (values, selected, props) => h("select",props,...Object.entries(values).map(
  ([id, label]) => option(id, label, id === selected)));
export const bar = (value, max, label) => h("progress", {max:Math.max(max,1e-8),value,"aria-label":label});
export const card = (...children) => div("card", ...children);
export const pair = (left,right) => div("pair",left,right);
/** Экран на виду: вкладка не скрыта, страница в документе и занимает место. */
export const visible = page => !document.hidden && page.isConnected && !!page.getClientRects().length;
