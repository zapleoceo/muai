/** Load only on explicit expansion. Keep private content out of the live task store. */
import { api } from "../api.js";
import { h } from "../dom.js";
import { parseUtc } from "../format.js";
import { agentName } from "../ui.js";
import { fileView } from "./inbox-message.js";

function link(text) {
  if (!/^https:\/\//i.test(text) || /[?#@\\\s<>"'\u0000-\u001f]/.test(text)) return text;
  try {
    const url = new URL(text);
    if (url.protocol !== "https:" || !url.hostname || url.hostname === "api.telegram.org") return text;
    return h("a", {href:url.href, rel:"noreferrer noopener", referrerPolicy:"no-referrer"}, text);
  } catch { return text; }
}

function prose(text) {
  const block = h("div", {class:"source-prose", dir:"auto"});
  for (const paragraph of text.trim().split(/\n[ \t]*\n+/)) {
    const p = h("p");
    for (const token of paragraph.split(/(https:\/\/[^\s<>"']+)/gi)) {
      const url = token.replace(/[.,;:!)\]]+$/, "");
      if (/^https:\/\//i.test(url)) p.append(link(url), token.slice(url.length));
      else p.append(token);
    }
    block.append(p);
  }
  return block;
}

function message(box, data, id) {
  const date = parseUtc(data.at);
  const at = !!data.at && Number.isFinite(date.getTime()) && h("time", {dateTime:date.toISOString()},
    date.toLocaleString("ru-RU", {day:"numeric", month:"short", year:"numeric", hour:"2-digit", minute:"2-digit"}));
  const text = (data.body ?? data.text).trim();
  const files = id && data.attachments.length;
  box.replaceChildren(h("div", {class:"source-byline"},
    h("span", {}, data.source), at));
  if (data.sender) box.append(h("strong", {dir:"auto"}, data.sender));
  if (data.subject) box.append(h("div", {class:"source-subject", dir:"auto"}, data.subject));
  if (text) box.append(prose(text));
  if (data.transcript && data.transcript !== text) {
    box.append(h("details", {open:!text}, h("summary", {}, "Стенограмма"), prose(data.transcript)));
  }
  if (files) box.append(h("ul", {class:"inbox-files", "aria-label":"Вложения"},
    ...data.attachments.map((file, index) => fileView(id, file, index))));
  if (data.problem) box.append(h("p", {role:"status"}, "Часть вложений сейчас недоступна."));
  else if (!text && !data.transcript && !files && !data.subject) {
    box.append(h("p", {class:"muted"}, "В сообщении нет текста или вложений."));
  }
}

function disclosure(title, key, render, parent) {
  const content = h("div", {class:"source-content"});
  const details = h("details", {class:"task-source", "data-key":key, "data-local":key},
    h("summary", {}, title), content);
  let current;
  async function load() {
    current?.abort();
    content.replaceChildren();
    if (!details.open) return;
    const request = current = new AbortController();
    const status = h("div", {class:"muted", role:"status"}, "Загрузка источника…");
    content.append(status);
    try {
      await render(content, request.signal);
    } catch {
      if (request.signal.aborted || !details.isConnected) return;
      content.replaceChildren(h("div", {role:"status"}, "Источник скрыт, удалён или временно недоступен."),
        h("button", {type:"button", class:"ghost", onclick:load}, "Повторить"));
    }
  }
  parent?.addEventListener("abort", () => current?.abort(), {once:true});
  details.addEventListener("toggle", load);
  return details;
}

async function event(box, id, signal) {
  const data = await api.inboxMessage(id, signal);
  if (signal.aborted || !box.isConnected) return;
  message(box, data, id);
}

export function taskSource(card) {
  const {room, task_id:id} = card.item;
  return disclosure("Источник задачи", "source:" + room + ":" + id, async (box, signal) => {
    const data = await api.taskSource(room, id, signal);
    if (signal.aborted || !box.isConnected) return;
    const events = data.events.filter(value => /^[1-9][0-9]{0,18}$/.test(value));
    box.replaceChildren();
    if (events.length === 1 && !data.links.length) await event(box, events[0], signal);
    else if (events.length) {
      events.forEach((key, i) => box.append(disclosure("Сообщение " + (i + 1), "event:" + key,
        (slot, inner) => event(slot, key, inner), signal)));
    } else if (data.message) message(box, data.message);
    else {
      const created = card.events.find(entry => entry.kind === "created");
      message(box, {source:"Постановка в Офисе", at:card.created_at, sender:agentName(card.created_by),
        text:created?.text || card.item.title, attachments:[]});
      if (!data.links.length) box.append(h("p", {class:"muted"}, "Отдельное исходное сообщение не привязано."));
    }
    if (signal.aborted || !box.isConnected) return;
    if (data.links.length) box.append(h("ul", {class:"source-links"},
      ...data.links.map(value => h("li", {}, link(value)))));
  });
}
