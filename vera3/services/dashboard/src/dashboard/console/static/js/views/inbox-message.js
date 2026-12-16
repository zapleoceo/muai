/** Private content is loaded only while a personal event is open. */
import { api } from "../api.js";
import { h } from "../dom.js";

function size(bytes) {
  if (!(bytes > 0)) return "";
  if (bytes < 1024) return bytes + " Б";
  const mb = bytes >= 1048576;
  return (bytes / (mb ? 1048576 : 1024)).toLocaleString("ru", {maximumFractionDigits:1}) +
    (mb ? " МБ" : " КБ");
}

function fileView(id, file, index) {
  // Only local paths built from the event ID and position, never a source URL.
  const href = "api/inbox/" + encodeURIComponent(id) + "/files/" + index;
  const status = h("span", {class:"inbox-file-status", role:"status"}, file.problem);
  const link = h("a", {href, download:file.name, referrerPolicy:"no-referrer"}, file.name);
  const block = h("li", {class:"inbox-file"},
    h("div", {class:"inbox-file-info"}, file.problem ? h("span", {}, file.name) : link,
      file.size > 0 && h("small", {}, size(file.size))), status);
  if (file.problem) return block;
  if (file.image) {
    const image = h("img", {alt:file.name, decoding:"async", loading:"lazy", referrerPolicy:"no-referrer"});
    image.onerror = () => {
      image.remove();
      status.textContent = "Предпросмотр недоступен";
    };
    image.src = href;
    block.prepend(image);
  }
  link.onclick = async event => {
    event.preventDefault();
    if (link.hasAttribute("aria-busy")) return;
    link.setAttribute("aria-busy", "true");
    status.textContent = "Загрузка…";
    try {
      const response = await fetch(href, {cache:"no-store", credentials:"same-origin", redirect:"error"});
      if (!response.ok) throw new Error();
      const blob = URL.createObjectURL(await response.blob());
      h("a", {href:blob, download:file.name}).click();
      setTimeout(() => URL.revokeObjectURL(blob), 1000);
      status.textContent = "";
    } catch {
      status.textContent = "Файл недоступен. Попробуйте ещё раз.";
    } finally { link.removeAttribute("aria-busy"); }
  };
  return block;
}

export function bindMessage(card, row, container) {
  if (!/^[0-9]+$/.test(row.id) || row.decision === "work") return;
  const original = [...container.childNodes];
  let current;
  async function load() {
    current?.abort();
    const request = current = new AbortController();
    container.replaceChildren(...original);
    if (!card.open) return;
    const status = h("div", {class:"muted", role:"status"}, "Загрузка сообщения…");
    container.append(status);
    try {
      const result = await api.inboxMessage(row.id, request.signal);
      if (request.signal.aborted || !card.isConnected) return;
      if (typeof result.text !== "string" || !Array.isArray(result.attachments)) throw new Error();
      const text = result.text || row.text;
      container.replaceChildren();
      if (text && text !== row.title) container.append(h("div", {class:"inbox-text"}, text));
      if (result.transcript && result.transcript !== text) {
        container.append(h("details", {}, h("summary", {}, "Стенограмма"),
          h("div", {class:"inbox-text"}, result.transcript)));
      }
      if (result.attachments.length) {
        container.append(h("ul", {class:"inbox-files", "aria-label":"Вложения"},
          ...result.attachments.map((file, i) => fileView(row.id, file, i))));
      }
      if (!result.problem) return;
      status.textContent = "Не удалось получить вложения.";
      container.append(status);
    } catch {
      if (request.signal.aborted) return;
      status.textContent = "Полное сообщение недоступно.";
    }
    status.append(" ", h("button", {type:"button", class:"ghost", onclick:load}, "Повторить"));
  }
  card.addEventListener("toggle", load);
}
